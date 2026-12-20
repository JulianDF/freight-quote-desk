"""Rate sheet files: found by name pattern, missing optional sheets mean "no rates for that service",
missing required sheets give a clear message, and the default book follows changes in the folder."""
import json
import shutil
from datetime import date
from decimal import Decimal as D
from pathlib import Path

import pytest

from quote_desk import citations, config, pricing, render, rules
from quote_desk.parse import attachment_path, parse_attachment
from quote_desk.pricing import Container, PricingInput, RateBook, RateSheetsError, price
from quote_desk.schema import Extraction

DEMO = Path(__file__).resolve().parent.parent / "demo" / "rate_sheets"
Q, P = date(2026, 9, 15), date(2026, 9, 22)
FTL = PricingInput("ftl", Q, P, origin_city="Munich", destination_city="Cologne")
LCL = PricingInput("lcl", Q, P, origin_city="Shanghai", destination_city="Munich", weight_kg=D("1800"),
                   volume_cbm=D("2.5"), incoterm="EXW")
FCL = PricingInput("fcl", Q, P, origin_city="Ningbo", destination_city="Munich", containers=[Container("40HC", 2)])
GROUPAGE = PricingInput("groupage", Q, P, origin_city="Munich", destination_city="Stuttgart", weight_kg=D("800"))


@pytest.fixture
def sheets(tmp_path):
    folder = tmp_path / "rate_sheets"
    shutil.copytree(DEMO, folder)
    return folder


def test_files_are_found_by_pattern_not_by_quarter_or_month(sheets):
    before = price(FTL, RateBook(DEMO)).to_dict()
    (sheets / "road_ftl_rates_2026Q3.csv").rename(sheets / "road_ftl_rates_2027Q1.csv")
    (sheets / "road_groupage_tariff_2026Q3.csv").rename(sheets / "road_groupage_tariff.csv")
    (sheets / "sea_lcl_rates_2026-09.csv").rename(sheets / "sea_lcl_rates_october.csv")
    book = RateBook(sheets)
    after = price(FTL, book).to_dict()
    assert after["status"] == "priced" and after["cost_eur"] == before["cost_eur"]
    assert after["cost_lines"][0]["sheet"] == "road_ftl_rates_2027Q1.csv"
    assert price(LCL, book).status == "priced" and price(GROUPAGE, book).status == "priced"


def test_two_files_for_one_sheet_type_is_a_clear_error(sheets):
    shutil.copy(sheets / "road_groupage_tariff_2026Q3.csv", sheets / "road_groupage_tariff_2026Q4.csv")
    with pytest.raises(RateSheetsError, match="more than one rate sheet file matches road_groupage_tariff"):
        RateBook(sheets)
    status = pricing.rate_sheet_status(sheets)
    assert not status["ok"] and "road_groupage_tariff_2026Q4.csv" in status["problems"][0]


def test_several_fcl_files_are_still_merged(sheets):
    book = RateBook(sheets)
    assert book.fcl and book.fcl_expired  # 2026-09 priced, 2026-08_EXPIRED only recognises lanes


def test_missing_lcl_file_means_no_lcl_rates(sheets):
    (sheets / "sea_lcl_rates_2026-09.csv").unlink()
    book = RateBook(sheets)
    d = price(LCL, book)
    assert d.status == "no_rate" and d.flags[0].code == "NO_RATE" and "LCL" in d.flags[0].detail
    assert price(FCL, book).status == "priced" and price(FTL, book).status == "priced"
    assert pricing.rate_sheet_status(sheets)["services_without_rates"] == ["lcl"]
    assert pricing.rate_sheet_status(sheets)["ok"] is True


def test_missing_ftl_and_fcl_files_mean_no_rates_for_those_services(sheets):
    (sheets / "road_ftl_rates_2026Q3.csv").unlink()
    for p in sheets.glob("sea_fcl_rates_*.csv"):
        p.unlink()
    book = RateBook(sheets)
    assert price(FTL, book).status == "no_rate"
    assert price(FCL, book).status == "no_rate"
    assert price(LCL, book).status == "no_rate"  # port names and haulage come from the FCL sheet
    # city countries come from the FTL sheet; without it, groupage needs the countries stated
    stated = PricingInput("groupage", Q, P, origin_city="Munich", origin_country="DE",
                          destination_city="Stuttgart", destination_country="DE", weight_kg=D("800"))
    assert price(stated, book).status == "priced"
    assert pricing.rate_sheet_status(sheets)["services_without_rates"] == ["ftl", "fcl", "lcl"]


def test_missing_required_file_gives_a_clear_message(sheets, tmp_path):
    (sheets / "surcharges_and_fees.csv").unlink()
    with pytest.raises(RateSheetsError, match="surcharges_and_fees"):
        RateBook(sheets)
    status = pricing.rate_sheet_status(sheets)
    assert not status["ok"] and "surcharges_and_fees*.csv" in status["problems"][0]
    with pytest.raises(RateSheetsError, match="does not exist"):
        RateBook(tmp_path / "nowhere")
    assert pricing.rate_sheet_status(tmp_path / "nowhere")["ok"] is False


def _fcl_request():
    """E0067 (an FCL request) with its incoterm stated, so it is ready to price with every sheet present."""
    data = json.loads(render.FIXTURES.read_text(encoding="utf-8"))
    ex = Extraction.model_validate(next(x for x in data["extractions"] if x["email_id"] == "E0067")).model_dump()
    email = dict(render.load_emails()["E0067"])
    email["body"] += "\nIncoterm: FOB"  # the value must follow from its quote (citations.value_consistent)
    ex["incoterm"] = {"value": "FOB", "source": "body", "quote": "Incoterm: FOB"}
    atts = [parse_attachment(attachment_path(a)) for a in email["attachments"]]
    return ex, email, atts


def test_missing_fcl_file_sends_the_request_to_senior_review(sheets, monkeypatch):
    ex, email, atts = _fcl_request()
    monkeypatch.setattr(config, "RATE_SHEETS_DIR", sheets)
    a = rules.assess(ex, citations.check(ex, email, atts), email, atts)
    assert a.bucket == rules.READY and a.draft.status == "priced"
    for p in sheets.glob("sea_fcl_rates_*.csv"):
        p.unlink()
    a = rules.assess(ex, citations.check(ex, email, atts), email, atts)
    assert a.bucket == rules.SENIOR and a.draft.status == "no_rate"
    monkeypatch.undo()
    pricing.default_book.cache_clear()


def test_default_book_reloads_when_a_file_changes(sheets, monkeypatch):
    monkeypatch.setattr(config, "RATE_SHEETS_DIR", sheets)
    first = pricing.default_book()
    assert pricing.default_book() is first  # cached while nothing changes
    path = sheets / "road_ftl_rates_2026Q3.csv"
    text = path.read_text(encoding="utf-8")
    path.write_text(text + text.splitlines()[-1] + "\n", encoding="utf-8")
    second = pricing.default_book()
    assert second is not first and len(second.ftl) == len(first.ftl) + 1
    monkeypatch.undo()
    pricing.default_book.cache_clear()
