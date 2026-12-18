"""Rate sheet import: a forwarder's Excel workbook becomes the CSV rate sheets the pricing engine reads.

The target format is derived from `quote_desk/pricing.py` (`RateBook`) and documented in
`docs/rate-sheets.md`. Public entry points:

    inspect_workbook(path_or_bytes)                    -> WorkbookReport
    import_workbook(path_or_bytes, target_dir, ...)    -> ImportReport

CLI: `python -m quote_desk.rate_sheet_import <workbook> --out <dir> [--dry-run]`.

Every output row keeps `source_workbook`, `source_sheet` and `source_row` (the Excel row number) as
extra columns after the engine's own columns, so a cost line can be traced back to the workbook.
Nothing is written when any row has an error; files are replaced one by one from a temp directory.
"""
from __future__ import annotations

import argparse
import csv
import io
import json
import os
import re
import shutil
import sys
import tempfile
import zipfile
from dataclasses import asdict, dataclass, field
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import BinaryIO

DEFAULT_MAX_BYTES = 10 * 1024 * 1024  # workbook file size limit
MAX_UNCOMPRESSED_BYTES = 200 * 1024 * 1024  # zip bomb guard
MAX_ROWS_PER_SHEET = 50_000
HEADER_SCAN_ROWS = 30
PROVENANCE_COLUMNS = ("source_workbook", "source_sheet", "source_row")
MANIFEST_NAME = "import_manifest.json"
ENGINE_CURRENCIES = {"EUR", "USD"}
KNOWN_CURRENCIES = {
    "EUR", "USD", "GBP", "CHF", "SEK", "NOK", "DKK", "PLN", "CZK", "HUF", "RON", "BGN", "TRY", "CNY",
    "JPY", "HKD", "SGD", "INR", "AED", "CAD", "AUD", "NZD", "ZAR", "BRL", "MXN", "KRW", "THB", "VND",
    "ILS", "RUB", "UAH", "MYR", "IDR", "PHP",
}


class WorkbookRejected(ValueError):
    """The file cannot be read safely or is not a supported workbook; the message says why."""


# --- Target format ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Col:
    name: str
    kind: str  # text, code, country, int, num, date_from, date_to, band, unit, countries, currency
    required: bool = True
    synonyms: tuple[str, ...] = ()


@dataclass(frozen=True)
class SheetType:
    key: str
    file_name: str  # output name; the engine finds it by the pattern in pricing.py
    description: str
    columns: tuple[Col, ...]
    dup_key: tuple[str, ...]  # columns identifying a rate; same key with overlapping validity is an error
    hints: tuple[str, ...] = ()  # words in a sheet name that suggest this type
    dated: bool = True

    @property
    def required(self) -> list[Col]:
        return [c for c in self.columns if c.required]


_VF = Col("valid_from", "date_from", True, ("valid from", "effective from", "from date", "start date", "valid start", "validity from", "start"))
_VT = Col("valid_to", "date_to", True, ("valid to", "valid until", "valid thru", "effective to", "to date", "end date", "expiry", "expires", "expiry date", "validity to", "end"))
_CUR = Col("currency", "currency", False, ("ccy", "curr"))

