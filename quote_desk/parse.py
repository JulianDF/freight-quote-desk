"""Attachments → text with references the model can cite.

- Excel: every non-empty cell as `A5=value`, one line per row, so a field can cite
  `packing_list.xlsx!H12`.
- PDF: text per page, cited as `request.pdf p.1`.
- A PDF page with no text layer is a scan: it is rendered to PNG for the model's image input.
- A file that cannot be opened is flagged `unreadable` with the reason; `parse_attachment` never
  raises (a malformed workbook or PDF becomes an unreadable attachment, not a lost request).
- Limits (constants below) keep one hostile or huge file from filling the model prompt or the
  server's memory; when a limit cuts a file short, `truncated` says so and the text shows a marker.
"""
from __future__ import annotations

import io
import json
import sys
import zipfile
from dataclasses import asdict, dataclass, field
from datetime import date, datetime
from pathlib import Path

import openpyxl
import pypdf
import pypdfium2 as pdfium

from quote_desk import config

# Fewer characters than this on a page → treat the page as a scan. Limitation: the text of a scanned
# page exists only in the model's image input, never in the parsed text, so it is not in the citation
# haystack (`citations.check`): a value read from a scan can cite its page but is not text-verified.
# There is no OCR step by design.
MIN_PAGE_TEXT_CHARS = 20

# Limits per attachment and for rendering scanned pages: config.py (names kept here).
MAX_XLSX_SHEETS = config.MAX_XLSX_SHEETS
MAX_XLSX_ROWS_PER_SHEET = config.MAX_XLSX_ROWS_PER_SHEET
MAX_XLSX_CELLS = config.MAX_XLSX_CELLS
MAX_XLSX_UNCOMPRESSED_BYTES = config.MAX_XLSX_UNCOMPRESSED_BYTES
MAX_CELL_CHARS = config.MAX_CELL_CHARS
MAX_TEXT_CHARS = config.MAX_TEXT_CHARS
MAX_PDF_PAGES = config.MAX_PDF_PAGES
MIN_PAGE_POINTS = config.MIN_PAGE_POINTS
MAX_PAGE_ASPECT = config.MAX_PAGE_ASPECT
MAX_RENDER_SIDE_PX = config.MAX_RENDER_SIDE_PX
MAX_RENDER_PIXELS = config.MAX_RENDER_PIXELS


class PageRenderError(ValueError):
    """A PDF page cannot be rendered to an image (invalid size, missing page, damaged file)."""


@dataclass
class Cell:
    ref: str  # e.g. H12
    value: str


@dataclass
class Page:
    number: int  # 1-based
    text: str
    scanned: bool = False


@dataclass
class ParsedAttachment:
    name: str
    kind: str  # xlsx or pdf
    status: str  # ok, scan, unreadable
    detail: str = ""
    sheets: dict[str, list[list[Cell]]] = field(default_factory=dict)  # sheet -> rows of cells
    pages: list[Page] = field(default_factory=list)
    truncated: str = ""  # non-empty when a size limit cut the file short: what was kept

    @property
    def text(self) -> str:
        """Plain text with references, as shown to the model and searched by the citation check."""
        out = [f"--- Attachment {self.name} ({self.kind}, {self.status}) ---"]
        if self.status == "unreadable":
            out.append(f"[unreadable: {self.detail}]")
        if self.truncated:
            out.append(f"[truncated: {self.truncated}]")
        for sheet, rows in self.sheets.items():
            if len(self.sheets) > 1:
                out.append(f"[sheet {sheet}]")
            for row in rows:
                out.append(" | ".join(f"{c.ref}={c.value}" for c in row))
        for page in self.pages:
            out.append(f"[p.{page.number}]" + (" [scanned page: no text layer, see image]" if page.scanned else ""))
            if page.text:
                out.append(page.text)
        return "\n".join(out)

    def to_dict(self) -> dict:
        d = asdict(self)
        d["text"] = self.text
        return d


def _cell_text(value) -> str:
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    if isinstance(value, datetime):
        return value.date().isoformat() if value.time() == datetime.min.time() else value.isoformat(" ")
    if isinstance(value, date):
        return value.isoformat()
    return " ".join(str(value).split())


def _truncate_cell(text: str) -> str:
    return text if len(text) <= MAX_CELL_CHARS else text[:MAX_CELL_CHARS] + "..."


def _zip_too_big(path: Path) -> bool:
    try:
        with zipfile.ZipFile(path) as z:
            return sum(i.file_size for i in z.infolist()) > MAX_XLSX_UNCOMPRESSED_BYTES
    except Exception:
        return False  # not readable as a zip: load_workbook reports it


