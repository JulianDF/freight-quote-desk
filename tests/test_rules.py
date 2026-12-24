"""Citation check, queue rules and the rendered page, on the five hand-written fixtures."""
import json
import re
from decimal import Decimal as D

import pytest

from quote_desk import citations, render, rules
from quote_desk.parse import attachment_path, parse_attachment
from quote_desk.schema import Extraction


@pytest.fixture(scope="module")
def emails():
    return render.load_emails()


@pytest.fixture(scope="module")
def fixtures():
    data = json.loads(render.FIXTURES.read_text(encoding="utf-8"))
    return {x["email_id"]: Extraction.model_validate(x).model_dump() for x in data["extractions"]}


def assess(eid, ex, emails):
    email = emails[eid]
    atts = [parse_attachment(attachment_path(a)) for a in email["attachments"]]
    checks = citations.check(ex, email, atts)
    return rules.assess(ex, checks, email, atts), checks


# --- citation check ---------------------------------------------------------------

def test_quote_matching_ignores_case_and_whitespace():
    assert citations.quote_in("pick-up:  25121\nBRESCIA", "Pick-up: 25121 Brescia\nDelivery")
    assert citations.quote_in("E5=120 | F5=80 … H12=2112", "E5=120 | F5=80 | G5=160\nH12=2112")
    assert not citations.quote_in("Pick-up: 25122 Brescia", "Pick-up: 25121 Brescia")
    assert not citations.quote_in("", "anything")


def test_every_fixture_value_is_confirmed(fixtures, emails):
    for eid, ex in fixtures.items():
        _, checks = assess(eid, ex, emails)
        assert all(c["status"] != "unconfirmed" for c in checks.values()), eid
    _, checks = assess("E0004", fixtures["E0004"], emails)
    assert checks["gross_weight_kg"] == {"status": "confirmed", "matched_source": "E0004_packing_list.xlsx"}


def test_invented_value_is_unconfirmed_and_never_used(fixtures, emails):
    """The model claims an incoterm the email does not contain: unconfirmed, still missing."""
    ex = json.loads(json.dumps(fixtures["E0067"]))
    ex["incoterm"] = {"value": "FOB", "source": "body", "quote": "Incoterm: FOB Shanghai"}
    a, checks = assess("E0067", ex, emails)
    assert checks["incoterm"]["status"] == "unconfirmed"
    assert a.bucket == rules.MISSING and a.missing == ["incoterm"]


def test_quote_in_another_source_than_named_is_unconfirmed(fixtures, emails):
    """No cross-source fallback: the quote must be in the source the field names; the reason says where
    it was found instead."""
    ex = json.loads(json.dumps(fixtures["E0004"]))
    ex["gross_weight_kg"]["source"] = "body"
    _, checks = assess("E0004", ex, emails)
    assert checks["gross_weight_kg"]["status"] == "unconfirmed"
    assert "E0004_packing_list.xlsx" in checks["gross_weight_kg"]["reason"]


# --- buckets on the fixtures ----------------------------------------------------------

def test_fixture_buckets(fixtures, emails):
    buckets = {eid: assess(eid, ex, emails)[0].bucket for eid, ex in fixtures.items()}
    assert buckets == {"E0004": rules.READY, "E0067": rules.MISSING, "E0013": rules.SENIOR,
                       "E0032": rules.UNREADABLE, "E0002": rules.NOT_REQUEST}


def test_ready_draft_uses_volume_from_packing_list(fixtures, emails):
    """E0004: Brescia → Milan 103 km. Volume from dimensions: 1.536 + 1.68 + 1.536 + 1.92 + 1.44 +
    1.728 = 9.84 cbm × 333 = 3,276.72 kg > 2,112 kg. Column 2501-5000: 12.21 × 32.7672 = 400.09.
    Fuel 16% = 64.01. Cost 464.10 / 0.86 = 539.65 → EUR 540."""
    a, _ = assess("E0004", fixtures["E0004"], emails)
    assert a.derived == ["volume 9.84 cbm computed from the piece dimensions"]
    assert [l.amount_eur for l in a.draft.cost_lines] == [D("400.09"), D("64.01")]
    assert a.draft.price_eur == D("540")


def test_malformed_sender_address_is_warned_about(fixtures, emails):
    bad = {**emails, "E0004": {**emails["E0004"], "from_email": "silvia.mancini-trading.example"}}  # no @
    a, _ = assess("E0004", fixtures["E0004"], bad)
    assert any("not a valid email address" in w for w in a.warnings)


def test_missing_info_drafts_clarification_in_customer_language(fixtures, emails):
    a, _ = assess("E0067", fixtures["E0067"], emails)
    c = a.clarification
    assert c["language"] == "de" and c["subject"] == "AW: Angebot FCL nach Regensburg"
    assert "Guten Tag Stefan Fischer," in c["body"] and "Lieferbedingung (Incoterm" in c["body"]
    assert a.to_dict()["missing_labels"] == ["the Incoterm (for example FOB or EXW)"]