SHEET_TYPES: dict[str, SheetType] = {t.key: t for t in (
    SheetType("groupage", "road_groupage_tariff.csv",
              "Road groupage tariff: one row per distance band.",
              (Col("distance_band_km", "band", synonyms=("distance band", "band", "km band", "distance km", "distance")),
               Col("minimum_charge_eur", "num", synonyms=("minimum charge", "min charge", "minimum", "min eur", "minimum eur")),
               Col("eur_per_100kg_0_300", "num", synonyms=("0-300 kg", "0 300", "up to 300 kg", "eur per 100kg 0 300")),
               Col("eur_per_100kg_301_500", "num", synonyms=("301-500 kg", "301 500", "eur per 100kg 301 500")),
               Col("eur_per_100kg_501_1000", "num", synonyms=("501-1000 kg", "501 1000", "eur per 100kg 501 1000")),
               Col("eur_per_100kg_1001_2500", "num", synonyms=("1001-2500 kg", "1001 2500", "eur per 100kg 1001 2500")),
               Col("eur_per_100kg_2501_5000", "num", synonyms=("2501-5000 kg", "2501 5000", "eur per 100kg 2501 5000")),
               Col("eur_per_100kg_5001_10000", "num", synonyms=("5001-10000 kg", "5001 10000", "eur per 100kg 5001 10000")),
               _VF, _VT,
               Col("network_countries", "countries", synonyms=("network", "countries", "covered countries", "served countries"))),
              ("distance_band_km",), ("groupage", "ltl", "tariff")),
    SheetType("ftl", "road_ftl_rates.csv",
              "Road full truck load rates: one row per lane and carrier.",
              (Col("lane_id", "text", False, ("lane", "lane id", "lane no", "id", "ref")),
               Col("origin_city", "text", synonyms=("origin", "from", "from city", "origin town", "pickup city", "loading city")),
               Col("origin_country", "country", synonyms=("origin cc", "from country", "origin ctry", "origin country code")),
               Col("destination_city", "text", synonyms=("destination", "dest", "to", "to city", "destination town", "delivery city", "dest city")),
               Col("destination_country", "country", synonyms=("destination cc", "dest country", "to country", "dest ctry", "destination country code")),
               Col("carrier", "text", synonyms=("haulier", "carrier name", "trucker", "subcontractor")),
               Col("distance_km", "int", False, ("km", "distance", "road km")),
               Col("rate_eur_excl_fuel", "num", synonyms=("rate", "rate eur", "price", "eur", "rate excl fuel", "rate eur excl fuel", "freight eur", "base rate")),
               Col("transit_days", "int", False, ("transit", "transit time", "days", "tt")),
               _VF, _VT),
              ("origin_city", "destination_city", "carrier"), ("ftl", "full truck", "truck")),
    SheetType("fcl", "sea_fcl_rates.csv",
              "Sea FCL rates: one row per port pair and carrier, USD per container.",
              (Col("port_of_loading", "code", synonyms=("pol", "pol code", "loading port code", "port of loading code", "origin port code")),
               Col("pol_name", "text", synonyms=("pol name", "loading port", "port of loading", "origin port")),
               Col("port_of_discharge", "code", synonyms=("pod", "pod code", "discharge port code", "port of discharge code", "destination port code")),
               Col("pod_name", "text", synonyms=("pod name", "discharge port", "port of discharge", "destination port")),
               Col("carrier", "text", synonyms=("shipping line", "line", "carrier name", "liner")),
               Col("usd_20GP", "num", synonyms=("20gp", "20 gp", "20ft", "20 dv", "20dc", "20 usd", "usd 20")),
               Col("usd_40GP", "num", synonyms=("40gp", "40 gp", "40ft", "40 dv", "40dc", "40 usd", "usd 40")),
               Col("usd_40HC", "num", synonyms=("40hc", "40 hc", "40hq", "40 high cube", "40 hc usd", "usd 40hc")),
               Col("transit_days", "int", False, ("transit", "transit time", "days", "tt")),
               _VF, _VT),
              ("port_of_loading", "port_of_discharge", "carrier"), ("fcl", "container", "sea fcl")),
    SheetType("lcl", "sea_lcl_rates.csv",
              "Sea LCL rates: one row per port pair and consolidator, USD per weight/measurement unit.",
              (Col("port_of_loading", "code", synonyms=("pol", "pol code", "loading port code", "origin port code")),
               Col("port_of_discharge", "code", synonyms=("pod", "pod code", "discharge port code", "destination port code")),
               Col("consolidator", "text", synonyms=("carrier", "consol", "agent", "nvocc")),
               Col("usd_per_wm", "num", synonyms=("usd per w/m", "usd/wm", "usd per wm", "rate per wm", "rate usd wm", "per wm", "usd w/m", "rate")),
               Col("minimum_wm", "num", synonyms=("minimum w/m", "min wm", "min w/m", "minimum wm", "min chargeable")),
               Col("transit_days", "int", False, ("transit", "transit time", "days", "tt")),
               _VF, _VT),
              ("port_of_loading", "port_of_discharge", "consolidator"), ("lcl", "consol", "groupage sea")),
    SheetType("surcharges", "surcharges_and_fees.csv",
              "Surcharges and fees, identified by code, including the EURUSD conversion row.",
              (Col("code", "code", synonyms=("surcharge code", "fee code", "charge code", "surcharge")),
               Col("description", "text", False, ("name", "charge", "charge name", "fee", "text")),
               Col("applies_to", "text", synonyms=("applies", "scope", "mode", "service", "applicable to")),
               Col("amount", "num", synonyms=("value", "rate", "price", "charge amount", "fee amount")),
               Col("unit", "unit", synonyms=("uom", "basis", "unit of measure", "per")),
               _CUR, _VF, _VT),
              ("code",), ("surcharge", "fee", "ancillary", "accessorial")),
    SheetType("distances", "distance_table_km.csv",
              "Road distance table between cities (no validity dates).",
              (Col("from_city", "text", synonyms=("from", "origin", "origin city", "city a")),
               Col("to_city", "text", synonyms=("to", "destination", "destination city", "dest", "city b")),
               Col("road_km", "int", synonyms=("km", "distance", "distance km", "road distance", "kilometres", "kilometers"))),
              ("from_city", "to_city"), ("distance", "km"), dated=False),
)}

# Surcharge codes pricing.py looks up. EURUSD is needed by every sea quote (missing -> error).
ENGINE_FEE_CODES = ("ADR_GROUPAGE", "ADR_FTL", "TAIL_LIFT", "PRIVATE", "THC_20GP", "THC_40", "DOC", "CUSTOMS",
                    "ORIGIN_EXW", "ORIGIN_EXW_LCL", "ORIGIN_DOCS", "HAZ_SEA_FCL", "HAZ_SEA_LCL", "CFS",
                    "HAULAGE_KM", "HAULAGE_MIN")


def _norm(text) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(text).casefold())


