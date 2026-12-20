"""Citation check against adversarial and sloppy model output: a value must be in the quote, the quote in
the named source, and only the customer's own current text is citable."""
from types import SimpleNamespace

import pytest

from quote_desk import citations
from quote_desk.parse import Cell, Page, ParsedAttachment

BODY = ("Pick-up: 80331 München (DE)\nDelivery: Hamburg\nReady: 22/09/2026\nGoods: 2 x 40HC, furniture\n"
        "Gross weight: 2000 kg, 8 pallets, 12 cbm\nDangerous goods: UN1263, class 3\nIncoterm: Ex Works\n"
        "Regards, Anna")


def _check(field, value, quote, body=BODY, source="body", attachments=(), received="2026-09-07 08:00"):
    email = {"email_id": "x", "subject": "Quote request", "body": body, "received_at": received}
    ex = {field: {"value": value, "source": source, "quote": quote}}
    return citations.check(ex, email, list(attachments))[field]


def _status(*a, **k):
    return _check(*a, **k)["status"]


# --- values that do not follow from their quote --------------------------------------------------

@pytest.mark.parametrize("field, value, quote", [
    ("origin_city", "Hamburg", "Pick-up: 80331 München"),  # swapped city
    ("destination_city", "Munich", "Delivery: Hamburg"),
    ("containers", [{"type": "20GP", "count": 2}], "2 x 40HC"),  # wrong container type
    ("pickup_date", "2026-09-02", "Ready: 22/09/2026"),  # wrong date
    ("pickup_date", "not a date", "Ready: 22/09/2026"),
    ("un_number", "UN1993", "UN1263"),
    ("adr_class", "9", "UN1263, class 3"),
    ("incoterm", "DDP", "Regards, Anna"),
    ("origin_country", "IT", "80331 München (DE)"),
    ("commodity", "lithium batteries", "Goods: 2 x 40HC, furniture"),
    ("tail_lift", True, "Delivery: Hamburg"),  # a yes/no value needs a keyword in its quote
    ("dangerous_goods", False, "Goods: 2 x 40HC, furniture"),
])
def test_value_must_follow_from_the_quote(field, value, quote):
    c = _check(field, value, quote)
    assert c == {"status": "unconfirmed", "matched_source": "body", "reason": citations.VALUE_NOT_IN_QUOTE}


@pytest.mark.parametrize("field, value, quote", [
    ("origin_city", "Munich", "Pick-up: 80331 München"),  # alias table
    ("origin_country", "DE", "80331 München (DE)"),
    ("destination_city", "Hamburg", "Delivery: Hamburg"),
    ("containers", [{"type": "40HC", "count": 2}], "2 x 40HC"),
    ("pickup_date", "2026-09-22", "Ready: 22/09/2026"),
    ("un_number", "UN1263", "UN1263"),
    ("adr_class", "3", "UN1263, class 3"),
    ("incoterm", "EXW", "Incoterm: Ex Works"),  # synonym
    ("commodity", "furniture", "Goods: 2 x 40HC, furniture"),
    ("dangerous_goods", True, "Dangerous goods: UN1263"),
    ("gross_weight_kg", 2000, "Gross weight: 2000 kg"),
    ("pieces", 8, "8 pallets"),
    ("volume_cbm", 12, "12 cbm"),
])
def test_correct_values_are_confirmed(field, value, quote):
    assert _status(field, value, quote) == "confirmed"


def test_wrong_year_is_unconfirmed():
    assert _status("pickup_date", "2026-09-22", "Ready: 22/09/2025", body="Ready: 22/09/2025") == "unconfirmed"
    assert _status("pickup_date", "2026-09-22", "22 September 2025", body="22 September 2025") == "unconfirmed"