def test_senior_review_lists_every_reason(fixtures, emails):
    a, _ = assess("E0013", fixtures["E0013"], emails)
    assert a.senior_reasons[0] == "dangerous goods: UN3480, class 9"
    assert "groupage network does not cover ES (Barcelona)" in a.senior_reasons[1]
    assert a.draft.status == "no_rate" and a.draft.price_eur is None


def test_unreadable_asks_for_a_readable_copy(fixtures, emails):
    a, _ = assess("E0032", fixtures["E0032"], emails)
    assert "E0032_scan.pdf" in a.clarification["body"]


def test_dg_without_un_number_is_missing_information(fixtures, emails):
    ex = json.loads(json.dumps(fixtures["E0013"]))
    ex["un_number"] = {"value": None, "source": None, "quote": None}
    a, _ = assess("E0013", ex, emails)
    assert a.bucket == rules.MISSING and a.missing == ["dg_details"]


def test_out_of_gauge_goes_to_senior_review():
    dims = [{"count": 1, "length_cm": 120, "width_cm": 250, "height_cm": 100},
            {"count": 1, "length_cm": 1400, "width_cm": 80, "height_cm": 270}]
    assert rules.out_of_gauge(dims) == [
        "out of gauge: piece 2.5 m wide (limit 2.4 m)",
        "out of gauge: piece 2.7 m high (limit 2.6 m)",
        "out of gauge: piece 14 m long (limit 13.6 m)"]
    assert rules.out_of_gauge([{"count": 1, "length_cm": 1360, "width_cm": 240, "height_cm": 260}]) == []


# --- rendered page ----------------------------------------------------------------------

def test_page_renders_offline_from_one_file(fixtures, tmp_path):
    data = json.loads(render.FIXTURES.read_text(encoding="utf-8"))
    out = render.render(render.build_data(data["extractions"], "fixtures", data["_note"]), tmp_path / "desk.html")
    html = out.read_text(encoding="utf-8")
    assert "__DESK_DATA__" not in html
    # nothing loaded from the network: no external scripts, styles, images or fonts
    assert not re.search(r'(src|href)="https?://', html)
    assert "@import" not in html
    payload = re.search(r'<script id="desk-data" type="application/json">(.*?)</script>', html, re.S).group(1)
    embedded = json.loads(payload)
    assert [r["email"]["email_id"] for r in embedded["records"]] == list(fixtures)
    for view in ("viewQueue", "viewRequest", "viewClarify", "viewQuote", "viewCustomerPage", "viewAccuracy"):
        assert f"function {view}(" in html
    assert "OPENAI_API_KEY" not in html and not re.search(r"sk-[A-Za-z0-9_-]{20,}", html)


def test_page_uses_the_brand_kit(tmp_path):
    """Replaces the removed packaging test: company name and palette come from the brand kit."""
    from quote_desk import brand, config
    kit_dir = tmp_path / "kit"
    kit_dir.mkdir()
    (kit_dir / "brand.json").write_text(json.dumps({
        "company_name": "Test Forwarder", "short_name": "Test", "signoff": {"en": "Test Forwarder · Sales"},
        "colors": {"light": {"accent": "#123456"}}}), encoding="utf-8")
    original = config.BRAND_DIR
    try:
        config.BRAND_DIR = kit_dir
        brand.reload()
        data = json.loads(render.FIXTURES.read_text(encoding="utf-8"))
        out = render.render(render.build_data(data["extractions"], "fixtures", data["_note"]), tmp_path / "desk.html")
        html = out.read_text(encoding="utf-8")
    finally:
        config.BRAND_DIR = original
        brand.reload()
    assert "Test Forwarder" in html and "--accent: #123456;" in html
    assert "__BRAND_" not in html


# --- dates from the model ---------------------------------------------------------------------------

def test_invalid_pickup_date_does_not_crash_and_counts_as_missing(fixtures, emails):
    ex = json.loads(json.dumps(fixtures["E0004"]))
    ex["pickup_date"] = {"value": "next Tuesday", "source": "body", "quote": ex["pickup_date"]["quote"]}
    a, checks = assess("E0004", ex, emails)
    assert checks["pickup_date"]["status"] == "unconfirmed"
    assert a.bucket == rules.MISSING and "pickup_date" in a.missing
    checks["pickup_date"]["status"] = "confirmed"  # even if a stale check said confirmed
    email = emails["E0004"]
    atts = [parse_attachment(attachment_path(x)) for x in email["attachments"]]
    a = rules.assess(ex, checks, email, atts)
    assert a.bucket == rules.MISSING and any("not a valid date" in w for w in a.warnings)


def test_pickup_date_far_before_the_received_date_is_flagged():
    ex = {"pickup_date": {"value": "2026-01-05"}}
    checks = {"pickup_date": {"status": "confirmed"}}
    from datetime import date
    assert "before the received date" in rules.pickup_warnings(ex, checks, date(2026, 12, 20))[0]
    assert rules.pickup_warnings({"pickup_date": {"value": "2027-01-05"}}, checks, date(2026, 12, 20)) == []


def test_prompt_rolls_a_yearless_date_into_next_year():
    from quote_desk import extract
    assert '"5 January" → 2027-01-05' in extract.instructions()