def parse_xlsx(path: Path) -> ParsedAttachment:
    att = ParsedAttachment(path.name, "xlsx", "ok")
    if not zipfile.is_zipfile(path):
        att.status, att.detail = "unreadable", "not a valid Excel file (damaged or not xlsx)"
        return att
    if _zip_too_big(path):
        att.status, att.detail = "unreadable", "Excel file is too large when unpacked"
        return att
    try:
        wb = openpyxl.load_workbook(path, data_only=True, read_only=True)
    except Exception as e:  # damaged archive, missing parts, etc.
        att.status, att.detail = "unreadable", f"Excel file could not be opened: {type(e).__name__}"
        return att
    cells_kept = chars_kept = 0
    notes: list[str] = []
    try:
        sheets = list(wb.worksheets)
        if len(sheets) > MAX_XLSX_SHEETS:
            notes.append(f"only the first {MAX_XLSX_SHEETS} of {len(sheets)} sheets read")
            sheets = sheets[:MAX_XLSX_SHEETS]
        for ws in sheets:
            if cells_kept >= MAX_XLSX_CELLS or chars_kept >= MAX_TEXT_CHARS:
                notes.append(f"sheet {ws.title!r} skipped")
                continue
            rows = []
            try:
                ws.reset_dimensions()  # read-only mode trusts <dimension>; a file can declare A1:A1
                for n, row in enumerate(ws.iter_rows(), start=1):
                    if n > MAX_XLSX_ROWS_PER_SHEET:
                        notes.append(f"sheet {ws.title!r} cut after {MAX_XLSX_ROWS_PER_SHEET} rows")
                        break
                    cells = [Cell(c.coordinate, _truncate_cell(_cell_text(c.value))) for c in row
                             if c.value is not None and str(c.value).strip() != ""]
                    if not cells:
                        continue
                    size = sum(len(c.value) + len(c.ref) + 4 for c in cells)
                    if cells_kept + len(cells) > MAX_XLSX_CELLS or chars_kept + size > MAX_TEXT_CHARS:
                        notes.append(f"sheet {ws.title!r} cut at row {n}: cell or text limit reached")
                        break
                    cells_kept += len(cells)
                    chars_kept += size
                    rows.append(cells)
            except Exception as e:  # bad cell value or truncated sheet XML: keep what was read
                notes.append(f"sheet {ws.title!r} could not be read completely: {type(e).__name__}")
            att.sheets[ws.title] = rows
    except Exception as e:
        att.status, att.detail = "unreadable", f"Excel file could not be read: {type(e).__name__}"
        return att
    finally:
        try:
            wb.close()
        except Exception:
            pass
    if not any(att.sheets.values()):
        att.status = "unreadable"
        att.detail = "Excel file has no data" + ("" if not notes else " (" + "; ".join(notes) + ")")
    elif notes:
        att.truncated = "; ".join(notes)
        att.detail = "some of the file was not read: " + att.truncated
    return att


def _page_size_ok(width: float, height: float) -> bool:
    if not (width >= MIN_PAGE_POINTS and height >= MIN_PAGE_POINTS):
        return False
    return max(width, height) / min(width, height) <= MAX_PAGE_ASPECT


def _mediabox_ok(page) -> bool:
    try:
        w, h = float(page.mediabox.width), float(page.mediabox.height)
        return _page_size_ok(h, w) if (page.rotation or 0) % 180 else _page_size_ok(w, h)
    except Exception:
        return False