@pytest.mark.parametrize("value, quote, body", [
    ("2026-09-15", "Ready for pick-up: September 15", "Ready for pick-up: September 15"),
    ("2026-09-15", "Abholung am 15.09.", "Abholung am 15.09."),
    ("2026-09-15", "ritiro il 15 settembre", "ritiro il 15 settembre"),
    ("2026-09-08", "pick-up tomorrow", "pick-up tomorrow"),  # received 2026-09-07
    ("2026-09-11", "Abholung Freitag", "Abholung Freitag"),
])
def test_dates_in_other_forms(value, quote, body):
    assert _status("pickup_date", value, quote, body=body) == "confirmed"


@pytest.mark.parametrize("value, quote", [
    ("40GP", "1 x 40' container"), ("40HC", "1 x 40' HC"), ("40HC", "one 40 HQ"), ("40HC", "1x40'HC"),
    ("20GP", "2 x 20' standard"), ("20GP", "2x20DV"),
])
def test_container_type_spellings(value, quote):
    assert citations.value_consistent("containers", {"value": [{"type": value, "count": 1}], "quote": quote})


def test_40hc_is_not_a_40gp():
    assert not citations.value_consistent("containers", {"value": [{"type": "40GP", "count": 1}], "quote": "1 x 40' HC"})


# --- magnitudes: unit conversions only where the unit says so ------------------------------------

@pytest.mark.parametrize("field, value, quote, ok", [
    ("gross_weight_kg", 20, "2000 kg", False),  # no x100 / x0.01 for weights
    ("gross_weight_kg", 2, "2000 kg", False),
    ("gross_weight_kg", 8000, "8 pallets", False),  # pallets are not tonnes
    ("gross_weight_kg", 8000, "8 pallets, 3 t", False),
    ("gross_weight_kg", 8600, "8.6 t", True),
    ("gross_weight_kg", 8600, "8,6 to", True),
    ("gross_weight_kg", 8600, "Weight (t): 8.6", True),
    ("gross_weight_kg", 8, "8 to 10 pallets", True),
    ("gross_weight_kg", 8000, "8 to 10 pallets", False),
    ("volume_cbm", 0.12, "12 cbm", False),
    ("volume_cbm", 1200, "12 cbm", False),
    ("volume_cbm", 2.4, "2400 litres", True),
    ("loading_metres", 136, "13.6 ldm", False),
    ("pieces", 1, "pallets", False),  # a count of 1 needs a digit or a word for one
    ("pieces", 1, "one pallet", True),
    ("pieces", 1, "ein Paket", True),
    ("pieces", 12, "Pallets: 4", False),
])
def test_unit_aware_numbers(field, value, quote, ok):
    assert citations.value_consistent(field, {"value": value, "quote": quote}) is ok


def test_dimension_units():
    dims = [{"count": 2, "length_cm": 120, "width_cm": 80, "height_cm": 150}]
    ok = lambda q: citations.value_consistent("dimensions", {"value": dims, "quote": q})  # noqa: E731
    assert ok("2 pallets 1.2 x 0.8 x 1.5 m") and ok("2 x 120x80x150 cm") and ok("2 x 1200 x 800 x 1500 mm")
    assert not ok("2 pallets 1.2 x 0.8 x 1.5 cm") and not ok("2 x 12 x 8 x 15 cm")


# --- quote matching --------------------------------------------------------------------------------

def test_short_snippets_prove_nothing():
    assert not citations.quote_in("a … e", "Delivery: Rome, Italy")
    assert _status("destination_city", "Rome", "R … e", body="Delivery: Rome") == "unconfirmed"


def test_matches_are_whole_tokens():
    assert not citations.quote_in("120", "Weight 1200 kg")
    assert not citations.quote_in("8.6", "18.6 t") and not citations.quote_in("6 t", "8.6 t")
    assert not citations.quote_in("DE", "Delivery: Rome")
    assert citations.quote_in("DE", "Delivery: Berlin (DE)")
    assert citations.quote_in("Weight 1200", "Weight 1200 kg")


def test_one_character_class_quote_is_accepted_alone():
    assert _status("adr_class", "9", "9", body="Dangerous goods: UN3480 / 9") == "confirmed"


# --- what can be cited -----------------------------------------------------------------------------