def _synonym_index(t: SheetType) -> dict[str, str]:
    idx: dict[str, str] = {}
    for c in t.columns:
        for alias in (c.name, *c.synonyms):
            idx.setdefault(_norm(alias), c.name)
    return idx


_SYN = {k: _synonym_index(t) for k, t in SHEET_TYPES.items()}


# --- Reports ---------------------------------------------------------------------------------

@dataclass
class Issue:
    severity: str  # error | warning
    message: str
    sheet: str | None = None
    row: int | None = None
    column: str | None = None

    def __str__(self) -> str:
        where = " ".join(p for p in (
            f"sheet '{self.sheet}'" if self.sheet else "", f"row {self.row}" if self.row else "",
            f"column '{self.column}'" if self.column else "") if p)
        return f"{self.severity}: {where + ': ' if where else ''}{self.message}"


@dataclass
class SheetReport:
    name: str
    visible: bool
    header_row: int | None
    sheet_type: str | None  # key of SHEET_TYPES, or None when nothing matches
    match: str  # "full" (all required columns found), "partial", "none"
    columns: dict[str, str]  # canonical column -> header text in the workbook
    missing_required: list[str]
    unmapped_headers: list[str]
    data_rows: int
    column_index: dict[str, int] = field(default_factory=dict)  # canonical column -> 0-based position


@dataclass
class WorkbookReport:
    source_name: str
    size_bytes: int
    sheets: list[SheetReport]
    warnings: list[Issue] = field(default_factory=list)

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class ImportReport:
    source_name: str
    ok: bool
    dry_run: bool
    target_dir: str
    files: dict[str, int] = field(default_factory=dict)  # output file name -> data rows
    errors: list[Issue] = field(default_factory=list)
    warnings: list[Issue] = field(default_factory=list)
    sheets: list[SheetReport] = field(default_factory=list)
    written: bool = False

    def to_dict(self) -> dict:
        return asdict(self)


# --- Loading and safety checks -----------------------------------------------------------------

def _read_bytes(src, max_bytes: int) -> tuple[bytes, str]:
    name = "workbook.xlsx"
    if isinstance(src, (bytes, bytearray)):
        data = bytes(src)
    elif isinstance(src, (str, os.PathLike)):
        p = Path(src)
        name = p.name
        suffix = p.suffix.lower()
        if suffix in (".xlsm", ".xltm", ".xlsb", ".xls", ".xlam"):
            raise WorkbookRejected(f"{name}: {suffix} files are not accepted (macro-enabled or legacy format). "
                                   "Save a copy as a plain .xlsx workbook without macros.")
        if not p.is_file():
            raise WorkbookRejected(f"{name}: file not found")
        if p.stat().st_size > max_bytes:
            raise WorkbookRejected(f"{name}: file is {p.stat().st_size // 1024} KiB, over the {max_bytes // 1024} KiB limit")
        data = p.read_bytes()
    else:
        data = src.read()
        name = Path(getattr(src, "name", name) or name).name
    if len(data) > max_bytes:
        raise WorkbookRejected(f"{name}: file is {len(data) // 1024} KiB, over the {max_bytes // 1024} KiB limit")
    return data, name


def _check_container(data: bytes, name: str) -> None:
    if data[:8] == b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1":
        raise WorkbookRejected(f"{name}: the file is encrypted (password protected) or in the old .xls format. "
                               "Remove the password and save it as .xlsx.")
    if not zipfile.is_zipfile(io.BytesIO(data)):
        raise WorkbookRejected(f"{name}: not an .xlsx workbook")
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        names = z.namelist()
        if "xl/workbook.xml" not in names:
            raise WorkbookRejected(f"{name}: not an .xlsx workbook (no xl/workbook.xml)")
        if any(n.lower().endswith("vbaproject.bin") for n in names):
            raise WorkbookRejected(f"{name}: the workbook contains macros. Save a copy as a plain .xlsx without macros.")
        try:
            ctypes = z.read("[Content_Types].xml").decode("utf-8", "replace")
        except KeyError:
            raise WorkbookRejected(f"{name}: not an .xlsx workbook (no content types)")
        if "macroEnabled" in ctypes:
            raise WorkbookRejected(f"{name}: the workbook is macro-enabled. Save a copy as a plain .xlsx.")
        if sum(i.file_size for i in z.infolist()) > MAX_UNCOMPRESSED_BYTES:
            raise WorkbookRejected(f"{name}: the workbook expands to more than "
                                   f"{MAX_UNCOMPRESSED_BYTES // (1024 * 1024)} MiB and is refused")
        if any(n.startswith("xl/externalLinks/") for n in names):
            pass  # external links are never followed; cached values are read


def _load(src, max_bytes: int):
    import openpyxl

    data, name = _read_bytes(src, max_bytes)
    _check_container(data, name)
    try:
        wb_values = openpyxl.load_workbook(io.BytesIO(data), data_only=True, read_only=False)
        wb_formulas = openpyxl.load_workbook(io.BytesIO(data), data_only=False, read_only=False)
    except Exception as exc:  # corrupt or unsupported content
        raise WorkbookRejected(f"{name}: cannot be read as an .xlsx workbook ({exc.__class__.__name__}: {exc})") from exc
    return wb_values, wb_formulas, name, len(data)


