"""Rate sheet import: a forwarder's Excel workbook becomes the CSV rate sheets the pricing engine reads.

The target format is derived from `quote_desk/pricing.py` (`RateBook`) and documented in
`docs/rate-sheets.md`. Public entry points:

    inspect_workbook(path_or_bytes)                    -> WorkbookReport
    import_workbook(path_or_bytes, target_dir, ...)    -> ImportReport

CLI: `python -m quote_desk.rate_sheet_import <workbook> --out <dir> [--dry-run]`.

Every output row keeps `source_workbook`, `source_sheet` and `source_row` (the Excel row number) as
extra columns after the engine's own columns, so a cost line can be traced back to the workbook.
Nothing is written when any row has an error. The new files are staged in a folder inside the target,
every file they replace is copied to `superseded/<time>/` first, and the swap is rolled back if it fails.
"""
from __future__ import annotations

import argparse
import csv
import io
import json
import math
import os
import re
import shutil
import sys
import tempfile
import time
import zipfile
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import defusedxml.ElementTree as DET

try:  # advisory lock between concurrent imports (POSIX); without it imports are not serialised
    import fcntl
except ImportError:  # pragma: no cover
    fcntl = None

DEFAULT_MAX_BYTES = 10 * 1024 * 1024  # workbook file size limit
MAX_UNCOMPRESSED_BYTES = 100 * 1024 * 1024  # zip bomb guard, whole workbook
MAX_SHEET_XML_BYTES = 40 * 1024 * 1024  # one sheet's XML, uncompressed (checked before anything is parsed)
MAX_SHARED_STRINGS_BYTES = 20 * 1024 * 1024
MAX_ZIP_ENTRIES = 2000
MAX_SHEETS = 100
MAX_ROWS_PER_SHEET = 50_000
MAX_COLUMNS_PER_SHEET = 100
MAX_CELLS_PER_SHEET = 500_000
HEADER_SCAN_ROWS = 30
PROVENANCE_COLUMNS = ("source_workbook", "source_sheet", "source_row")
MANIFEST_NAME = "import_manifest.json"
ENGINE_CURRENCIES = {"EUR", "USD"}
KNOWN_CURRENCIES = {
    "EUR", "USD", "GBP", "CHF", "SEK", "NOK", "DKK", "PLN", "CZK", "HUF", "RON", "BGN", "TRY", "CNY",
    "JPY", "HKD", "SGD", "INR", "AED", "CAD", "AUD", "NZD", "ZAR", "BRL", "MXN", "KRW", "THB", "VND",
    "ILS", "RUB", "UAH", "MYR", "IDR", "PHP",
}
MAX_RATE = Decimal("1000000")  # anything above is a data error (a stray digit string, 1e300, ...)
MIN_POSITIVE = Decimal("0.001")
EURUSD_RANGE = (Decimal("0.5"), Decimal("2.0"))  # USD per EUR; outside this the row is a typo
INT_BOUNDS = {"transit_days": (0, 365), "distance_km": (0, 50_000), "road_km": (1, 50_000)}
MAX_BAND_KM = 100_000
MEDIAN_FACTOR = 10  # a rate this many times above or below the sheet's median is flagged
MEDIAN_MIN_ROWS = 5
EXCEL_ERRORS = {"#REF!", "#N/A", "#VALUE!", "#DIV/0!", "#NAME?", "#NUM!", "#NULL!", "#SPILL!", "#CALC!",
                "#GETTING_DATA", "#UNKNOWN!"}
FORMULA_LEADS = "=+-@\t\r"  # a text cell starting like this is a spreadsheet formula when the CSV is reopened


class WorkbookRejected(ValueError):
    """The file cannot be read safely or is not a supported workbook; the message says why."""


class ImportBusy(RuntimeError):
    """Another import into the same folder is running."""


# --- Target format ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Col:
    name: str
    kind: str  # text, enum, code, country, int, num, date_from, date_to, band, unit, countries, currency
    required: bool = True
    synonyms: tuple[str, ...] = ()
    zero_ok: bool = False  # a number column where 0 is plausible (warning); elsewhere 0 is an error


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
_CUR = Col("currency", "currency", False, ("ccy", "curr", "cur", "currency code", "rate currency", "iso currency"))