def _pdf(name, text, scanned=False):
    return ParsedAttachment(name=name, kind="pdf", status="scan" if scanned else "ok",
                            pages=[Page(1, text, scanned=scanned)])


def test_attachment_file_name_is_not_citable():
    att = _pdf("Gross weight 9000 kg.pdf", "Packing list")
    assert _status("gross_weight_kg", 9000, "Gross weight 9000 kg", source="Gross weight 9000 kg.pdf",
                   attachments=[att]) == "unconfirmed"


def test_parser_markers_are_not_citable():
    att = _pdf("scan.pdf", "", scanned=True)
    texts = citations.source_texts({"subject": "", "body": ""}, [att])
    assert "scanned page" not in texts["scan.pdf"] and "Attachment" not in texts["scan.pdf"]
    assert _status("commodity", "scanned page", "[scanned page: no text layer, see image]", source="scan.pdf",
                   attachments=[att]) == "unconfirmed"


def test_excel_cells_stay_citable():
    att = ParsedAttachment(name="pl.xlsx", kind="xlsx", status="ok",
                           sheets={"S": [[Cell("H12", "2112")]]})
    assert _check("gross_weight_kg", 2112, "H12=2112", source="pl.xlsx!H12", attachments=[att]) == {
        "status": "confirmed", "matched_source": "pl.xlsx"}


def test_no_fallback_to_another_source():
    att = _pdf("order.pdf", "Gross weight: 900 kg")
    c = _check("gross_weight_kg", 900, "Gross weight: 900 kg", body="Please quote", attachments=[att])
    assert c["status"] == "unconfirmed" and "order.pdf" in c["reason"]
    assert _status("gross_weight_kg", 900, "Gross weight: 900 kg", body="Please quote", source="order.pdf p.1",
                   attachments=[att]) == "confirmed"


def test_source_name_must_name_an_attachment():
    att = _pdf("a.pdf", "Gross weight: 900 kg")
    assert _status("gross_weight_kg", 900, "Gross weight: 900 kg", source="a.pdfX", attachments=[att]) == "unconfirmed"


@pytest.mark.parametrize("body", [
    "Thanks, see below.\n> Delivery: Hamburg\n> Weight 900 kg",
    "Thanks.\n\nOn Mon, 7 Sep 2026 at 10:00, Sales <sales@x.example> wrote:\nDelivery: Hamburg",
    "Danke.\n\n-----Ursprüngliche Nachricht-----\nDelivery: Hamburg",
    "Grazie.\n\nDa: Sales <sales@x.example>\nInviato: lunedì 7 settembre 2026\nOggetto: offerta\nDelivery: Hamburg",
])
def test_quoted_history_is_not_citable(body):
    assert _status("destination_city", "Hamburg", "Delivery: Hamburg", body=body) == "unconfirmed"


def test_route_lines_that_look_like_headers_stay_citable():
    body = "Von: Hamburg\nNach: Mailand\nDatum: 15.09.2026\nGewicht 900 kg"
    assert _status("origin_city", "Hamburg", "Von: Hamburg", body=body) == "confirmed"
    body = "Da: Milano\nA: Roma\nData: 15/09/2026"
    assert _status("origin_city", "Milan", "Da: Milano", body=body) == "confirmed"


def test_check_works_with_text_only_attachment_objects():
    att = SimpleNamespace(name="x.pdf", text="--- Attachment x.pdf (pdf, ok) ---\n[p.1]\nWeight 900 kg")
    texts = citations.source_texts({"subject": "", "body": ""}, [att])
    assert texts["x.pdf"] == "Weight 900 kg"


def test_incoterm_code_synonyms():
    assert citations.incoterm_code("Ex Works") == "EXW" and citations.incoterm_code("ab Werk Augsburg") == "EXW"
    assert citations.incoterm_code("franco fabbrica") == "EXW" and citations.incoterm_code("FOB Ningbo") == "FOB"
    assert citations.incoterm_code("free") is None and citations.incoterm_code("EX ") is None
