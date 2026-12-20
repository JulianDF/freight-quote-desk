"""Pricing engine guards: bad inputs, bad or ambiguous rate rows, exchange-rate validity, Incoterm scope,
validity caps, container payload, non-stackable groupage and the rate fingerprint.

Each test prices from a copy of demo/rate_sheets/ with one row changed, so the failure mode is explicit.
Hand-calculated figures follow tests/test_pricing.py.
"""
from __future__ import annotations

import csv
import shutil
from datetime import date
from decimal import Decimal as D
from pathlib import Path

import pytest

from quote_desk import config
from quote_desk.pricing import Container, PricingInput, RateBook, current_rates_fingerprint, price

QUOTE = date(2026, 9, 15)
PICKUP = date(2026, 9, 22)


def req(service, **kw):
    kw.setdefault("quote_date", QUOTE)
    kw.setdefault("pickup_date", PICKUP)
    return PricingInput(service=service, **kw)


def flags(draft):
    return [f.code for f in draft.flags]


@pytest.fixture
def sheets(tmp_path) -> Path:
    folder = tmp_path / "rate_sheets"
    shutil.copytree(config.DEMO_DIR / "rate_sheets", folder)
    return folder


def edit(folder: Path, pattern: str, change) -> None:
    """Rewrite the one CSV matching `pattern`: change(rows) edits the list of row dicts in place."""
    path = next(folder.glob(pattern))
    with path.open(newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        fields, rows = reader.fieldnames, list(reader)
    change(rows)
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        w.writerows(rows)


def row_with(rows, **match):
    return next(r for r in rows if all(r[k] == v for k, v in match.items()))


GROUPAGE = dict(origin_city="Munich", destination_city="Stuttgart", weight_kg=D("800"), volume_cbm=D("1.5"))
FCL = dict(origin_city="Shanghai", destination_city="Rotterdam", containers=[Container("20GP", 1)], incoterm="FOB")


# --- inputs ----------------------------------------------------------------------------

@pytest.mark.parametrize("field, value", [("weight_kg", D("0")), ("weight_kg", D("-500")),
                                          ("volume_cbm", D("-3")), ("loading_metres", D("0"))])
def test_zero_or_negative_quantities_are_missing_input_not_a_minimum_charge(field, value):
    d = price(req("groupage", **{**GROUPAGE, field: value}))
    assert d.status == "missing_input" and flags(d) == ["MISSING_INPUT"] and d.price_eur is None


def test_negative_lcl_cargo_is_missing_input():
    d = price(req("lcl", origin_city="Shanghai", destination_city="Rotterdam", weight_kg=D("-5000"),
                  volume_cbm=D("-3"), incoterm="FOB"))
    assert d.status == "missing_input" and d.cost_lines == []


@pytest.mark.parametrize("count", [0, -1, 1.5, True])
def test_container_count_must_be_a_whole_number_of_at_least_one(count):
    d = price(req("fcl", **{**FCL, "containers": [Container("20GP", count)]}))
    assert d.status == "missing_input"


def test_duplicate_container_lines_are_added_together():
    """[1 × 20GP, 1 × 20GP] prices exactly as [2 × 20GP], with a note; a float count from JSON (2.0) works."""
    twice = price(req("fcl", **{**FCL, "containers": [Container("20GP", 1), Container("20gp", 1)]}))
    once = price(req("fcl", **{**FCL, "containers": [Container("20GP", 2)]}))
    floaty = price(req("fcl", **{**FCL, "containers": [Container("20GP", 2.0)]}))
    assert twice.status == "priced" and twice.cost_eur == once.cost_eur == floaty.cost_eur
    assert twice.chargeable == "per container: 2 × 20GP"
    assert any("added together" in n for n in twice.notes)


# --- bad and ambiguous rate rows ----------------------------------------------------------

def test_zero_ftl_rate_is_refused_not_quoted_at_zero(sheets):
    """A EUR 0 FTL row would win "cheapest carrier" and quote EUR 0 (plus 0% fuel)."""
    edit(sheets, "road_ftl_rates*.csv", lambda rows: row_with(rows, lane_id="FTL0001").update(rate_eur_excl_fuel="0"))
    d = price(req("ftl", origin_city="Munich", destination_city="Augsburg"), RateBook(sheets))
    assert d.status == "no_rate" and flags(d) == ["BAD_RATE"] and d.price_eur is None
    assert "zero" in d.flags[0].detail


def test_zero_groupage_rate_is_refused(sheets):
    def zero(rows):
        rows[0]["eur_per_100kg_501_1000"] = "0"
        rows[0]["minimum_charge_eur"] = "0"
    edit(sheets, "road_groupage_tariff*.csv", zero)
    d = price(req("groupage", **GROUPAGE), RateBook(sheets))
    assert flags(d) == ["BAD_RATE"] and d.price_eur is None


def test_zero_fcl_rate_is_refused(sheets):
    edit(sheets, "sea_fcl_rates_2026-09.csv", lambda rows: rows[0].update(usd_20GP="0"))
    d = price(req("fcl", **FCL), RateBook(sheets))
    assert flags(d) == ["BAD_RATE"]


def test_road_fuel_row_matches_regardless_of_case_and_spaces(sheets):
    """The importer accepts "Road": the engine must find that fuel row too (same price as the demo)."""
    edit(sheets, "surcharges_and_fees*.csv",
         lambda rows: row_with(rows, code="FUEL_ROAD").update(applies_to=" Road ", unit="Percent of freight"))
    d = price(req("groupage", **GROUPAGE), RateBook(sheets))
    assert d.status == "priced" and [l.amount_eur for l in d.cost_lines] == [D("150.96"), D("24.15")]


def test_overlapping_fee_rows_with_different_amounts_go_to_senior_review(sheets):
    def overlap(rows):
        extra = dict(row_with(rows, code="FUEL_ROAD"), code="FUEL_ROAD_2", amount="18.0")
        rows.insert(2, extra)
    edit(sheets, "surcharges_and_fees*.csv", overlap)
    d = price(req("groupage", **GROUPAGE), RateBook(sheets))
    assert d.status == "priced" and "AMBIGUOUS_RATE" in flags(d)
    assert "row 2" in d.flags[0].detail and "row 4" in d.flags[0].detail  # both rows are named


def test_duplicate_fee_rows_with_the_same_amount_are_not_ambiguous(sheets):
    edit(sheets, "surcharges_and_fees*.csv",
         lambda rows: rows.insert(2, dict(row_with(rows, code="FUEL_ROAD"), description="copy")))
    d = price(req("groupage", **GROUPAGE), RateBook(sheets))
    assert d.status == "priced" and d.flags == []


def test_overlapping_groupage_band_rows_go_to_senior_review(sheets):
    edit(sheets, "road_groupage_tariff*.csv",
         lambda rows: rows.insert(1, dict(rows[0], eur_per_100kg_501_1000="10.00")))
    d = price(req("groupage", **GROUPAGE), RateBook(sheets))
    assert "AMBIGUOUS_RATE" in flags(d)


def test_lcl_takes_the_cheapest_valid_consolidator_like_fcl(sheets):
    """A second, cheaper CNSHA → NLRTM row (USD 200/W/M) is used, as FCL and FTL take the cheapest."""
    edit(sheets, "sea_lcl_rates*.csv",
         lambda rows: rows.append(dict(row_with(rows, port_of_discharge="NLRTM"), consolidator="Cheap Consol",
                                       usd_per_wm="200.0")))
    d = price(req("lcl", origin_city="Shanghai", destination_city="Rotterdam", volume_cbm=D("0.6"),
                  weight_kg=D("300"), incoterm="FOB"), RateBook(sheets))
    assert "Cheap Consol" in d.cost_lines[0].label and "cheapest of 2" in d.cost_lines[0].basis


# --- exchange rate --------------------------------------------------------------------------

def test_fx_row_is_cited_and_caps_validity(sheets):
    """EURUSD valid to 24 Sep: quote 20 Sep, cargo ready 22 Sep → valid until min(27 Sep, 30 Sep, 24 Sep)."""
    edit(sheets, "surcharges_and_fees*.csv", lambda rows: row_with(rows, code="EURUSD").update(valid_to="2026-09-24"))
    d = price(req("fcl", **FCL, quote_date=date(2026, 9, 20)), RateBook(sheets))
    assert d.status == "priced"
    assert d.fx["pair"] == "EURUSD" and d.fx["rate"] == "1.16" and d.fx["valid_to"] == "2026-09-24"
    assert d.fx["sheet"] == "surcharges_and_fees.csv" and d.fx["row"] == 20
    assert d.valid_until == date(2026, 9, 24)
    assert ["surcharges_and_fees.csv", 20] in d.rate_rows
    assert "EURUSD surcharges_and_fees.csv row 20" in d.cost_lines[0].basis


def test_expired_fx_rate_is_expired_rate(sheets):
    edit(sheets, "surcharges_and_fees*.csv", lambda rows: row_with(rows, code="EURUSD").update(valid_to="2026-09-10"))
    d = price(req("fcl", **FCL), RateBook(sheets))
    assert d.status == "expired_rate" and flags(d) == ["EXPIRED_RATE"] and "EURUSD" in d.flags[0].detail


# --- validity -----------------------------------------------------------------------------

def test_road_validity_is_capped_at_the_rate_rows_end():
    """Quote 28 Sep, pick-up 29 Sep: 28 Sep + 14 = 12 Oct, but the tariff and fuel rows end 30 Sep."""
    d = price(req("groupage", **GROUPAGE, quote_date=date(2026, 9, 28), pickup_date=date(2026, 9, 29)))
    assert d.status == "priced" and d.valid_until == date(2026, 9, 30)
    ftl = price(req("ftl", origin_city="Munich", destination_city="Cologne", quote_date=date(2026, 9, 28),
                    pickup_date=date(2026, 9, 29)))
    assert ftl.valid_until == date(2026, 9, 30)


# --- Incoterms ----------------------------------------------------------------------------

@pytest.mark.parametrize("term", ["CIF", "CFR", "DAP", "DDP", "CPT", None])
def test_incoterms_without_a_known_scope_go_to_senior_review(term):
    d = price(req("fcl", **{**FCL, "incoterm": term}))
    fob = price(req("fcl", **FCL))
    assert d.status == "priced" and flags(d) == ["INCOTERM"]
    assert d.scope == {"incoterm": term, "supported": False, "includes": ["destination", "ocean"]}
    assert d.cost_eur == fob.cost_eur  # priced on the FOB scope, but never sent without a senior decision
    lcl = price(req("lcl", origin_city="Shanghai", destination_city="Rotterdam", volume_cbm=D("0.6"),
                    weight_kg=D("300"), incoterm=term))
    assert "INCOTERM" in flags(lcl)


def test_supported_incoterms_have_an_explicit_scope():
    exw = price(req("fcl", **{**FCL, "incoterm": "EXW"}))
    fob = price(req("fcl", **FCL))
    assert exw.flags == [] and exw.scope["includes"] == ["destination", "ocean", "origin"]
    assert fob.flags == [] and fob.scope["includes"] == ["destination", "ocean"]
    assert any("Origin" in l.label for l in exw.cost_lines) and not any("Origin" in l.label for l in fob.cost_lines)


def test_cfs_minimum_comes_from_the_rate_row(sheets):
    """CFS unit "EUR per W/M, minimum 90": 38 × 1 = 38 < 90 → 90 (the house constant 75 is only a fallback)."""
    edit(sheets, "surcharges_and_fees*.csv",
         lambda rows: row_with(rows, code="CFS").update(unit="EUR per W/M, minimum 90"))
    d = price(req("lcl", origin_city="Shanghai", destination_city="Rotterdam", volume_cbm=D("0.6"),
                  weight_kg=D("300"), incoterm="FOB"), RateBook(sheets))
    assert d.cost_lines[1].label == "Destination CFS handling" and d.cost_lines[1].amount_eur == D("90")


# --- containers and stacking ------------------------------------------------------------------

def test_fcl_cargo_heavier_than_the_containers_can_carry_goes_to_senior_review():
    heavy = price(req("fcl", **FCL, weight_kg=D("30000")))
    ok = price(req("fcl", **FCL, weight_kg=D("18000")))
    assert heavy.status == "priced" and flags(heavy) == ["OVERWEIGHT"] and ok.flags == []


def test_non_stackable_groupage_is_charged_by_floor_area():
    """800 kg, 1.5 cbm, not stackable, 4.8 m² floor: 4.8 / 2.4 = 2 ldm × 1,850 = 3,700 kg chargeable.
    Band 1-300, column 2501-5000: 12.21 × 37 = 451.77. Stackable or not stated: 800 kg as before."""
    flat = price(req("groupage", **GROUPAGE, stackable=False, floor_area_m2=D("4.8")))
    assert flat.cost_lines[0].amount_eur == D("451.77") and "chargeable 3700 kg" in flat.chargeable
    for stackable in (True, None):
        d = price(req("groupage", **GROUPAGE, stackable=stackable, floor_area_m2=D("4.8")))
        assert d.cost_lines[0].amount_eur == D("150.96")
    unknown = price(req("groupage", **GROUPAGE, stackable=False))
    assert flags(unknown) == ["NON_STACKABLE"]


# --- rate fingerprint ---------------------------------------------------------------------------

def test_rate_fingerprint_changes_when_a_cited_row_changes(sheets):
    book = RateBook(sheets)
    d = price(req("groupage", **GROUPAGE), book)
    # tariff band row, fuel row and the Munich → Stuttgart distance row
    assert ["road_groupage_tariff_2026Q3.csv", 2] in d.rate_rows and ["surcharges_and_fees.csv", 2] in d.rate_rows
    assert any(sheet.startswith("distance_table_km") for sheet, _ in d.rate_rows)
    assert current_rates_fingerprint(d.rate_rows, book) == d.rates_fingerprint
    edit(sheets, "surcharges_and_fees*.csv", lambda rows: row_with(rows, code="FUEL_ROAD").update(amount="17.0"))
    assert current_rates_fingerprint(d.rate_rows, RateBook(sheets)) != d.rates_fingerprint
    edit(sheets, "surcharges_and_fees*.csv", lambda rows: rows.pop(0))
    assert current_rates_fingerprint([["surcharges_and_fees.csv", 21]], RateBook(sheets)) is None
