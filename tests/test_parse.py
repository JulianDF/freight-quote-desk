"""Attachment parsing on the demo inbox attachments: all 71 parse or are flagged."""
from collections import Counter

import pytest

from quote_desk import config
from quote_desk.parse import attachment_path, parse_all, parse_attachment, render_page_png


@pytest.fixture(scope="module")
def parsed():
    return parse_all()


def test_every_attachment_parses_or_is_flagged(parsed):
    atts = [a for group in parsed.values() for a in group]
    assert len(atts) == 71
    assert Counter((a.kind, a.status) for a in atts) == {
        ("xlsx", "ok"): 34, ("xlsx", "unreadable"): 3, ("pdf", "ok"): 31, ("pdf", "scan"): 3}
    for a in atts:
        assert a.status == "ok" or a.detail, f"{a.name} flagged without a reason"
        assert a.text.startswith(f"--- Attachment {a.name}")


def test_xlsx_cells_keep_their_addresses():
    a = parse_attachment(attachment_path("attachments/E0004_packing_list.xlsx"))
    cells = {c.ref: c.value for rows in a.sheets.values() for row in rows for c in row}
    assert cells["H4"] == "Gross weight (kg)"
    assert cells["H12"] == "2112"  # total, written as an integer
    assert cells["E5"] == "120" and cells["D6"] == "IND"
    assert "B12=Total | C12=6 | H12=2112" in a.text


def test_german_packing_list_decimals():
    a = parse_attachment(attachment_path("attachments/E0037_packliste.xlsx"))
    assert "H4=Bruttogewicht kg" in a.text
    assert "H9=3290.1" in a.text


def test_pdf_text_by_page():
    a = parse_attachment(attachment_path("attachments/E0005_transport_request.pdf"))
    assert a.status == "ok" and len(a.pages) == 1
    assert "UN3480" in a.pages[0].text and a.text.splitlines()[1] == "[p.1]"


def test_corrupt_xlsx_is_unreadable_not_a_crash():
    a = parse_attachment(attachment_path("attachments/E0039_packing_list.xlsx"))
    assert a.status == "unreadable" and "not a valid Excel file" in a.detail
    assert a.sheets == {}


def test_scan_is_flagged_and_renders_to_png():
    path = attachment_path("attachments/E0032_scan.pdf")
    a = parse_attachment(path)
    assert a.status == "scan" and a.pages[0].scanned and a.pages[0].text == ""
    png = render_page_png(path, 1, width_px=400)
    assert png[:8] == b"\x89PNG\r\n\x1a\n" and len(png) > 1000


def test_unsupported_file_type(tmp_path):
    f = tmp_path / "note.docx"
    f.write_bytes(b"x")
    assert parse_attachment(f).status == "unreadable"


def test_inbox_paths_come_from_config():
    assert attachment_path("attachments/x.pdf") == config.INBOX_DIR / "attachments" / "x.pdf"
