"""Pricing engine: one hand-calculated case per rule path.

Expected figures are worked out by hand from demo/rate_sheets/ and pricing_rules.md (the
arithmetic is in each docstring), not produced by the engine. Cost lines are rounded to the cent
half up; the price is cost / (1 - margin), rounded to the nearest EUR 5.
"""
from datetime import date
from decimal import Decimal as D

import pytest

from quote_desk.pricing import (Container, PricingInput, default_book, effective_margin, price, price_for_margin,
                                round_to_5)

QUOTE = date(2026, 9, 15)
PICKUP = date(2026, 9, 22)


def req(service, **kw):
    kw.setdefault("quote_date", QUOTE)
    kw.setdefault("pickup_date", PICKUP)
    return PricingInput(service=service, **kw)


def amounts(draft):
    return [l.amount_eur for l in draft.cost_lines]


def flags(draft):
    return [f.code for f in draft.flags]


# --- Road groupage ---------------------------------------------------------------

def test_groupage_actual_weight_governs():
    """Munich → Stuttgart 243 km (band 1-300). 800 kg vs 1.5 cbm × 333 = 499.5 kg → 800 kg.
    Column 501-1000: 18.87 × 8 = 150.96. Fuel Sep 16% = 24.1536 → 24.15. Cost 175.11.
    14%: 175.11 / 0.86 = 203.62 → EUR 205. Road validity 15 Sep + 14 = 29 Sep."""
    d = price(req("groupage", origin_city="Munich", destination_city="Stuttgart",
                  weight_kg=D("800"), volume_cbm=D("1.5")))
    assert d.status == "priced"
    assert amounts(d) == [D("150.96"), D("24.15")]
    assert d.cost_eur == D("175.11")
    assert d.margin == D("0.14")
    assert d.price_eur == D("205")
    assert d.valid_until == date(2026, 9, 29)
    assert d.flags == []
    assert "chargeable 800 kg" in d.chargeable
    assert d.cost_lines[0].sheet == "road_groupage_tariff_2026Q3.csv" and d.cost_lines[0].row == 2
    assert d.cost_lines[1].sheet == "surcharges_and_fees.csv" and d.cost_lines[1].row == 2


def test_groupage_volume_governs():
    """Munich → Frankfurt 389 km (band 301-600). 400 kg vs 3.0 cbm × 333 = 999 kg → 999 kg.
    Column 501-1000: 24.42 × 9.99 = 243.9558 → 243.96. Fuel 16% = 39.0336 → 39.03.
    Cost 282.99 / 0.86 = 329.06 → EUR 330."""
    d = price(req("groupage", origin_city="Munich", destination_city="Frankfurt",
                  weight_kg=D("400"), volume_cbm=D("3.0")))
    assert amounts(d) == [D("243.96"), D("39.03")]
    assert d.price_eur == D("330")
    assert d.cost_lines[0].row == 3


def test_groupage_loading_metres_governs():
    """Munich → Cologne 583 km (band 301-600). 1,200 kg vs 4 cbm → 1,332 kg vs 2.4 ldm × 1,850 =
    4,440 kg → 4,440 kg. Column 2501-5000: 15.54 × 44.4 = 689.976 → 689.98. Fuel 16% = 110.3968
    → 110.40. Cost 800.38 / 0.86 = 930.67 → EUR 930."""
    d = price(req("groupage", origin_city="Munich", destination_city="Cologne",
                  weight_kg=D("1200"), volume_cbm=D("4"), loading_metres=D("2.4")))
    assert amounts(d) == [D("689.98"), D("110.40")]
    assert d.price_eur == D("930")


def test_groupage_minimum_charge():
    """Munich → Augsburg 72 km (band 1-300). 100 kg vs 0.2 cbm → 66.6 kg → 100 kg.
    28.86 × 1 = 28.86 < minimum 83.24 → 83.24. Fuel 16% = 13.3184 → 13.32.
    Cost 96.56 / 0.86 = 112.28 → EUR 110."""
    d = price(req("groupage", origin_city="Munich", destination_city="Augsburg",
                  weight_kg=D("100"), volume_cbm=D("0.2")))
    assert amounts(d) == [D("83.24"), D("13.32")]
    assert "minimum" in d.cost_lines[0].label
    assert d.price_eur == D("110")


