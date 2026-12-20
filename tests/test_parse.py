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


# --- hostile and oversized files --------------------------------------------------------------------
import io
import zipfile

import openpyxl
from pypdf import PdfWriter

from quote_desk import parse


def _xlsx(path, rows, patch=None):
    wb = openpyxl.Workbook()
    ws = wb.active
    for r in rows:
        ws.append(r)
    buf = io.BytesIO()
    wb.save(buf)
    data = buf.getvalue()
    if patch:
        zin, out = zipfile.ZipFile(io.BytesIO(data)), io.BytesIO()
        with zipfile.ZipFile(out, "w") as z:
            for i in zin.infolist():
                c = zin.read(i.filename)
                z.writestr(i.filename, patch(i.filename, c))
        data = out.getvalue()
    path.write_bytes(data)
    return path


def _blank_pdf(path, width, height, pages=1):
    w = PdfWriter()
    for _ in range(pages):
        w.add_blank_page(width=width, height=height)
    w.write(path)
    return path


def test_xlsx_with_a_bad_number_is_unreadable_not_an_exception(tmp_path):
    p = _xlsx(tmp_path / "bad.xlsx", [["weight", "kg"], [1, 2]],
              lambda n, c: c.replace(b"<v>1</v>", b"<v>1,5</v>") if n.endswith("sheet1.xml") else c)
    a = parse_attachment(p)  # must not raise
    assert a.status in ("ok", "unreadable")
    assert a.status == "unreadable" or a.truncated


def test_xlsx_with_truncated_sheet_xml_does_not_raise(tmp_path):
    p = _xlsx(tmp_path / "cut.xlsx", [["a", "b"], [1, 2], [3, 4]],
              lambda n, c: c[: len(c) // 2] if n.endswith("sheet1.xml") else c)
    a = parse_attachment(p)
    assert a.status in ("ok", "unreadable") and a.name == "cut.xlsx"


def test_xlsx_wrong_declared_dimension_is_ignored(tmp_path):
    p = _xlsx(tmp_path / "dim.xlsx", [["a", "b"], [1, 2], [3, 4]],
              lambda n, c: c.replace(b'ref="A1:B3"', b'ref="A1:A1"') if n.endswith("sheet1.xml") else c)
    a = parse_attachment(p)
    assert a.status == "ok" and "B3=4" in a.text


def test_xlsx_cell_limit_marks_truncation(tmp_path, monkeypatch):
    monkeypatch.setattr(parse, "MAX_XLSX_CELLS", 10)
    p = _xlsx(tmp_path / "big.xlsx", [[i, i + 1, i + 2] for i in range(20)])
    a = parse_attachment(p)
    assert a.status == "ok" and a.truncated and "[truncated:" in a.text
    assert sum(len(r) for rows in a.sheets.values() for r in rows) <= 10


def test_xlsx_row_limit_stops_a_sheet_of_blank_rows(tmp_path, monkeypatch):
    monkeypatch.setattr(parse, "MAX_XLSX_ROWS_PER_SHEET", 5)
    p = _xlsx(tmp_path / "rows.xlsx", [[i] for i in range(30)])
    a = parse_attachment(p)
    assert "A5=4" in a.text and "A6=5" not in a.text and a.truncated


def test_xlsx_unpacked_size_guard(tmp_path, monkeypatch):
    monkeypatch.setattr(parse, "MAX_XLSX_UNCOMPRESSED_BYTES", 100)
    a = parse_attachment(_xlsx(tmp_path / "z.xlsx", [[1, 2]]))
    assert a.status == "unreadable" and "too large" in a.detail


def test_pdf_page_cap_and_marker(tmp_path, monkeypatch):
    monkeypatch.setattr(parse, "MAX_PDF_PAGES", 3)
    a = parse_attachment(_blank_pdf(tmp_path / "many.pdf", 100, 100, pages=10))
    assert len(a.pages) == 3 and a.truncated and "only the first 3 of 10 pages" in a.text


def test_pdf_degenerate_page_is_not_offered_as_a_scan(tmp_path):
    a = parse_attachment(_blank_pdf(tmp_path / "zero.pdf", 0.0001, 100))
    assert a.status == "unreadable" and not any(p.scanned for p in a.pages)


def test_render_rejects_degenerate_and_clamps_extreme_pages(tmp_path):
    with pytest.raises(parse.PageRenderError):
        render_page_png(_blank_pdf(tmp_path / "tiny.pdf", 0.0001, 100))
    with pytest.raises(parse.PageRenderError):
        render_page_png(_blank_pdf(tmp_path / "thin.pdf", 1, 14400))  # aspect ratio 14400
    with pytest.raises(parse.PageRenderError):
        render_page_png(_blank_pdf(tmp_path / "ok.pdf", 100, 100), page_number=2)
    from PIL import Image
    png = render_page_png(_blank_pdf(tmp_path / "tall.pdf", 10, 200), 1, 100_000)  # absurd width request
    w, h = Image.open(io.BytesIO(png)).size
    assert max(w, h) <= parse.MAX_RENDER_SIDE_PX


def test_pdf_over_the_decompression_limit_is_unreadable_not_a_scan(tmp_path, monkeypatch):
    path = _blank_pdf(tmp_path / "limit.pdf", 100, 100)

    def boom(self, *a, **k):
        raise parse.pypdf.errors.LimitReachedError("too big")
    monkeypatch.setattr(parse.pypdf.PageObject, "extract_text", boom)
    a = parse_attachment(path)
    assert a.status == "unreadable" and "too large" in a.detail


def test_parse_attachment_never_raises(tmp_path, monkeypatch):
    monkeypatch.setattr(parse, "parse_xlsx", lambda p: (_ for _ in ()).throw(RuntimeError("boom")))
    f = tmp_path / "x.xlsx"
    f.write_bytes(b"x")
    a = parse_attachment(f)
    assert a.status == "unreadable" and "RuntimeError" in a.detail