def parse_pdf(path: Path) -> ParsedAttachment:
    att = ParsedAttachment(path.name, "pdf", "ok")
    texts: list[str] = []
    bad_size: set[int] = set()
    try:
        reader = pypdf.PdfReader(path)
        total = len(reader.pages)
        for i, p in enumerate(reader.pages):
            if i >= MAX_PDF_PAGES:
                break
            text = (p.extract_text() or "").strip()
            texts.append(text)
            if len(text) < MIN_PAGE_TEXT_CHARS and not _mediabox_ok(p):
                bad_size.add(i + 1)
    except pypdf.errors.LimitReachedError:
        att.status, att.detail = "unreadable", "PDF content is too large to read (decompression limit)"
        return att
    except Exception as e:
        att.status, att.detail = "unreadable", f"PDF could not be opened: {type(e).__name__}"
        return att
    notes: list[str] = []
    if total > MAX_PDF_PAGES:
        notes.append(f"only the first {MAX_PDF_PAGES} of {total} pages read")
    chars = 0
    for i, text in enumerate(texts, start=1):
        if chars + len(text) > MAX_TEXT_CHARS:
            text = text[:max(0, MAX_TEXT_CHARS - chars)]
            notes.append(f"text cut at p.{i}: character limit reached")
        chars += len(text)
        scanned = len(text) < MIN_PAGE_TEXT_CHARS
        if scanned and i in bad_size:  # cannot be rendered for the model: not offered as a scan
            att.pages.append(Page(i, "", False))
            notes.append(f"p.{i} has no text and an invalid page size")
            continue
        att.pages.append(Page(i, "" if scanned else text, scanned))
    readable = [p for p in att.pages if p.scanned or p.text]
    if not att.pages:
        att.status, att.detail = "unreadable", "PDF has no pages"
    elif not readable:
        att.status, att.detail = "unreadable", "PDF has no readable pages (" + "; ".join(notes) + ")"
    elif all(p.scanned for p in att.pages):
        att.status, att.detail = "scan", "no text layer: pages rendered as images"
    elif any(p.scanned for p in att.pages):
        att.detail = "some pages have no text layer: " + ", ".join(
            f"p.{p.number}" for p in att.pages if p.scanned)
    if notes:
        att.truncated = "; ".join(notes)
        att.detail = (att.detail + "; " if att.detail else "") + att.truncated
    return att


def parse_attachment(path: Path) -> ParsedAttachment:
    """Never raises: any failure is returned as an `unreadable` attachment with the reason."""
    path = Path(path)
    suffix = path.suffix.lower()
    try:
        if suffix == ".xlsx":
            return parse_xlsx(path)
        if suffix == ".pdf":
            return parse_pdf(path)
    except Exception as e:  # last line of defence: the parsers handle the known cases themselves
        return ParsedAttachment(path.name, suffix.lstrip("."), "unreadable",
                                f"file could not be read: {type(e).__name__}")
    return ParsedAttachment(path.name, suffix.lstrip("."), "unreadable", f"unsupported file type {suffix}")


def render_page_png(path: Path, page_number: int = 1, width_px: int = 1100) -> bytes:
    """Render one PDF page to PNG bytes (for the model's image input and page previews).

    The image is at most MAX_RENDER_SIDE_PX on a side and MAX_RENDER_PIXELS in all, whatever the page's
    declared size. A page with a degenerate size raises PageRenderError (never a crash or a huge image)."""
    try:
        pdf = pdfium.PdfDocument(str(path))
    except Exception as e:
        raise PageRenderError(f"PDF could not be opened: {type(e).__name__}") from e
    try:
        if not 1 <= page_number <= len(pdf):
            raise PageRenderError(f"page {page_number} does not exist")
        page = pdf[page_number - 1]
        width, height = float(page.get_width()), float(page.get_height())
        if not _page_size_ok(width, height):
            raise PageRenderError(f"page {page_number} has an invalid size ({width:g} x {height:g} pt)")
        scale = min(width_px / width, MAX_RENDER_SIDE_PX / width, MAX_RENDER_SIDE_PX / height,
                    (MAX_RENDER_PIXELS / (width * height)) ** 0.5)
        try:
            image = page.render(scale=scale).to_pil().convert("L")
        except Exception as e:
            raise PageRenderError(f"page {page_number} could not be rendered: {type(e).__name__}") from e
        buf = io.BytesIO()
        image.save(buf, format="PNG", optimize=True)
        return buf.getvalue()
    finally:
        pdf.close()


def attachment_path(ref: str) -> Path:
    """Email attachment references look like `attachments/E0004_packing_list.xlsx`."""
    return config.INBOX_DIR / ref


def parse_all(emails_file: Path = config.EMAILS_FILE) -> dict[str, list[ParsedAttachment]]:
    """email_id -> parsed attachments, for every email in the inbox."""
    out = {}
    with emails_file.open(encoding="utf-8") as f:
        for line in f:
            email = json.loads(line)
            out[email["email_id"]] = [parse_attachment(attachment_path(a)) for a in email["attachments"]]
    return out


if __name__ == "__main__":
    parsed = parse_all()
    atts = [a for group in parsed.values() for a in group]
    by_status = {}
    for a in atts:
        by_status.setdefault((a.kind, a.status), []).append(a.name)
    print(f"{len(atts)} attachments on {sum(1 for g in parsed.values() if g)} emails")
    for (kind, status), names in sorted(by_status.items()):
        extra = "" if status == "ok" else ": " + ", ".join(names)
        print(f"  {kind:4} {status:10} {len(names):3}{extra}")
    if len(sys.argv) > 1:
        for a in atts:
            if a.name in sys.argv[1:]:
                print(a.text)