def test_groupage_weight_column_edge():
    """Munich → Stuttgart (band 1-300). 300 kg → column 0-300: 28.86 × 3 = 86.58 (above minimum).
    301 kg → column 301-500: 23.31 × 3.01 = 70.16 → below minimum → 83.24."""
    at_300 = price(req("groupage", origin_city="Munich", destination_city="Stuttgart", weight_kg=D("300")))
    at_301 = price(req("groupage", origin_city="Munich", destination_city="Stuttgart", weight_kg=D("301")))
    assert at_300.cost_lines[0].amount_eur == D("86.58")
    assert at_301.cost_lines[0].amount_eur == D("83.24")


def test_groupage_distance_band_edge():
    """Band 1-300 ends at 300 km, 301-600 starts at 301 km."""
    from quote_desk.pricing import _in_band
    assert _in_band(300, "1-300") and not _in_band(301, "1-300")
    assert _in_band(301, "301-600") and _in_band(1500, "1201+") and not _in_band(1200, "1201+")


def test_groupage_accessorials():
    """As the actual-weight case (cost 175.11) plus dangerous goods 65, tail lift 45, private
    address 35 = 320.11. 320.11 / 0.86 = 372.22 → EUR 370."""
    d = price(req("groupage", origin_city="Munich", destination_city="Stuttgart",
                  weight_kg=D("800"), volume_cbm=D("1.5"),
                  dangerous_goods=True, tail_lift=True, private_address=True))
    assert amounts(d) == [D("150.96"), D("24.15"), D("65"), D("45"), D("35")]
    assert d.cost_eur == D("320.11")
    assert d.price_eur == D("370")


def test_groupage_country_outside_network_is_no_rate():
    """Barcelona (ES) is not in the tariff's network_countries → no rate → senior review."""
    d = price(req("groupage", origin_city="Munich", destination_city="Barcelona", weight_kg=D("500")))
    assert d.status == "no_rate"
    assert flags(d) == ["NO_RATE"]
    assert d.price_eur is None and d.cost_lines == []


def test_groupage_above_10000_kg_is_no_rate():
    """The tariff's heaviest column ends at 10,000 kg: 12,000 kg has no rate."""
    d = price(req("groupage", origin_city="Munich", destination_city="Stuttgart", weight_kg=D("12000")))
    assert d.status == "no_rate" and flags(d) == ["NO_RATE"]


def test_groupage_german_city_names():
    """München → Köln resolves to Munich → Cologne."""
    d = price(req("groupage", origin_city="München", destination_city="Köln",
                  weight_kg=D("1200"), volume_cbm=D("4"), loading_metres=D("2.4")))
    assert d.price_eur == D("930")


def test_fuel_surcharge_follows_pickup_month():
    """August pick-up (quote 25 Aug, pick-up 28 Aug): fuel 16.5%. Freight 150.96 × 16.5% =
    24.9084 → 24.91. Cost 175.87 / 0.86 = 204.5 → EUR 205 (half up)."""
    d = price(req("groupage", origin_city="Munich", destination_city="Stuttgart",
                  weight_kg=D("800"), volume_cbm=D("1.5"),
                  quote_date=date(2026, 8, 25), pickup_date=date(2026, 8, 28)))
    assert amounts(d) == [D("150.96"), D("24.91")]
    assert d.cost_lines[1].row == 3
    assert d.price_eur == D("205")


def test_road_pickup_after_tariff_end_is_expired_rate():
    """Groupage tariff and fuel run to 30 Sep; an October pick-up has no valid rate."""
    d = price(req("groupage", origin_city="Munich", destination_city="Stuttgart",
                  weight_kg=D("800"), pickup_date=date(2026, 10, 5)))
    assert d.status == "expired_rate" and flags(d) == ["EXPIRED_RATE"]


# --- Road FTL ------------------------------------------------------------------------