SHEET_TYPES: dict[str, SheetType] = {t.key: t for t in (
    SheetType("groupage", "road_groupage_tariff.csv",
              "Road groupage tariff: one row per distance band.",
              (Col("distance_band_km", "band", synonyms=("distance band", "band", "km band", "distance km", "distance")),
               Col("minimum_charge_eur", "num", synonyms=("minimum charge", "min charge", "minimum", "min eur", "minimum eur"), zero_ok=True),
               Col("eur_per_100kg_0_300", "num", synonyms=("0-300 kg", "0 300", "up to 300 kg", "eur per 100kg 0 300")),
               Col("eur_per_100kg_301_500", "num", synonyms=("301-500 kg", "301 500", "eur per 100kg 301 500")),
               Col("eur_per_100kg_501_1000", "num", synonyms=("501-1000 kg", "501 1000", "eur per 100kg 501 1000")),
               Col("eur_per_100kg_1001_2500", "num", synonyms=("1001-2500 kg", "1001 2500", "eur per 100kg 1001 2500")),
               Col("eur_per_100kg_2501_5000", "num", synonyms=("2501-5000 kg", "2501 5000", "eur per 100kg 2501 5000")),
               Col("eur_per_100kg_5001_10000", "num", synonyms=("5001-10000 kg", "5001 10000", "eur per 100kg 5001 10000")),
               _VF, _VT, _CUR,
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
               _VF, _VT, _CUR),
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
               _VF, _VT, _CUR),
              ("port_of_loading", "port_of_discharge", "carrier"), ("fcl", "container", "sea fcl")),
    SheetType("lcl", "sea_lcl_rates.csv",
              "Sea LCL rates: one row per port pair and consolidator, USD per weight/measurement unit.",
              (Col("port_of_loading", "code", synonyms=("pol", "pol code", "loading port code", "origin port code")),
               Col("port_of_discharge", "code", synonyms=("pod", "pod code", "discharge port code", "destination port code")),
               Col("consolidator", "text", synonyms=("carrier", "consol", "agent", "nvocc")),
               Col("usd_per_wm", "num", synonyms=("usd per w/m", "usd/wm", "usd per wm", "rate per wm", "rate usd wm", "per wm", "usd w/m", "rate")),
               Col("minimum_wm", "num", synonyms=("minimum w/m", "min wm", "min w/m", "minimum wm", "min chargeable"), zero_ok=True),
               Col("transit_days", "int", False, ("transit", "transit time", "days", "tt")),
               _VF, _VT, _CUR),
              ("port_of_loading", "port_of_discharge", "consolidator"), ("lcl", "consol", "groupage sea")),
    SheetType("surcharges", "surcharges_and_fees.csv",
              "Surcharges and fees, identified by code, including the EURUSD conversion row.",
              (Col("code", "code", synonyms=("surcharge code", "fee code", "charge code", "surcharge")),
               Col("description", "text", False, ("name", "charge", "charge name", "fee", "text")),
               Col("applies_to", "enum", synonyms=("applies", "scope", "mode", "service", "applicable to")),
               Col("amount", "num", synonyms=("value", "rate", "price", "charge amount", "fee amount"), zero_ok=True),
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
    """Refuse unsafe files before anything is parsed: encrypted, macros, zip bombs, oversized sheet XML."""
    if data[:8] == b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1":
        raise WorkbookRejected(f"{name}: the file is encrypted (password protected) or in the old .xls format. "
                               "Remove the password and save it as .xlsx.")
    try:
        is_zip = zipfile.is_zipfile(io.BytesIO(data))
    except Exception:  # noqa: BLE001
        is_zip = False
    if not is_zip:
        raise WorkbookRejected(f"{name}: not an .xlsx workbook")
    try:
        z = zipfile.ZipFile(io.BytesIO(data))
        infos = z.infolist()
    except (zipfile.BadZipFile, OSError, ValueError, NotImplementedError) as exc:
        raise WorkbookRejected(f"{name}: not an .xlsx workbook ({exc.__class__.__name__})") from exc
    with z:
        names = z.namelist()
        if len(infos) > MAX_ZIP_ENTRIES:
            raise WorkbookRejected(f"{name}: the workbook holds {len(infos)} parts, over the {MAX_ZIP_ENTRIES} limit")
        if "xl/workbook.xml" not in names:
            raise WorkbookRejected(f"{name}: not an .xlsx workbook (no xl/workbook.xml)")
        if any(n.lower().endswith("vbaproject.bin") for n in names):
            raise WorkbookRejected(f"{name}: the workbook contains macros. Save a copy as a plain .xlsx without macros.")
        try:
            ctypes = z.read("[Content_Types].xml").decode("utf-8", "replace")
        except KeyError:
            raise WorkbookRejected(f"{name}: not an .xlsx workbook (no content types)") from None
        if "macroEnabled" in ctypes:
            raise WorkbookRejected(f"{name}: the workbook is macro-enabled. Save a copy as a plain .xlsx.")
        if sum(i.file_size for i in infos) > MAX_UNCOMPRESSED_BYTES:
            raise WorkbookRejected(f"{name}: the workbook expands to more than "
                                   f"{MAX_UNCOMPRESSED_BYTES // (1024 * 1024)} MiB and is refused")
        for i in infos:
            low = i.filename.lower()
            if low.startswith("xl/worksheets/") and low.endswith(".xml") and i.file_size > MAX_SHEET_XML_BYTES:
                raise WorkbookRejected(f"{name}: a sheet holds {i.file_size // (1024 * 1024)} MiB of data, over the "
                                       f"{MAX_SHEET_XML_BYTES // (1024 * 1024)} MiB limit")
            if low == "xl/sharedstrings.xml" and i.file_size > MAX_SHARED_STRINGS_BYTES:
                raise WorkbookRejected(f"{name}: the workbook's text table is over the "
                                       f"{MAX_SHARED_STRINGS_BYTES // (1024 * 1024)} MiB limit")
        # external links are never followed (their cached values are what Excel last saved)


@dataclass
class _Sheet:
    """One worksheet as read: the cached values, which cells are formulas, hidden rows and columns."""
    title: str
    visible: bool
    grid: list[list]
    formulas: set  # (0-based row, 0-based column) of formula cells
    hidden_rows: list[int] = field(default_factory=list)  # Excel row numbers
    hidden_cols: list[int] = field(default_factory=list)  # 1-based column numbers
    uncached: list[tuple[int, int]] = field(default_factory=list)  # formula cells with no stored value


def _hidden_scan(ws) -> tuple[list[int], list[int]]:
    """Hidden rows and columns of a read-only worksheet, from a streaming pass over its XML."""
    rows: list[int] = []
    cols: list[int] = []
    source = None
    try:
        source = ws._get_source()  # openpyxl private API; any failure just means no hidden-row report
        for _event, el in DET.iterparse(source, events=("end",)):
            tag = el.tag.rsplit("}", 1)[-1]
            if tag == "row":
                if el.get("hidden") in ("1", "true") and len(rows) < 1000:
                    rows.append(int(el.get("r") or 0))
                el.clear()
            elif tag == "col" and el.get("hidden") in ("1", "true"):
                lo, hi = int(el.get("min") or 0), int(el.get("max") or 0)
                cols.extend(range(lo, min(hi, lo + MAX_COLUMNS_PER_SHEET) + 1))
    except Exception:  # noqa: BLE001
        return rows, [c for c in cols if c > 0]
    finally:
        if source is not None:
            source.close()
    return rows, [c for c in cols if c > 0]


def _last_formula(row) -> int:
    for j in range(len(row) - 1, -1, -1):
        if isinstance(row[j], str) and row[j].startswith("="):
            return j
    return -1


def _read_sheet(ws_values, ws_formulas, title: str, visible: bool) -> _Sheet:
    """Stream one sheet into a grid, enforcing the row, column and cell limits while reading."""
    ws_values.reset_dimensions()  # the declared size can lie; only the cells present count
    ws_formulas.reset_dimensions()
    grid: list[list] = []
    formulas: set = set()
    uncached: list[tuple[int, int]] = []
    cells = 0
    rows_v = ws_values.iter_rows(min_row=1, min_col=1, values_only=True)
    rows_f = ws_formulas.iter_rows(min_row=1, min_col=1, values_only=True)
    for i, (vrow, frow) in enumerate(zip(rows_v, rows_f)):
        vals = list(vrow)
        while vals and _is_blank(vals[-1]):
            vals.pop()
        fvals = list(frow)
        fvals = fvals[:_last_formula(fvals) + 1]
        if max(len(vals), len(fvals)) > MAX_COLUMNS_PER_SHEET:
            raise WorkbookRejected(f"sheet '{title}' row {i + 1} has more than {MAX_COLUMNS_PER_SHEET} columns")
        if i >= MAX_ROWS_PER_SHEET:
            if vals or fvals:
                raise WorkbookRejected(f"sheet '{title}' has more than {MAX_ROWS_PER_SHEET} rows")
            continue
        cells += len(vals)
        if cells > MAX_CELLS_PER_SHEET:
            raise WorkbookRejected(f"sheet '{title}' has more than {MAX_CELLS_PER_SHEET} cells")
        for j, f in enumerate(fvals):
            if isinstance(f, str) and f.startswith("="):
                formulas.add((i, j))
                if j >= len(vals) or vals[j] is None:
                    uncached.append((i, j))
        grid.append(vals)
    while grid and not grid[-1]:
        grid.pop()
    hidden_rows, hidden_cols = _hidden_scan(ws_values) if visible else ([], [])
    return _Sheet(title, visible, grid, formulas, hidden_rows, hidden_cols, uncached)


def _load(src, max_bytes: int, mapping: dict | None = None):
    """Read the workbook once, streaming (read-only), and return (sheets, name, size). Sheets that are
    hidden or skipped by the mapping are not read."""
    import openpyxl

    data, name = _read_bytes(src, max_bytes)
    _check_container(data, name)
    sheets: list[_Sheet] = []
    wb_v = wb_f = None
    try:
        wb_v = openpyxl.load_workbook(io.BytesIO(data), data_only=True, read_only=True)
        wb_f = openpyxl.load_workbook(io.BytesIO(data), data_only=False, read_only=True)
        if len(wb_v.worksheets) > MAX_SHEETS:
            raise WorkbookRejected(f"the workbook has {len(wb_v.worksheets)} sheets, over the {MAX_SHEETS} limit")
        for ws in wb_v.worksheets:
            visible = ws.sheet_state == "visible"
            m = (mapping or {}).get(ws.title) or {}
            if m.get("skip") or (not visible and not m):
                sheets.append(_Sheet(ws.title, visible, [], set()))
                continue
            sheets.append(_read_sheet(ws, wb_f[ws.title], ws.title, visible))
    except WorkbookRejected as exc:
        raise WorkbookRejected(f"{name}: {exc}") from None
    except Exception as exc:  # corrupt or unsupported content
        raise WorkbookRejected(f"{name}: cannot be read as an .xlsx workbook ({exc.__class__.__name__}: {exc})") from exc
    finally:
        for wb in (wb_v, wb_f):
            if wb is not None:
                wb.close()
    return sheets, name, len(data)


def _col_letter(n: int) -> str:
    out = ""
    while n > 0:
        n, r = divmod(n - 1, 26)
        out = chr(65 + r) + out
    return out


def _sheet_notes(sh: _Sheet, warnings: list[Issue]) -> None:
    """Warnings about what the importer reads from a sheet: uncached formulas, hidden rows and columns."""
    for i, j in sh.uncached[:50]:
        warnings.append(Issue("warning", "formula has no cached value (open and save the workbook in Excel "
                                         "to store results); the cell is read as blank", sh.title, i + 1,
                              _col_letter(j + 1)))
    if len(sh.uncached) > 50:
        warnings.append(Issue("warning", f"{len(sh.uncached) - 50} more formula cell(s) have no cached value", sh.title))
    if sh.hidden_rows:
        listed = ", ".join(str(r) for r in sh.hidden_rows[:20]) + (" ..." if len(sh.hidden_rows) > 20 else "")
        warnings.append(Issue("warning", f"{len(sh.hidden_rows)} hidden row(s) are imported like any other row "
                                         f"(rows {listed}); unhide and delete them if they are not meant to be priced",
                              sh.title))
    if sh.hidden_cols:
        listed = ", ".join(_col_letter(c) for c in sh.hidden_cols[:20])
        warnings.append(Issue("warning", f"hidden column(s) {listed} are read like any other column", sh.title))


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


def _validate_mapping(mapping) -> dict:
    """Check a mapping up front (it may come from a hand-written JSON file) and return it as a dict."""
    if mapping is None:
        return {}
    if not isinstance(mapping, dict):
        raise ValueError("the mapping must be a JSON object: sheet name -> {type, header_row, columns, skip}")
    for sheet, m in mapping.items():
        where = f"mapping for sheet '{sheet}'"
        if not isinstance(sheet, str) or not isinstance(m, dict):
            raise ValueError(f"{where}: must be an object with type, header_row, columns or skip")
        unknown = sorted(set(m) - {"type", "header_row", "columns", "skip"})
        if unknown:
            raise ValueError(f"{where}: unknown key(s) {', '.join(map(str, unknown))}")
        if "type" in m and m["type"] not in SHEET_TYPES:
            raise ValueError(f"{where}: unknown type {m['type']!r} (use one of {', '.join(SHEET_TYPES)})")
        hr = m.get("header_row")
        if hr is not None and (isinstance(hr, bool) or not isinstance(hr, int) or not 1 <= hr <= MAX_ROWS_PER_SHEET):
            raise ValueError(f"{where}: header_row must be a whole number of 1 or more, not {hr!r}")
        if "skip" in m and not isinstance(m["skip"], bool):
            raise ValueError(f"{where}: skip must be true or false")
        cols = m.get("columns")
        if cols is not None:
            if not isinstance(cols, dict):
                raise ValueError(f"{where}: columns must be an object: column -> header text or column letter")
            for canon, ref in cols.items():
                if isinstance(ref, bool) or not isinstance(ref, (str, int)) or (isinstance(ref, str) and not ref.strip()):
                    raise ValueError(f"{where}: the header for '{canon}' must be text, a column letter or a number")
    return mapping


def _sheet_reports(sheets: list[_Sheet], mapping: dict, warnings: list[Issue]):
    reports, grids = [], {}
    for sh in sheets:
        visible = sh.visible
        m = (mapping or {}).get(sh.title) or {}
        grid = sh.grid
        grids[sh.title] = grid
        if m.get("skip") or (not visible and not m):
            reports.append(SheetReport(sh.title, visible, None, None, "none", {}, [], [], 0))
            continue
        _sheet_notes(sh, warnings)
        forced_type = m.get("type")
        det = _detect(sh.title, grid, forced_type, m.get("header_row"), m.get("columns"))
        if det is None:
            reports.append(SheetReport(sh.title, visible, None, None, "none", {}, [], [], 0))
            continue
        t, hi, cmap, score = det
        header = grid[hi]
        # explicit column overrides: canonical -> header text or column letter
        for canon, ref in (m.get("columns") or {}).items():
            if canon not in {c.name for c in t.columns}:
                raise ValueError(f"mapping for sheet '{sh.title}': '{canon}' is not a column of type '{t.key}'")
            j = _find_column(header, ref)
            if j is None:
                warnings.append(Issue("warning", f"mapped header '{ref}' not found for '{canon}'", sh.title, hi + 1))
                cmap.pop(canon, None)
            else:
                cmap[canon] = j
        missing = [c.name for c in t.required if c.name not in cmap]
        used = set(cmap.values())
        unmapped = [str(h).strip() for j, h in enumerate(header) if j not in used and isinstance(h, str) and h.strip()]
        if unmapped:
            warnings.append(Issue("warning", "column header(s) not recognised, so those columns are ignored: "
                                             + ", ".join(unmapped[:15]) + (" ..." if len(unmapped) > 15 else "")
                                  + " (check the spelling, or map them with a mapping file)", sh.title, hi + 1))
        n = sum(1 for r in grid[hi + 1:] if any(not _is_blank(v) for v in r))
        reports.append(SheetReport(
            sh.title, visible, hi + 1, t.key, "full" if not missing else "partial",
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
    mapping = _validate_mapping(mapping)
    sheets, name, size = _load(path_or_bytes, max_bytes, mapping)
    warnings: list[Issue] = []
    reports, _ = _sheet_reports(sheets, mapping, warnings)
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
    if isinstance(v, str):
        if (v[:1] and v[0] in FORMULA_LEADS) or (v.lstrip()[:1] and v.lstrip()[0] in FORMULA_LEADS[:4]):
            raise CellError(f"'{v.strip()[:40]}' starts with = + - @ or a tab: spreadsheets read such text as a "
                            "formula. Remove the leading character")
    return str(v).strip()


def _decimal(v) -> Decimal:
    if isinstance(v, bool):
        raise CellError("not a number")
    if isinstance(v, (int, float)):
        if isinstance(v, float) and not math.isfinite(v):
            raise CellError("not a number")
        d = Decimal(repr(v))
    elif isinstance(v, str):
        s = v.strip().replace(" ", "").replace("\u00a0", "")
        if len(s) > 40 or not re.fullmatch(r"[+-]?\d+(\.\d+)?", s):
            raise CellError(f"'{v.strip()[:40]}' is not a number (use digits and a decimal point, no currency symbols)")
        d = Decimal(s)
    else:
        raise CellError("not a number")
    if not d.is_finite():
        raise CellError("not a number")
    return d


def _num(v, col: Col | None = None) -> str:
    d = _decimal(v)
    if d < 0:
        raise CellError(f"{_short(d)} is negative; rates must be zero or more")
    if d == 0:
        if col is not None and not col.zero_ok:
            raise CellError("0 is not a valid value here: the engine would price at zero. Leave the row out or "
                            "enter the real rate")
        return "0"
    if d > MAX_RATE:
        raise CellError(f"{_short(d)} is implausibly large (the limit is {format(MAX_RATE, 'f')})")
    if d < MIN_POSITIVE:
        raise CellError(f"{_short(d)} is implausibly small")
    return format(d, "f")


def _short(d: Decimal) -> str:
    text = format(d, "f") if abs(d.adjusted()) < 40 else str(d)
    return text if len(text) <= 24 else text[:21] + "..."


def _int(v, col: Col | None = None) -> str:
    d = _decimal(v)
    if d < 0:
        raise CellError(f"{_short(d)} is negative")
    if d != d.to_integral_value():
        raise CellError(f"{_short(d)} is not a whole number")
    lo, hi = INT_BOUNDS.get(col.name, (0, 10 ** 9)) if col else (0, 10 ** 9)
    if not lo <= d <= hi:
        raise CellError(f"{_short(d)} is outside the plausible range {lo} to {hi}")
    return str(int(d))


_TIME = r"(?:[ T]\d{1,2}:\d{2}(?::\d{2}(?:\.\d+)?)?)?"
_DATE_RES = (
    (re.compile(rf"^(\d{{4}})-(\d{{1,2}})-(\d{{1,2}}){_TIME}$"), "ymd"),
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
        raise CellError(f"'{s[:40]}' is not a date (use YYYY-MM-DD, DD.MM.YYYY, DD/MM/YYYY or a real Excel date)")
    if isinstance(v, (int, float)):
        raise CellError("a number was found where a date is expected; format the cell as a date")
    raise CellError("not a date")


def _convert(col: Col, v) -> str | date:
    k = col.kind
    if isinstance(v, str) and v.strip().upper() in EXCEL_ERRORS:
        raise CellError(f"the cell holds the Excel error {v.strip()}; fix the formula in the workbook")
    if k in ("date_from", "date_to"):
        return _date(v)
    if k == "num":
        return _num(v, col)
    if k == "int":
        return _int(v, col)
    s = _text(v)
    if not s:
        raise CellError("empty")
    if k == "enum":
        return " ".join(s.casefold().split())
    if k == "country":
        if not re.fullmatch(r"[A-Za-z]{2}", s):
            raise CellError(f"'{s}' is not a two-letter country code")
        return s.upper()
    if k == "code":
        return s.upper() if re.fullmatch(r"[A-Za-z0-9_]+", s) else _bad(f"'{s[:40]}' is not a valid code (letters, digits, underscore)")
    if k == "band":
        s = s.replace(" ", "").replace("\u2013", "-")
        if not re.fullmatch(r"\d{1,6}-\d{1,6}|\d{1,6}\+", s):
            raise CellError(f"'{s[:40]}' is not a distance band (use 1-300 or 1201+)")
        nums = [int(x) for x in re.findall(r"\d+", s)]
        if max(nums) > MAX_BAND_KM:
            raise CellError(f"band '{s}' is above {MAX_BAND_KM} km")
        if "-" in s and nums[0] > nums[1]:
            raise CellError(f"band '{s}' has its low end above its high end")
        return s
    if k == "countries":
        parts = [p for p in re.split(r"[\s,;]+", s.upper()) if p]
        if not parts or not all(re.fullmatch(r"[A-Z]{2}", p) for p in parts):
            raise CellError(f"'{s[:60]}' is not a list of two-letter country codes")
        return " ".join(parts)
    if k == "currency":
        s = s.upper()
        if s not in KNOWN_CURRENCIES:
            raise CellError(f"'{s[:20]}' is not a known currency code")
        return s
    if k == "unit":
        low = s.casefold()
        for prefix, canon in (("percent", "percent"), ("%", "percent"), ("eur", "EUR"), ("usd", "USD")):
            if low.startswith(prefix):
                return canon + s[len(prefix):]
        raise CellError(f"unit '{s[:40]}' must start with 'percent', 'EUR' or 'USD' (for example 'EUR per container')")
    return s


def _bad(msg):
    raise CellError(msg)


# --- Row processing ---------------------------------------------------------------------------------

def _process_with_map(t: SheetType, rep: SheetReport, grid: list[list], cmap: dict[str, int], workbook: str,
                      today: date, errors: list[Issue], warnings: list[Issue], formulas=frozenset()) -> list[dict]:
    rows: list[dict] = []
    expired = 0
    zero_rows: dict[str, list[int]] = {}
    formula_rows: list[int] = []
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
                continue
            if col.kind == "num":
                if col.zero_ok and out[col.name] == "0":
                    zero_rows.setdefault(col.name, []).append(xl_row)
                if (i, j) in formulas and xl_row not in formula_rows:
                    formula_rows.append(xl_row)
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
    for name, nums in zero_rows.items():
        warnings.append(Issue("warning", f"{len(nums)} row(s) have 0 in this column (rows {_listed(nums)}); "
                                         "check that zero is meant", rep.name, nums[0], name))
    if formula_rows:
        warnings.append(Issue("warning", f"{len(formula_rows)} rate cell(s) are formulas (rows {_listed(formula_rows)}); "
                                         "the value Excel last saved is imported, so recalculate and save the "
                                         "workbook first", rep.name))
    return rows


def _listed(nums: list[int], limit: int = 10) -> str:
    return ", ".join(str(n) for n in nums[:limit]) + (" ..." if len(nums) > limit else "")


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


def _band_range(band: str) -> tuple[int, float]:
    if band.endswith("+"):
        return int(band[:-1]), float("inf")
    lo, _, hi = band.partition("-")
    return int(lo), int(hi)


def _check_bands(rows: list[dict], errors: list[Issue], warnings: list[Issue]) -> None:
    """Groupage distance bands: at any date the valid bands must not overlap (error) and should not leave a
    gap (warning: a shipment in the gap cannot be priced). Bands are compared as numbers, not as text."""
    if len(rows) > 2000:
        warnings.append(Issue("warning", "more than 2000 groupage rows: distance bands were not checked for overlaps"))
        return
    one_day = timedelta(days=1)
    starts = sorted({r["valid_from"] for r in rows} | {r["valid_to"] + one_day for r in rows})
    flagged: set = set()
    for start in starts:
        active = [r for r in rows if r["valid_from"] <= start <= r["valid_to"]]
        if len(active) < 2:
            continue
        active.sort(key=lambda r: (_band_range(r["distance_band_km"]), r["_xl_row"]))
        latest = active[0]
        if _band_range(latest["distance_band_km"])[0] > 1:
            key = ("start", latest["_sheet"], latest["_xl_row"])
            if key not in flagged:
                flagged.add(key)
                warnings.append(Issue("warning", f"the lowest distance band starts at {_band_range(latest['distance_band_km'])[0]} km; "
                                                 "shorter distances cannot be priced", latest["_sheet"],
                                      latest["_xl_row"], "distance_band_km"))
        for r in active[1:]:
            lo = _band_range(r["distance_band_km"])[0]
            hi_latest = _band_range(latest["distance_band_km"])[1]
            ident = frozenset({(latest["_sheet"], latest["_xl_row"]), (r["_sheet"], r["_xl_row"])})
            if lo <= hi_latest:
                if r["distance_band_km"] != latest["distance_band_km"] and ident not in flagged:
                    flagged.add(ident)
                    errors.append(Issue(
                        "error", f"distance band {r['distance_band_km']} overlaps band {latest['distance_band_km']} "
                                 f"(row {latest['_xl_row']}, sheet '{latest['_sheet']}') on {start}",
                        r["_sheet"], r["_xl_row"], "distance_band_km"))
            elif lo > hi_latest + 1 and ident not in flagged:
                flagged.add(ident)
                warnings.append(Issue(
                    "warning", f"gap between distance bands {latest['distance_band_km']} (row {latest['_xl_row']}) and "
                               f"{r['distance_band_km']} on {start}: {int(hi_latest) + 1} to {lo - 1} km cannot be priced",
                    r["_sheet"], r["_xl_row"], "distance_band_km"))
            if _band_range(r["distance_band_km"])[1] > hi_latest:
                latest = r


RATE_COLUMNS = {"ftl": ("rate_eur_excl_fuel",), "fcl": ("usd_20GP", "usd_40GP", "usd_40HC"), "lcl": ("usd_per_wm",)}


def _check_plausibility(t: SheetType, rows: list[dict], warnings: list[Issue]) -> None:
    """Warn about rates far from the sheet's median (a missing or extra digit, a wrong unit)."""
    for name in RATE_COLUMNS.get(t.key, ()):
        pairs = [(r, Decimal(r[name])) for r in rows if r.get(name) not in (None, "") and Decimal(r[name]) > 0]
        if len(pairs) < MEDIAN_MIN_ROWS:
            continue
        values = sorted(v for _, v in pairs)
        mid = len(values) // 2
        median = values[mid] if len(values) % 2 else (values[mid - 1] + values[mid]) / 2
        odd = [(r, v) for r, v in pairs if v > median * MEDIAN_FACTOR or v < median / MEDIAN_FACTOR]
        for r, v in odd[:20]:
            warnings.append(Issue("warning", f"{format(v, 'f')} is more than {MEDIAN_FACTOR} times away from the median "
                                             f"{format(median.quantize(Decimal('0.01')), 'f')} of this column; check it",
                                  r["_sheet"], r["_xl_row"], name))
        if len(odd) > 20:
            warnings.append(Issue("warning", f"{len(odd) - 20} more rate(s) far from the median in column {name}"))


def _check_surcharges(rows: list[dict], errors: list[Issue], warnings: list[Issue]) -> None:
    codes = {r["code"] for r in rows}
    if "EURUSD" not in codes:
        errors.append(Issue("error", "the surcharge sheet needs a row with code EURUSD (USD per EUR); "
                                     "the engine cannot price sea freight without it", "surcharges"))
    # the engine reads applies_to exactly as "road" (the importer writes it lower-case) with a percent unit
    fuel = sorted((r for r in rows if r["applies_to"] == "road" and r["unit"].startswith("percent")),
                  key=lambda r: (r["valid_from"], r["_xl_row"]))
    if not fuel:
        warnings.append(Issue("warning", "no road fuel row (applies_to 'road', unit starting 'percent'); road quotes "
                                         "will be refused as expired_rate", "surcharges"))
    latest = fuel[0] if fuel else None
    for r in fuel[1:]:
        if r["valid_from"] <= latest["valid_to"] and r["code"] != latest["code"]:
            errors.append(Issue(
                "error", f"two road fuel rows are valid at the same time: {r['code']} ({r['valid_from']} to "
                         f"{r['valid_to']}) overlaps {latest['code']} (row {latest['_xl_row']}, {latest['valid_from']} "
                         f"to {latest['valid_to']}); the engine would take the first one",
                r["_sheet"], r["_xl_row"], "valid_from"))
        if r["valid_to"] > latest["valid_to"]:
            latest = r
    missing = [c for c in ENGINE_FEE_CODES if c not in codes]
    if missing:
        warnings.append(Issue("warning", "codes the engine looks up are not in the workbook: " + ", ".join(missing),
                              "surcharges"))
    fx = [r for r in rows if r["code"] == "EURUSD"]
    for r in fx:
        amount = Decimal(r["amount"])
        if not EURUSD_RANGE[0] <= amount <= EURUSD_RANGE[1]:
            errors.append(Issue("error", f"EURUSD {r['amount']} is outside the plausible range "
                                         f"{EURUSD_RANGE[0]} to {EURUSD_RANGE[1]} (USD per EUR)",
                                r["_sheet"], r["_xl_row"], "amount"))
    if len(fx) > 1:
        warnings.append(Issue("warning", f"{len(fx)} EURUSD rows: the engine converts with the first one (row "
                                         f"{fx[0]['_xl_row']}) whatever the dates; keep a single row", fx[1]["_sheet"],
                              fx[1]["_xl_row"], "code"))
    for r in rows:
        if r["unit"].startswith("percent") and Decimal(r["amount"]) > 100:
            errors.append(Issue("error", f"a percent surcharge of {r['amount']} is above 100", r["_sheet"],
                                r["_xl_row"], "amount"))


# --- Import ------------------------------------------------------------------------------------------

def _csv_text(t: SheetType, rows: list[dict], workbook: str) -> str:
    cols = [c.name for c in t.columns if c.kind != "currency"]  # the engine does not read a currency column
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


def _build_rows(sheets: list[_Sheet], reports: list[SheetReport], grids: dict, name: str, today: date,
                mapping: dict, errors: list[Issue], warnings: list[Issue]) -> dict[str, list[dict]]:
    by_title = {s.title: s for s in sheets}
    by_type: dict[str, list[dict]] = {}
    for rep in reports:
        if rep.sheet_type is None:
            if rep.visible and not (mapping.get(rep.name) or {}).get("skip"):
                warnings.append(Issue("warning", "no rate sheet type recognised; the sheet is ignored", rep.name))
            elif not rep.visible:
                warnings.append(Issue("warning", "hidden sheet is ignored", rep.name))
            continue
        t = SHEET_TYPES[rep.sheet_type]
        if rep.missing_required:
            errors.append(Issue("error", f"missing required column(s) for a {t.key} sheet: "
                                         + ", ".join(rep.missing_required), rep.name, rep.header_row))
            continue
        rows = _process_with_map(t, rep, grids[rep.name], rep.column_index, name, today, errors, warnings,
                                 by_title[rep.name].formulas)
        for r in rows:
            r["_sheet"] = rep.name
        by_type.setdefault(t.key, []).extend(rows)
    return by_type


def _check_all(by_type: dict[str, list[dict]], reports: list[SheetReport], errors: list[Issue],
               warnings: list[Issue]) -> None:
    if not any(r.sheet_type for r in reports if r.match != "none"):
        errors.append(Issue("error", "no sheet in the workbook matches a rate sheet type"))
    for key, rows in by_type.items():
        t = SHEET_TYPES[key]
        _check_duplicates(t, rows, {}, errors, warnings)
        if key == "groupage":
            _check_bands(rows, errors, warnings)
        if key == "surcharges":
            _check_surcharges(rows, errors, warnings)
        _check_plausibility(t, rows, warnings)
        if not rows:
            warnings.append(Issue("warning", f"no data rows found for {key}", None))
    if by_type and not any(by_type.values()) and not errors:
        errors.append(Issue("error", "the workbook has rate sheet headers but no data rows: nothing to import"))


def import_workbook(path_or_bytes, target_dir, *, mapping: dict | None = None, replace: bool = False,
                    dry_run: bool = False, today: date | None = None, max_bytes: int = DEFAULT_MAX_BYTES,
                    source_name: str | None = None) -> ImportReport:
    """Validate a workbook and write the rate sheet CSVs the pricing engine reads into `target_dir`.

    Errors (with sheet and row) are collected, not raised; nothing is written unless there are none.
    `replace=False` refuses to overwrite a rate sheet file already in `target_dir`. Raises
    `WorkbookRejected` for files that are unsafe or unreadable (macros, encryption, size, not xlsx) and
    `ImportBusy` when another import into the folder is running. `mapping` maps sheet name ->
    {"type": ..., "header_row": n, "columns": {canonical: header or letter}, "skip": bool}. The files are
    staged inside `target_dir`, every file they replace is copied to `superseded/<time>/`, and the swap is
    undone if it fails half way.
    """
    today = today or date.today()
    target = Path(target_dir)
    mapping = _validate_mapping(mapping)
    sheets, name, _size = _load(path_or_bytes, max_bytes, mapping)
    name = source_name or name
    errors: list[Issue] = []
    warnings: list[Issue] = []
    reports, grids = _sheet_reports(sheets, mapping, warnings)
    by_type = _build_rows(sheets, reports, grids, name, today, mapping, errors, warnings)
    _check_all(by_type, reports, errors, warnings)

    files = {SHEET_TYPES[k].file_name: _csv_text(SHEET_TYPES[k], rows, name) for k, rows in by_type.items() if rows}
    if not replace:
        for p in (p for fn in files for p in _same_type_files(target, fn)):
            errors.append(Issue("error", f"{p.name} already exists in {target}; pass replace=True (--replace) "
                                         "to overwrite it"))
    report = ImportReport(name, not errors, dry_run, str(target), {fn: by_type_len(by_type, fn) for fn in files},
                          errors, warnings, reports)
    if errors or dry_run or not files:
        return report
    report.written = _write_atomic(target, files, report, name, replace)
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


LOCK_NAME = ".import.lock"
LOCK_WAIT_SECONDS = 5.0


@contextmanager
def _import_lock(target: Path):
    """Exclusive lock on the folder, so two imports cannot interleave their swaps."""
    handle = open(target / LOCK_NAME, "a+")
    try:
        if fcntl is not None:
            deadline = time.monotonic() + LOCK_WAIT_SECONDS
            while True:
                try:
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except OSError:
                    if time.monotonic() > deadline:
                        raise ImportBusy("another rate sheet import into this folder is running; "
                                         "try again in a moment") from None
                    time.sleep(0.1)
        yield
    finally:
        handle.close()  # closing releases the lock


def _write_file(path: Path, text: str) -> None:
    with open(path, "w", encoding="utf-8", newline="") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())


def _rollback(target: Path, aside: Path, journal: list[tuple[str, Path]]) -> None:
    """Undo a half-finished swap, newest step first. Best effort per step; the backups are in `aside`."""
    for action, path in reversed(journal):
        try:
            if action == "remove":
                path.unlink(missing_ok=True)
            elif action == "restore":
                tmp = path.with_name(f".{path.name}.rollback")
                shutil.copy2(aside / path.name, tmp)
                os.replace(tmp, path)
            elif action == "unmove":
                os.replace(aside / path.name, path)
        except OSError:
            pass


def _write_atomic(target: Path, files: dict[str, str], report: ImportReport, workbook: str,
                  replace: bool = True) -> bool:
    """Stage the complete new set inside `target` (same filesystem), back up every file it replaces to
    `<target>/superseded/<time>/`, then swap with os.replace and roll back on any failure. Files of the
    same type with another name (for example an older `road_groupage_tariff_2026Q3.csv`) are moved to the
    same backup folder, so the engine finds exactly one file per sheet type. Runs under an exclusive lock.
    Returns False (and adds an error to the report) when `replace` is off and a file of the type exists."""
    target.mkdir(parents=True, exist_ok=True)
    with _import_lock(target):
        superseded = [p for fn in files for p in _same_type_files(target, fn)]
        if not replace and superseded:
            for p in superseded:
                report.errors.append(Issue("error", f"{p.name} already exists in {target}; pass replace=True "
                                                    "(--replace) to overwrite it"))
            report.ok = False
            return False
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        aside = target / "superseded" / stamp
        moved_aside = [p for p in superseded if p.name not in files]
        backups = [p for p in [*(target / fn for fn in files), *moved_aside, target / MANIFEST_NAME] if p.exists()]
        manifest = {"source_workbook": workbook, "imported_at": datetime.now().isoformat(timespec="seconds"),
                    "files": report.files, "provenance_columns": list(PROVENANCE_COLUMNS)}
        if backups:
            manifest["backup"] = f"superseded/{stamp}"
        if moved_aside:
            manifest["superseded"] = [p.name for p in moved_aside]
        tmp = Path(tempfile.mkdtemp(prefix=".rate_import_", dir=target))
        journal: list[tuple[str, Path]] = []
        try:
            for fn, text in files.items():
                _write_file(tmp / fn, text)
            _write_file(tmp / MANIFEST_NAME, json.dumps(manifest, indent=2))
            if backups:
                aside.mkdir(parents=True, exist_ok=True)
                for p in backups:
                    shutil.copy2(p, aside / p.name)
            try:
                for fn in [*files, MANIFEST_NAME]:
                    dest = target / fn
                    journal.append(("restore" if dest.exists() else "remove", dest))
                    os.replace(tmp / fn, dest)
                for p in moved_aside:
                    journal.append(("unmove", p))
                    os.replace(p, aside / p.name)
            except BaseException:
                _rollback(target, aside, journal)
                raise
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
    return True


# --- CLI ----------------------------------------------------------------------------------------------

def _print_issues(issues: list[Issue], limit: int = 50) -> None:
    for i in issues[:limit]:
        print("  " + str(i))
    if len(issues) > limit:
        print(f"  ... and {len(issues) - limit} more")


def _max_mb(text: str) -> float:
    try:
        value = float(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"'{text}' is not a number") from None
    if not math.isfinite(value) or not 0 < value <= 1024:
        raise argparse.ArgumentTypeError("must be more than 0 and at most 1024")
    return value


def _inspect_cli(a, mapping) -> int:
    rep = inspect_workbook(a.workbook, mapping=mapping, max_bytes=int(a.max_mb * 1024 * 1024))
    if a.json:
        print(json.dumps(rep.to_dict(), indent=2, default=str))
        return 0
    print(f"{rep.source_name}: {len(rep.sheets)} sheet(s)")
    for s in rep.sheets:
        print(f"  {s.name}: {s.sheet_type or 'not recognised'} ({s.match}), header row {s.header_row}, "
              f"{s.data_rows} data rows" + (f", missing: {', '.join(s.missing_required)}" if s.missing_required else "")
              + (f", ignored columns: {', '.join(s.unmapped_headers)}" if s.unmapped_headers else ""))
    _print_issues(rep.warnings)
    return 0


def _print_report(rep: ImportReport, as_json: bool) -> None:
    if as_json:
        print(json.dumps(rep.to_dict(), indent=2, default=str))
        return
    for fn, n in rep.files.items():
        print(f"{fn}: {n} rows")
    if rep.errors:
        print(f"{len(rep.errors)} error(s), nothing written:")
        _print_issues(rep.errors)
    if rep.warnings:
        print(f"{len(rep.warnings)} warning(s):")
        _print_issues(rep.warnings)
    if rep.dry_run and not rep.errors:
        print("dry run, nothing written")
    elif rep.written:
        print(f"written to {rep.target_dir}")
    elif not rep.errors:
        print("nothing written")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m quote_desk.rate_sheet_import",
                                 description="Import an Excel workbook into the rate sheet files the pricing engine reads. "
                                             "Exit code 0 ok, 1 validation errors, 2 file rejected or arguments invalid.")
    ap.add_argument("workbook")
    ap.add_argument("--out", help="directory to write the rate sheet CSV files to")
    ap.add_argument("--dry-run", action="store_true", help="validate and report; write nothing")
    ap.add_argument("--inspect", action="store_true", help="only list the sheets and what they match")
    ap.add_argument("--replace", action="store_true", help="overwrite rate sheet files already in --out")
    ap.add_argument("--mapping", help="JSON file: sheet name -> {type, header_row, columns, skip}")
    ap.add_argument("--max-mb", type=_max_mb, default=DEFAULT_MAX_BYTES / (1024 * 1024), help="size limit in MiB")
    ap.add_argument("--json", action="store_true", help="print the report as JSON")
    a = ap.parse_args(argv)
    if not a.inspect and not a.out:
        ap.error("--out is required unless --inspect is given")
    try:
        mapping = None
        if a.mapping:
            mapping = _validate_mapping(json.loads(Path(a.mapping).read_text(encoding="utf-8")))
        if a.inspect:
            return _inspect_cli(a, mapping)
        rep = import_workbook(a.workbook, a.out, mapping=mapping, replace=a.replace, dry_run=a.dry_run,
                              max_bytes=int(a.max_mb * 1024 * 1024))
    except WorkbookRejected as exc:
        print(f"rejected: {exc}", file=sys.stderr)
        return 2
    except (ValueError, OSError, ImportBusy) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    _print_report(rep, a.json)
    return 0 if rep.ok else 1


if __name__ == "__main__":
    sys.exit(main())