def _grid(ws_values, ws_formulas, sheet_name: str, warnings: list[Issue]) -> list[list]:
    """Rows as lists of cell values. A formula cell with no cached value is reported and read as blank."""
    if ws_values.max_row and ws_values.max_row > MAX_ROWS_PER_SHEET:
        raise WorkbookRejected(f"sheet '{sheet_name}' has {ws_values.max_row} rows, over the {MAX_ROWS_PER_SHEET} row limit")
    grid: list[list] = []
    uncached = 0
    for vrow, frow in zip(ws_values.iter_rows(), ws_formulas.iter_rows()):
        out = []
        for v, f in zip(vrow, frow):
            val = v.value
            if val is None and isinstance(f.value, str) and f.value.startswith("="):
                uncached += 1
                warnings.append(Issue("warning", "formula has no cached value (open and save the workbook in Excel "
                                                 "to store results); the cell is read as blank",
                                      sheet_name, v.row, v.column_letter))
            out.append(val)
        grid.append(out)
    return grid


# --- Detection -----------------------------------------------------------------------------------

def _is_blank(v) -> bool:
    return v is None or (isinstance(v, str) and not v.strip())


def _header_candidates(grid: list[list]):
    for i, row in enumerate(grid[:HEADER_SCAN_ROWS]):
        texts = [c for c in row if isinstance(c, str) and c.strip()]
        if len(texts) >= 2:
            yield i, row


def _map_headers(t: SheetType, row: list) -> dict[str, int]:
    """canonical column -> 0-based column index; the first matching header wins."""
    found: dict[str, int] = {}
    idx = _SYN[t.key]
    for j, cell in enumerate(row):
        if isinstance(cell, str) and cell.strip():
            canon = idx.get(_norm(cell))
            if canon and canon not in found:
                found[canon] = j
    return found


def _detect(sheet_name: str, grid: list[list], forced_type: str | None = None, forced_header: int | None = None,
            overrides: dict | None = None):
    """Return (type, header_index, col_map, score) for the best match, or None."""
    best = None
    types = [SHEET_TYPES[forced_type]] if forced_type else list(SHEET_TYPES.values())
    cands = ([(forced_header - 1, grid[forced_header - 1])] if forced_header and 0 < forced_header <= len(grid)
             else list(_header_candidates(grid)))
    name_key = _norm(sheet_name)
    for t in types:
        req = t.required
        for i, row in cands:
            cmap = _map_headers(t, row)
            for canon, ref in (overrides or {}).items():
                j = _find_column(row, ref)
                if j is not None and canon in {c.name for c in t.columns}:
                    cmap[canon] = j
            got = sum(1 for c in req if c.name in cmap)
            score = got / len(req)
            hint = any(_norm(h) in name_key for h in t.hints)
            rank = (len(cmap), score, hint, -i)
            if best is None or rank > best[0]:
                best = (rank, t, i, cmap, score)
    if best is None or (best[4] < 0.5 and not forced_type):
        return None
    return best[1], best[2], best[3], best[4]


def _sheet_reports(wb_values, wb_formulas, mapping: dict, warnings: list[Issue]):
    reports, grids = [], {}
    for ws in wb_values.worksheets:
        visible = ws.sheet_state == "visible"
        m = (mapping or {}).get(ws.title) or {}
        grid = _grid(ws, wb_formulas[ws.title], ws.title, warnings)
        grids[ws.title] = grid
        if m.get("skip") or (not visible and not m):
            reports.append(SheetReport(ws.title, visible, None, None, "none", {}, [], [], 0))
            continue
        forced_type = m.get("type")
        if forced_type and forced_type not in SHEET_TYPES:
            raise ValueError(f"mapping for sheet '{ws.title}': unknown type '{forced_type}' "
                             f"(use one of {', '.join(SHEET_TYPES)})")
        det = _detect(ws.title, grid, forced_type, m.get("header_row"), m.get("columns"))
        if det is None:
            reports.append(SheetReport(ws.title, visible, None, None, "none", {}, [], [], 0))
            continue
        t, hi, cmap, score = det
        header = grid[hi]
        # explicit column overrides: canonical -> header text or column letter
        for canon, ref in (m.get("columns") or {}).items():
            if canon not in {c.name for c in t.columns}:
                raise ValueError(f"mapping for sheet '{ws.title}': '{canon}' is not a column of type '{t.key}'")
            j = _find_column(header, ref)
            if j is None:
                warnings.append(Issue("warning", f"mapped header '{ref}' not found for '{canon}'", ws.title, hi + 1))
                cmap.pop(canon, None)
            else:
                cmap[canon] = j
        missing = [c.name for c in t.required if c.name not in cmap]
        used = set(cmap.values())
        unmapped = [str(h).strip() for j, h in enumerate(header) if j not in used and isinstance(h, str) and h.strip()]
        n = sum(1 for r in grid[hi + 1:] if any(not _is_blank(v) for v in r))
        reports.append(SheetReport(
            ws.title, visible, hi + 1, t.key, "full" if not missing else "partial",
            {c: str(header[j]).strip() for c, j in cmap.items()}, missing, unmapped, n, dict(cmap)))
    return reports, grids


