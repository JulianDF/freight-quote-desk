"""Attachments → text with references the model can cite.

- Excel: every non-empty cell as `A5=value`, one line per row, so a field can cite
  `packing_list.xlsx!H12`.
- PDF: text per page, cited as `request.pdf p.1`.
- A PDF page with no text layer is a scan: it is rendered to PNG for the model's image input.
- A file that cannot be opened is flagged `unreadable` with the reason; it never crashes the run.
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

MIN_PAGE_TEXT_CHARS = 20  # fewer characters than this on a page → treat the page as a scan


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

    @property
    def text(self) -> str:
        """Plain text with references, as shown to the model and searched by the citation check."""
        out = [f"--- Attachment {self.name} ({self.kind}, {self.status}) ---"]
        if self.status == "unreadable":
            out.append(f"[unreadable: {self.detail}]")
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


def parse_xlsx(path: Path) -> ParsedAttachment:
    att = ParsedAttachment(path.name, "xlsx", "ok")
    if not zipfile.is_zipfile(path):
        att.status, att.detail = "unreadable", "not a valid Excel file (damaged or not xlsx)"
        return att
    try:
        wb = openpyxl.load_workbook(path, data_only=True, read_only=True)
    except Exception as e:  # damaged archive, missing parts, etc.
        att.status, att.detail = "unreadable", f"Excel file could not be opened: {type(e).__name__}"
        return att
    for ws in wb.worksheets:
        rows = []
        for row in ws.iter_rows():
            cells = [Cell(c.coordinate, _cell_text(c.value)) for c in row
                     if c.value is not None and str(c.value).strip() != ""]
            if cells:
                rows.append(cells)
        att.sheets[ws.title] = rows
    wb.close()
    if not any(att.sheets.values()):
        att.status, att.detail = "unreadable", "Excel file has no data"
    return att


def parse_pdf(path: Path) -> ParsedAttachment:
    att = ParsedAttachment(path.name, "pdf", "ok")
    try:
        reader = pypdf.PdfReader(path)
        texts = [(p.extract_text() or "").strip() for p in reader.pages]
    except Exception as e:
        att.status, att.detail = "unreadable", f"PDF could not be opened: {type(e).__name__}"
        return att
    for i, text in enumerate(texts, start=1):
        scanned = len(text) < MIN_PAGE_TEXT_CHARS
        att.pages.append(Page(i, "" if scanned else text, scanned))
    if not att.pages:
        att.status, att.detail = "unreadable", "PDF has no pages"
    elif all(p.scanned for p in att.pages):
        att.status, att.detail = "scan", "no text layer: pages rendered as images"
    elif any(p.scanned for p in att.pages):
        att.detail = "some pages have no text layer: " + ", ".join(
            f"p.{p.number}" for p in att.pages if p.scanned)
    return att


def parse_attachment(path: Path) -> ParsedAttachment:
    path = Path(path)
    suffix = path.suffix.lower()
    if suffix == ".xlsx":
        return parse_xlsx(path)
    if suffix == ".pdf":
        return parse_pdf(path)
    return ParsedAttachment(path.name, suffix.lstrip("."), "unreadable", f"unsupported file type {suffix}")


def render_page_png(path: Path, page_number: int = 1, width_px: int = 1100) -> bytes:
    """Render one PDF page to PNG bytes (for the model's image input and page previews)."""
    pdf = pdfium.PdfDocument(str(path))
    try:
        page = pdf[page_number - 1]
        scale = width_px / page.get_width()
        image = page.render(scale=scale).to_pil().convert("L")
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