def test_ftl_cheapest_valid_carrier():
    """Munich → Cologne: Alpine 1,025 (row 7) vs Brennerline 1,070 (row 8) → 1,025.
    Fuel 16% = 164.00. Cost 1,189.00 / 0.90 = 1,321.11 → EUR 1,320."""
    d = price(req("ftl", origin_city="Munich", destination_city="Cologne"))
    assert amounts(d) == [D("1025"), D("164.00")]
    assert d.cost_lines[0].row == 7 and "Alpine Cargo Link AG" in d.cost_lines[0].label
    assert d.margin == D("0.10")
    assert d.price_eur == D("1320")


def test_ftl_dangerous_goods():
    """As above plus FTL dangerous-goods surcharge 150: 1,339.00 / 0.90 = 1,487.78 → EUR 1,490."""
    d = price(req("ftl", origin_city="Munich", destination_city="Cologne", dangerous_goods=True))
    assert amounts(d) == [D("1025"), D("164.00"), D("150")]
    assert d.price_eur == D("1490")


def test_ftl_unknown_city_pair_is_no_rate():
    d = price(req("ftl", origin_city="Munich", destination_city="Barcelona"))
    assert d.status == "no_rate" and flags(d) == ["NO_RATE"]


# --- Sea FCL ---------------------------------------------------------------------------

def test_fcl_20gp_fob_to_port_city():
    """Shanghai → Rotterdam, 1 × 20GP, FOB. Port not stated: Rotterdam 15 km (port city) beats
    Hamburg 529 km. Oriental 2,210 < Nordic 2,280 → 2,210 / 1.16 = 1,905.17. THC 245. Haulage
    15 km × 2.11 = 31.65 < minimum 388 → 388. Documentation 65, customs 95.
    Cost 2,698.17 / 0.89 = 3,031.65 → EUR 3,030. Validity min(15 Sep + 7, 30 Sep) = 22 Sep."""
    d = price(req("fcl", origin_city="Shanghai", destination_city="Rotterdam",
                  containers=[Container("20GP", 1)], incoterm="FOB"))
    assert d.status == "priced"
    assert amounts(d) == [D("1905.17"), D("245"), D("388"), D("65"), D("95")]
    assert d.cost_lines[0].sheet == "sea_fcl_rates_2026-09.csv" and d.cost_lines[0].row == 2
    assert d.cost_eur == D("2698.17")
    assert d.margin == D("0.11")
    assert d.price_eur == D("3030")
    assert d.valid_until == date(2026, 9, 22)
    assert any("shorter haul" in n for n in d.notes)


def test_fcl_exw_two_40hc_default_pod_and_over_threshold():
    """Ningbo → Munich, 2 × 40HC, EXW. Port not stated: Hamburg 784 km < Rotterdam 843 km.
    Ocean 3,910 / 1.16 = 3,370.69 × 2 = 6,741.38. THC 285 × 2 = 570. Haulage 784 × 2.11 =
    1,654.24 × 2 = 3,308.48. Origin pick-up 280 / 1.16 = 241.38 × 2 = 482.76. Documentation 65,
    customs 95, origin documentation 95 / 1.16 = 81.90. Cost 11,344.52 / 0.89 = 12,746.65
    → EUR 12,745, above EUR 10,000 → senior review."""
    d = price(req("fcl", origin_city="Ningbo", destination_city="Munich",
                  containers=[Container("40HC", 2)], incoterm="EXW"))
    assert amounts(d) == [D("6741.38"), D("570"), D("3308.48"), D("482.76"), D("65"), D("95"), D("81.90")]
    assert d.cost_lines[0].row == 9  # CNNGB → DEHAM
    assert d.cost_eur == D("11344.52")
    assert d.price_eur == D("12745")
    assert flags(d) == ["OVER_THRESHOLD"]