def _find_column(header: list, ref) -> int | None:
    if isinstance(ref, int):
        return ref - 1 if 0 < ref <= len(header) else None
    text = str(ref).strip()
    if re.fullmatch(r"[A-Za-z]{1,2}", text):
        n = 0
        for ch in text.upper():
            n = n * 26 + ord(ch) - 64
        if n - 1 < len(header) and not any(isinstance(h, str) and _norm(h) == _norm(text) for h in header):
            return n - 1
    for j, h in enumerate(header):
        if isinstance(h, str) and _norm(h) == _norm(text):
            return j
    return None


def inspect_workbook(path_or_bytes, *, mapping: dict | None = None, max_bytes: int = DEFAULT_MAX_BYTES) -> WorkbookReport:
    """List the sheets, their detected header rows and which target sheet type each one matches."""
    wb_values, wb_formulas, name, size = _load(path_or_bytes, max_bytes)
    warnings: list[Issue] = []
    reports, _ = _sheet_reports(wb_values, wb_formulas, mapping or {}, warnings)
    for r in reports:
        if r.sheet_type is None and r.visible:
            warnings.append(Issue("warning", "no rate sheet type recognised; the sheet is ignored", r.name))
        elif r.sheet_type and not r.visible:
            warnings.append(Issue("warning", "hidden sheet", r.name))
    return WorkbookReport(name, size, reports, warnings)


# --- Cell conversion ------------------------------------------------------------------------------

class CellError(Exception):
    pass


def _text(v) -> str:
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    if isinstance(v, (datetime, date)):
        raise CellError("a date was found where text is expected")
    return str(v).strip()


def _decimal(v) -> Decimal:
    if isinstance(v, bool):
        raise CellError("not a number")
    if isinstance(v, (int, float)):
        d = Decimal(repr(v))
    elif isinstance(v, str):
        s = v.strip().replace(" ", "").replace(" ", "")
        if not re.fullmatch(r"[+-]?\d+(\.\d+)?", s):
            raise CellError(f"'{v.strip()}' is not a number (use digits and a decimal point, no currency symbols)")
        d = Decimal(s)
    else:
        raise CellError("not a number")
    if not d.is_finite():
        raise CellError("not a number")
    return d


def _num(v) -> str:
    d = _decimal(v)
    if d < 0:
        raise CellError(f"{format(d, 'f')} is negative; rates must be zero or more")
    return format(d, "f")


def _int(v) -> str:
    d = _decimal(v)
    if d < 0:
        raise CellError(f"{format(d, 'f')} is negative")
    if d != d.to_integral_value():
        raise CellError(f"{format(d, 'f')} is not a whole number")
    return str(int(d))


_DATE_RES = (
    (re.compile(r"^(\d{4})-(\d{1,2})-(\d{1,2})(?:[ T].*)?$"), "ymd"),
    (re.compile(r"^(\d{1,2})[./](\d{1,2})[./](\d{4})$"), "dmy"),
)


def _date(v) -> date:
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    if isinstance(v, str):
        s = v.strip()
        for rx, order in _DATE_RES:
            m = rx.match(s)
            if m:
                a, b, c = (int(x) for x in m.groups())
                y, mo, d = (a, b, c) if order == "ymd" else (c, b, a)
                try:
                    return date(y, mo, d)
                except ValueError:
                    break
        raise CellError(f"'{s}' is not a date (use YYYY-MM-DD, DD.MM.YYYY, DD/MM/YYYY or a real Excel date)")
    if isinstance(v, (int, float)):
        raise CellError("a number was found where a date is expected; format the cell as a date")
    raise CellError("not a date")


def _convert(col: Col, v) -> str | date:
    k = col.kind
    if k in ("date_from", "date_to"):
        return _date(v)
    if k == "num":
        return _num(v)
    if k == "int":
        return _int(v)
    s = _text(v)
    if not s:
        raise CellError("empty")
    if k == "country":
        if not re.fullmatch(r"[A-Za-z]{2}", s):
            raise CellError(f"'{s}' is not a two-letter country code")
        return s.upper()
    if k == "code":
        return s.upper() if re.fullmatch(r"[A-Za-z0-9_]+", s) else _bad(f"'{s}' is not a valid code (letters, digits, underscore)")
    if k == "band":
        s = s.replace(" ", "").replace("–", "-")
        if not re.fullmatch(r"\d+-\d+|\d+\+", s):
            raise CellError(f"'{s}' is not a distance band (use 1-300 or 1201+)")
        if "-" in s:
            lo, hi = (int(x) for x in s.split("-"))
            if lo > hi:
                raise CellError(f"band '{s}' has its low end above its high end")
        return s
    if k == "countries":
        parts = [p for p in re.split(r"[\s,;]+", s.upper()) if p]
        if not parts or not all(re.fullmatch(r"[A-Z]{2}", p) for p in parts):
            raise CellError(f"'{s}' is not a list of two-letter country codes")
        return " ".join(parts)
    if k == "currency":
        s = s.upper()
        if s not in KNOWN_CURRENCIES:
            raise CellError(f"'{s}' is not a known currency code")
        return s
    if k == "unit":
        low = s.casefold()
        for prefix, canon in (("percent", "percent"), ("%", "percent"), ("eur", "EUR"), ("usd", "USD")):
            if low.startswith(prefix):
                return canon + s[len(prefix):]
        raise CellError(f"unit '{s}' must start with 'percent', 'EUR' or 'USD' (for example 'EUR per container')")
    return s


def _bad(msg):
    raise CellError(msg)


# --- Row processing ---------------------------------------------------------------------------------

def _process_with_map(t: SheetType, rep: SheetReport, grid: list[list], cmap: dict[str, int], workbook: str,
                      today: date, errors: list[Issue], warnings: list[Issue]) -> list[dict]:
    rows: list[dict] = []
    expired = 0
    for i in range(rep.header_row, len(grid)):
        raw = grid[i]
        xl_row = i + 1
        if all(_is_blank(raw[j] if j < len(raw) else None) for j in cmap.values()):
            continue
        out: dict = {}
        bad = False
        for col in t.columns:
            j = cmap.get(col.name)
            v = raw[j] if j is not None and j < len(raw) else None
            if _is_blank(v):
                if col.required:
                    if col.kind == "countries" and rows:
                        out[col.name] = rows[0][col.name]  # blank after the first row: same as the first row
                        continue
                    errors.append(Issue("error", "required value is empty", rep.name, xl_row, col.name))
                    bad = True
                out[col.name] = ""
                continue
            try:
                out[col.name] = _convert(col, v)
            except CellError as exc:
                errors.append(Issue("error", str(exc), rep.name, xl_row, col.name))
                bad = True
        if t.dated and not bad:
            if out["valid_from"] > out["valid_to"]:
                errors.append(Issue("error", f"valid_from {out['valid_from']} is after valid_to {out['valid_to']}",
                                    rep.name, xl_row, "valid_from"))
                bad = True
            elif out["valid_to"] < today:
                expired += 1
        if "currency" in out and out.get("currency") and not bad:
            _check_currency(t, out, rep.name, xl_row, errors)
        if not bad:
            out["_xl_row"] = xl_row
            rows.append(out)
    if expired:
        warnings.append(Issue("warning", f"{expired} row(s) expired before {today.isoformat()}; they are imported but "
                                         "the engine never prices from dates outside a row's validity", rep.name))
    return rows


def _check_currency(t, out, sheet, xl_row, errors) -> None:
    cur = out["currency"]
    if t.key == "surcharges":
        unit = out["unit"]
        if unit.startswith("percent"):
            return
        if unit[:3] != cur:
            errors.append(Issue("error", f"currency {cur} does not match the unit '{unit}'", sheet, xl_row, "currency"))
        return
    expected = "USD" if t.key in ("fcl", "lcl") else "EUR"
    if cur not in ENGINE_CURRENCIES:
        errors.append(Issue("error", f"currency {cur} is known but the engine prices only in EUR and USD", sheet, xl_row, "currency"))
    elif cur != expected:
        errors.append(Issue("error", f"{t.key} rates are read as {expected}; the row says {cur}", sheet, xl_row, "currency"))


def _check_duplicates(t: SheetType, rows: list[dict], sheet_of: dict[int, str], errors: list[Issue],
                      warnings: list[Issue]) -> None:
    groups: dict[tuple, list[dict]] = {}
    for r in rows:
        key = tuple(str(r[c]).casefold() for c in t.dup_key)
        if t.key == "distances":
            key = tuple(sorted(key))
        groups.setdefault(key, []).append(r)
    for key, grp in groups.items():
        if len(grp) < 2:
            continue
        if not t.dated:
            first = grp[0]
            for r in grp[1:]:
                same = r["road_km"] == first["road_km"]
                if same and (r["from_city"].casefold(), r["to_city"].casefold()) != (
                        first["from_city"].casefold(), first["to_city"].casefold()):
                    continue  # the same pair listed in both directions is normal
                issue = Issue("warning" if same else "error",
                              f"duplicate pair {first['from_city']} / {first['to_city']}"
                              + ("" if same else f" with a different distance ({first['road_km']} vs {r['road_km']} km)")
                              + f"; first at row {first['_xl_row']}", r["_sheet"], r["_xl_row"])
                (warnings if same else errors).append(issue)
            continue
        ordered = sorted(grp, key=lambda r: (r["valid_from"], r["_xl_row"]))
        latest = ordered[0]
        for r in ordered[1:]:
            if r["valid_from"] <= latest["valid_to"]:
                errors.append(Issue(
                    "error", f"overlapping validity for the same {'/'.join(t.dup_key)} "
                             f"({', '.join(str(r[c]) for c in t.dup_key)}): {r['valid_from']} to {r['valid_to']} "
                             f"overlaps row {latest['_xl_row']} ({latest['valid_from']} to {latest['valid_to']}) "
                             f"on sheet '{latest['_sheet']}'", r["_sheet"], r["_xl_row"], "valid_from"))
            if r["valid_to"] > latest["valid_to"]:
                latest = r