def test_fcl_italy_defaults_to_genoa_with_dangerous_goods():
    """Shanghai → Milan, 1 × 20GP, FOB, DG. Italy → Genoa. Oriental 2,470 / 1.16 = 2,129.31.
    THC 245. Haulage 153 km × 2.11 = 322.83 < 388 → 388. DG 180. Documentation 65, customs 95.
    Cost 3,102.31 / 0.89 = 3,485.74 → EUR 3,485."""
    d = price(req("fcl", origin_city="Shanghai", destination_city="Milan",
                  containers=[Container("20GP", 1)], incoterm="FOB", dangerous_goods=True))
    assert amounts(d) == [D("2129.31"), D("245"), D("388"), D("180"), D("65"), D("95")]
    assert d.cost_lines[0].row == 6
    assert d.price_eur == D("3485")
    assert any("Genoa for Italy" in n for n in d.notes)


def test_fcl_no_lane_is_no_rate():
    """Ho Chi Minh City → Milan: Italy → Genoa, and there is no VNSGN → ITGOA rate."""
    d = price(req("fcl", origin_city="Ho Chi Minh City", destination_city="Milan",
                  containers=[Container("40GP", 1)], incoterm="FOB"))
    assert d.status == "no_rate" and flags(d) == ["NO_RATE"]


def test_fcl_only_expired_sheet_matches():
    """Quote 20 Aug, cargo ready 25 Aug: only the August sheet covers that date, and it is the
    expired file → refused, never priced from it."""
    d = price(req("fcl", origin_city="Shanghai", destination_city="Rotterdam",
                  containers=[Container("20GP", 1)], incoterm="FOB",
                  quote_date=date(2026, 8, 20), pickup_date=date(2026, 8, 25)))
    assert d.status == "expired_rate" and flags(d) == ["EXPIRED_RATE"]
    assert d.cost_lines == []


def test_never_prices_from_expired_sheet():
    """Sweep dates and lanes: no cost line ever cites the expired sheet."""
    book = default_book()
    assert book.fcl_expired and all("EXPIRED" not in r["_sheet"] for r in book.fcl)
    for day in range(1, 31):
        for dest in ("Rotterdam", "Munich", "Milan"):
            for on in (date(2026, 8, day), date(2026, 9, day)):
                d = price(req("fcl", origin_city="Shanghai", destination_city=dest,
                              containers=[Container("40GP", 1)], quote_date=on, pickup_date=on))
                assert all("EXPIRED" not in l.sheet for l in d.cost_lines)


def test_sea_validity_capped_at_sheet_end():
    """Quote 26 Sep: 26 Sep + 7 = 3 Oct, but the sheet ends 30 Sep → valid until 30 Sep."""
    d = price(req("fcl", origin_city="Shanghai", destination_city="Rotterdam",
                  containers=[Container("20GP", 1)], incoterm="FOB",
                  quote_date=date(2026, 9, 26), pickup_date=date(2026, 9, 28)))
    assert d.valid_until == date(2026, 9, 30)


# --- Sea LCL ------------------------------------------------------------------------------

def test_lcl_minimum_wm_and_cfs_minimum():
    """Shanghai → Rotterdam, 0.6 cbm, 300 kg, FOB. W/M = max(1, 0.6, 0.3) = 1.
    Ocean 252.1 / 1.16 = 217.33. CFS 38 × 1 = 38 < 75 → 75. Documentation 65, customs 95.
    Delivery Rotterdam → Rotterdam as groupage (same city, 15 km, band 1-300): 300 kg vs
    0.6 × 333 = 199.8 → 300 kg, 28.86 × 3 = 86.58; fuel 16% = 13.85.
    Cost 552.76 / 0.85 = 650.31 → EUR 650."""
    d = price(req("lcl", origin_city="Shanghai", destination_city="Rotterdam",
                  volume_cbm=D("0.6"), weight_kg=D("300"), incoterm="FOB"))
    assert amounts(d) == [D("217.33"), D("75"), D("65"), D("95"), D("86.58"), D("13.85")]
    assert d.chargeable.startswith("W/M 1 ")
    assert d.margin == D("0.15")
    assert d.price_eur == D("650")