def _check_surcharges(rows: list[dict], errors: list[Issue], warnings: list[Issue]) -> None:
    codes = {r["code"] for r in rows}
    if "EURUSD" not in codes:
        errors.append(Issue("error", "the surcharge sheet needs a row with code EURUSD (USD per EUR); "
                                     "the engine cannot price sea freight without it", "surcharges"))
    if not any(r["applies_to"].strip().casefold() == "road" and r["unit"].startswith("percent") for r in rows):
        warnings.append(Issue("warning", "no road fuel row (applies_to 'road', unit starting 'percent'); road quotes "
                                         "will be refused as expired_rate", "surcharges"))
    missing = [c for c in ENGINE_FEE_CODES if c not in codes]
    if missing:
        warnings.append(Issue("warning", "codes the engine looks up are not in the workbook: " + ", ".join(missing),
                              "surcharges"))
    for r in rows:
        if r["code"] == "EURUSD" and Decimal(r["amount"]) == 0:
            errors.append(Issue("error", "EURUSD must be greater than zero", r["_sheet"], r["_xl_row"], "amount"))


# --- Import ------------------------------------------------------------------------------------------

def _csv_text(t: SheetType, rows: list[dict], workbook: str) -> str:
    cols = [c.name for c in t.columns]
    if t.key == "surcharges":
        cols = [c for c in cols if c != "currency"]
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(cols + list(PROVENANCE_COLUMNS))
    for r in rows:
        vals = []
        for c in cols:
            v = r[c]
            vals.append(v.isoformat() if isinstance(v, date) else v)
        w.writerow(vals + [workbook, r["_sheet"], r["_xl_row"]])
    return buf.getvalue()


def import_workbook(path_or_bytes, target_dir, *, mapping: dict | None = None, replace: bool = False,
                    dry_run: bool = False, today: date | None = None, max_bytes: int = DEFAULT_MAX_BYTES,
                    source_name: str | None = None) -> ImportReport:
    """Validate a workbook and write the rate sheet CSVs the pricing engine reads into `target_dir`.

    Errors (with sheet and row) are collected, not raised; nothing is written unless there are none.
    `replace=False` refuses to overwrite a rate sheet file already in `target_dir`. Raises
    `WorkbookRejected` for files that are unsafe or unreadable (macros, encryption, size, not xlsx).
    `mapping` maps sheet name -> {"type": ..., "header_row": n, "columns": {canonical: header or letter},
    "skip": bool}. Files are written to a temp directory beside the target and moved into place.
    """
    today = today or date.today()
    target = Path(target_dir)
    wb_values, wb_formulas, name, _size = _load(path_or_bytes, max_bytes)
    name = source_name or name
    errors: list[Issue] = []
    warnings: list[Issue] = []
    reports, grids = _sheet_reports(wb_values, wb_formulas, mapping or {}, warnings)

    by_type: dict[str, list[dict]] = {}
    for rep in reports:
        if rep.sheet_type is None:
            if rep.visible:
                warnings.append(Issue("warning", "no rate sheet type recognised; the sheet is ignored", rep.name))
            continue
        if not rep.visible and not (mapping or {}).get(rep.name):
            continue
        t = SHEET_TYPES[rep.sheet_type]
        if rep.missing_required:
            errors.append(Issue("error", f"missing required column(s) for a {t.key} sheet: "
                                         + ", ".join(rep.missing_required), rep.name, rep.header_row))
            continue
        cmap = rep.column_index
        rows = _process_with_map(t, rep, grids[rep.name], cmap, name, today, errors, warnings)
        for r in rows:
            r["_sheet"] = rep.name
        by_type.setdefault(t.key, []).extend(rows)

    if not any(r.sheet_type for r in reports if r.match != "none"):
        errors.append(Issue("error", "no sheet in the workbook matches a rate sheet type"))
    for key, rows in by_type.items():
        t = SHEET_TYPES[key]
        _check_duplicates(t, rows, {}, errors, warnings)
        if key == "surcharges":
            _check_surcharges(rows, errors, warnings)
        if not rows:
            warnings.append(Issue("warning", f"no data rows found for {key}", None))

    files = {SHEET_TYPES[k].file_name: _csv_text(SHEET_TYPES[k], rows, name) for k, rows in by_type.items() if rows}
    superseded = [p for fn in files for p in _same_type_files(target, fn)]
    if not replace:
        for p in superseded:
            errors.append(Issue("error", f"{p.name} already exists in {target}; pass replace=True (--replace) "
                                         "to overwrite it"))
    report = ImportReport(name, not errors, dry_run, str(target), {fn: by_type_len(by_type, fn) for fn in files},
                          errors, warnings, reports)
    if errors or dry_run or not files:
        return report
    _write_atomic(target, files, report, name, superseded)
    report.written = True
    return report


def _engine_pattern(file_name: str) -> str | None:
    from quote_desk import pricing  # the engine's file patterns are the single source
    patterns = [*pricing.REQUIRED_SHEETS.values(), *pricing.OPTIONAL_SHEETS.values(), pricing.FCL_PATTERN]
    return next((p for p in patterns if Path(file_name).match(p)), None)


def _same_type_files(target: Path, file_name: str) -> list[Path]:
    """Files in `target` the engine would read for the same sheet type as `file_name` (including that
    name itself). FCL files whose name contains EXPIRED are kept: they only mark lanes that exist."""
    pattern = _engine_pattern(file_name)
    if not target.is_dir() or pattern is None:
        return [target / file_name] if (target / file_name).exists() else []
    return sorted(p for p in target.glob(pattern) if p.is_file() and "EXPIRED" not in p.name.upper())


def by_type_len(by_type: dict, file_name: str) -> int:
    for k, rows in by_type.items():
        if SHEET_TYPES[k].file_name == file_name:
            return len(rows)
    return 0


def _write_atomic(target: Path, files: dict[str, str], report: ImportReport, workbook: str,
                  superseded: list[Path] = ()) -> None:
    """Write into a temp folder beside the target, then move the files in. Files of the same type with
    another name (for example an older `road_groupage_tariff_2026Q3.csv`) are moved to
    `<target>/superseded/<time>/`, so the engine finds exactly one file per sheet type."""
    target.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix=".rate_import_", dir=target.parent))
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    try:
        manifest = {"source_workbook": workbook, "imported_at": datetime.now().isoformat(timespec="seconds"),
                    "files": report.files, "provenance_columns": list(PROVENANCE_COLUMNS)}
        for fn, text in files.items():
            (tmp / fn).write_text(text, encoding="utf-8", newline="")
        (tmp / MANIFEST_NAME).write_text(json.dumps(manifest, indent=2), encoding="utf-8")
        moved_aside = [p for p in superseded if p.name not in files and p.exists()]
        if moved_aside:
            aside = target / "superseded" / stamp
            aside.mkdir(parents=True, exist_ok=True)
            for p in moved_aside:
                os.replace(p, aside / p.name)
            manifest["superseded"] = [p.name for p in moved_aside]
            (tmp / MANIFEST_NAME).write_text(json.dumps(manifest, indent=2), encoding="utf-8")
        for fn in [*files, MANIFEST_NAME]:
            os.replace(tmp / fn, target / fn)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# --- CLI ----------------------------------------------------------------------------------------------

def _print_issues(issues: list[Issue], limit: int = 50) -> None:
    for i in issues[:limit]:
        print("  " + str(i))
    if len(issues) > limit:
        print(f"  ... and {len(issues) - limit} more")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m quote_desk.rate_sheet_import",
                                 description="Import an Excel workbook into the rate sheet files the pricing engine reads.")
    ap.add_argument("workbook")
    ap.add_argument("--out", help="directory to write the rate sheet CSV files to")
    ap.add_argument("--dry-run", action="store_true", help="validate and report; write nothing")
    ap.add_argument("--inspect", action="store_true", help="only list the sheets and what they match")
    ap.add_argument("--replace", action="store_true", help="overwrite rate sheet files already in --out")
    ap.add_argument("--mapping", help="JSON file: sheet name -> {type, header_row, columns, skip}")
    ap.add_argument("--max-mb", type=float, default=DEFAULT_MAX_BYTES / (1024 * 1024), help="size limit in MiB")
    ap.add_argument("--json", action="store_true", help="print the report as JSON")
    a = ap.parse_args(argv)
    mapping = None
    try:
        if a.mapping:
            mapping = json.loads(Path(a.mapping).read_text(encoding="utf-8"))
        limit = int(a.max_mb * 1024 * 1024)
        if a.inspect:
            rep = inspect_workbook(a.workbook, mapping=mapping, max_bytes=limit)
            if a.json:
                print(json.dumps(rep.to_dict(), indent=2, default=str))
            else:
                print(f"{rep.source_name}: {len(rep.sheets)} sheet(s)")
                for s in rep.sheets:
                    print(f"  {s.name}: {s.sheet_type or 'not recognised'} ({s.match}), header row {s.header_row}, "
                          f"{s.data_rows} data rows" + (f", missing: {', '.join(s.missing_required)}" if s.missing_required else ""))
                _print_issues(rep.warnings)
            return 0
        if not a.out:
            ap.error("--out is required unless --inspect is given")
        rep = import_workbook(a.workbook, a.out, mapping=mapping, replace=a.replace, dry_run=a.dry_run, max_bytes=limit)
    except WorkbookRejected as exc:
        print(f"rejected: {exc}", file=sys.stderr)
        return 2
    except (ValueError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if a.json:
        print(json.dumps(rep.to_dict(), indent=2, default=str))
    else:
        for fn, n in rep.files.items():
            print(f"{fn}: {n} rows")
        if rep.errors:
            print(f"{len(rep.errors)} error(s), nothing written:")
            _print_issues(rep.errors)
        if rep.warnings:
            print(f"{len(rep.warnings)} warning(s):")
            _print_issues(rep.warnings)
        print("dry run, nothing written" if rep.dry_run and not rep.errors
              else f"written to {rep.target_dir}" if rep.written else "")
    return 0 if rep.ok else 1


if __name__ == "__main__":
    sys.exit(main())