def test_lcl_tonnes_govern_exw_dangerous_goods_with_delivery():
    """Ningbo → Munich, 4.2 cbm, 5,600 kg, EXW, DG. Hamburg (784 km) beats Rotterdam (843 km).
    W/M = max(1, 4.2, 5.6) = 5.6. Ocean 254.3 × 5.6 = 1,424.08 USD / 1.16 = 1,227.66.
    CFS 38 × 5.6 = 212.80. Documentation 65, customs 95. Origin 168 / 1.16 = 144.83. DG 95.
    Delivery Hamburg → Munich groupage, band 601-900, 5,600 kg vs 4.2 × 333 = 1,398.6 → 5,600 kg,
    column 5001-10000: 15.54 × 56 = 870.24; fuel 16% = 139.2384 → 139.24; groupage DG 65.
    Cost 2,914.77 / 0.85 = 3,429.14 → EUR 3,430."""
    d = price(req("lcl", origin_city="Ningbo", destination_city="Munich", volume_cbm=D("4.2"),
                  weight_kg=D("5600"), incoterm="EXW", dangerous_goods=True))
    assert amounts(d) == [D("1227.66"), D("212.80"), D("65"), D("95"), D("144.83"), D("95"),
                          D("870.24"), D("139.24"), D("65")]
    assert d.cost_eur == D("2914.77")
    assert d.price_eur == D("3430")


# --- Margin and rounding --------------------------------------------------------------

def test_rep_margin_below_floor_needs_senior_approval():
    """Groupage at 7% (floor 8%): 175.11 / 0.93 = 188.29 → EUR 190, flagged."""
    d = price(req("groupage", origin_city="Munich", destination_city="Stuttgart",
                  weight_kg=D("800"), volume_cbm=D("1.5"), margin=D("0.07")))
    assert d.price_eur == D("190")
    assert flags(d) == ["BELOW_FLOOR"]


def test_rep_margin_at_floor_is_allowed_and_still_clears_the_floor_after_rounding():
    """Groupage at exactly 8%: 175.11 / 0.92 = 190.34. The nearest EUR 5 (190) would leave
    1 - 175.11 / 190 = 7.84%, below the 8% floor, so the price is rounded up to EUR 195
    (1 - 175.11 / 195 = 10.20%). No flag."""
    d = price(req("groupage", origin_city="Munich", destination_city="Stuttgart",
                  weight_kg=D("800"), volume_cbm=D("1.5"), margin=D("0.08")))
    assert d.price_eur == D("195") and d.flags == []
    assert effective_margin(d.cost_eur, d.price_eur) >= D("0.08")
    assert any("rounded up" in n for n in d.notes)


def test_effective_margin_never_below_floor_or_cost_after_rounding():
    """Sweep weights at the floor: the margin left after rounding is never below 8%. At 0% (a senior
    approval) the price is never below cost: Munich → Augsburg 100 kg costs 96.56; the nearest EUR 5
    is 95, so it is rounded up to 100."""
    for w in range(50, 3000, 10):
        d = price(req("groupage", origin_city="Munich", destination_city="Augsburg", weight_kg=D(w),
                      margin=D("0.08")))
        assert 1 - d.cost_eur / d.price_eur >= D("0.08"), (w, d.cost_eur, d.price_eur)
    zero = price(req("groupage", origin_city="Munich", destination_city="Augsburg", weight_kg=D("100"),
                     margin=D("0")))
    assert zero.cost_eur == D("96.56") and zero.price_eur == D("100") and flags(zero) == ["BELOW_FLOOR"]
    assert price_for_margin(D("96.56"), D("0"), D("0.08")) >= D("96.56")
    # below the floor, the rep's own margin is kept after rounding: 7% of 175.11 → 188.29 → 190 (7.84%)
    assert price_for_margin(D("175.11"), D("0.07"), D("0.08")) == D("190")


@pytest.mark.parametrize("raw, rounded", [("202.49", "200"), ("202.50", "205"), ("207.5", "210"),
                                          ("3031.65", "3030"), ("0", "0")])
def test_round_to_nearest_5(raw, rounded):
    assert round_to_5(D(raw)) == D(rounded)
