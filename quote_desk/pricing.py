"""Rule-based pricing (demo/pricing_rules.md for the demo data). No AI: these rules calculate every euro.

Every cost line cites the rate sheet, the row (spreadsheet row number, header = row 1) and the
valid dates it came from. For sheets written by the workbook import (quote_desk/rate_sheet_import.py)
the citation is the workbook's sheet and Excel row, kept in the source_* columns. Files are found by
name pattern (see REQUIRED_SHEETS and OPTIONAL_SHEETS). Money is Decimal, each cost line rounded to the cent (half up), the
price rounded to the nearest EUR 5 (half up), but never so far down that the margin left after rounding
falls below the requested margin or the floor, whichever is lower (then it is rounded up to the next
EUR 5; see price_for_margin). A price is never below cost.

Rates must be valid on the pricing date: the pick-up or cargo-ready date, or the quote date if
that is later. A lane that exists only in rates not valid on that date is refused as
`expired_rate`; a lane not on file at all is `no_rate`. Both go to senior review. Sheets whose
file name contains EXPIRED are loaded only to recognise lanes, never to price. The EURUSD row is
looked up with the same validity rule and is cited in the draft (`fx`); its valid-to date caps the
quote's validity like any other row.

Inputs are checked before pricing: a weight, volume or loading metres of zero or less, or a container
count that is not a whole number of at least 1, is `missing_input`. Rate sheet problems go to senior
review instead of being priced silently: a zero or negative freight rate or total cost (`BAD_RATE`,
refused), two different rows valid for the same fee, band or exchange rate (`AMBIGUOUS_RATE`), an
Incoterm the engine has no cost scope for (`INCOTERM`), cargo heavier than the containers can carry
(`OVERWEIGHT`) and non-stackable groupage without a floor area (`NON_STACKABLE`).
"""
from __future__ import annotations

import csv
import hashlib
import json
import re
from contextvars import ContextVar
from dataclasses import asdict, dataclass, field, is_dataclass
from datetime import date, timedelta
from decimal import ROUND_CEILING, ROUND_HALF_UP, Decimal, InvalidOperation
from pathlib import Path

from quote_desk import config

D = Decimal
CENT = D("0.01")

# --- Constants that are house rules, not rates: in config.py (names kept here) -----------------------
CFS_MINIMUM_EUR = config.CFS_MINIMUM_EUR
CONTAINER_MAX_PAYLOAD_KG = config.CONTAINER_MAX_PAYLOAD_KG
TRAILER_WIDTH_M = config.TRAILER_WIDTH_M
SEA_INCOTERM_SCOPE = config.SEA_INCOTERM_SCOPE
DEFAULT_SEA_SCOPE = SEA_INCOTERM_SCOPE["FOB"]


def money(x: Decimal) -> Decimal:
    return x.quantize(CENT, rounding=ROUND_HALF_UP)


def round_to_5(x: Decimal) -> Decimal:
    step = config.ROUND_TO_EUR
    return (x / step).quantize(D(1), rounding=ROUND_HALF_UP) * step


def _round_up_to_5(x: Decimal) -> Decimal:
    step = config.ROUND_TO_EUR
    return (x / step).to_integral_value(rounding=ROUND_CEILING) * step


def price_for_margin(cost: Decimal, margin: Decimal, floor: Decimal) -> Decimal:
    """The price for `margin` on price: cost / (1 - margin) rounded to the nearest EUR 5 (half up), or
    up to the next EUR 5 when the nearest would leave an effective margin (1 - cost / price) below the
    requested margin or the floor, whichever is lower. So a margin at or above the floor still clears
    the floor after rounding, a margin below it (senior approval) is never undercut further, and the
    price is never below cost. Shared by pricing.price and the server's approval step."""
    cost, margin = D(cost), D(margin)
    raw = cost / (1 - margin)
    price = round_to_5(raw)
    guard = min(margin, D(floor))
    if price <= 0 or price < cost or (1 - cost / price) < guard:
        price = _round_up_to_5(raw)
    return price


def effective_margin(cost: Decimal, price: Decimal) -> Decimal | None:
    """1 - cost / price, to four places; None without a positive price."""
    if price is None or D(price) <= 0:
        return None
    return (1 - D(cost) / D(price)).quantize(D("0.0001"), rounding=ROUND_HALF_UP)


# --- Data contracts ------------------------------------------------------------

@dataclass
class Container:
    type: str  # 20GP, 40GP or 40HC
    count: int = 1


@dataclass
class PricingInput:
    service: str  # groupage, ftl, fcl, lcl
    quote_date: date
    pickup_date: date | None = None  # pick-up (road) or cargo-ready (sea) date
    origin_city: str | None = None
    origin_country: str | None = None
    destination_city: str | None = None
    destination_country: str | None = None
    weight_kg: Decimal | None = None
    volume_cbm: Decimal | None = None
    loading_metres: Decimal | None = None
    containers: list[Container] = field(default_factory=list)
    incoterm: str | None = None
    port_of_loading: str | None = None
    port_of_discharge: str | None = None
    dangerous_goods: bool = False
    tail_lift: bool = False
    private_address: bool = False
    margin: Decimal | None = None  # rep's margin; None means the target for the service
    # Groupage only. False: the cargo cannot be stacked, so it takes floor_area_m2 / trailer width loading
    # metres at least. None (not stated) changes nothing. The extraction schema does not carry these yet.
    stackable: bool | None = None
    floor_area_m2: Decimal | None = None


@dataclass
class CostLine:
    label: str
    amount_eur: Decimal
    sheet: str
    row: int
    valid_from: str
    valid_to: str
    basis: str = ""


@dataclass
class Flag:
    # NO_RATE, EXPIRED_RATE, MISSING_INPUT, BAD_RATE (refusals); OVER_THRESHOLD, BELOW_FLOOR,
    # AMBIGUOUS_RATE, INCOTERM, OVERWEIGHT, NON_STACKABLE (priced, senior review)
    code: str
    detail: str


@dataclass
class PricedDraft:
    service: str
    status: str  # priced, no_rate, expired_rate, missing_input
    pricing_date: date
    cost_lines: list[CostLine] = field(default_factory=list)
    cost_eur: Decimal | None = None
    chargeable: str = ""
    margin: Decimal | None = None
    margin_rule: str = ""
    price_eur: Decimal | None = None
    valid_until: date | None = None
    flags: list[Flag] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    # Ocean only: the ports the price was made for, {"port_of_loading": {"code", "name"}, "port_of_discharge": {...}}.
    # Filled even when the request did not state them (the engine chose the discharge port).
    ports: dict = field(default_factory=dict)
    # Sea only: the EURUSD row used, {"pair", "rate", "sheet", "row", "valid_from", "valid_to"}.
    fx: dict = field(default_factory=dict)
    # Sea only: the Incoterm scope priced, {"incoterm", "supported", "includes": [...]}.
    scope: dict = field(default_factory=dict)
    # Every rate sheet row the price depends on ([sheet, row] pairs: cost lines, distances, the exchange
    # rate) and a hash of their contents, so the desk can tell when a cited row changed after pricing.
    rate_rows: list = field(default_factory=list)
    rates_fingerprint: str = ""

    @property
    def senior_review(self) -> bool:
        return bool(self.flags)

    def to_dict(self) -> dict:
        return _jsonable(self)


def _jsonable(obj):
    if is_dataclass(obj):
        return {k: _jsonable(v) for k, v in asdict(obj).items()}
    if isinstance(obj, dict):
        return {k: _jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_jsonable(v) for v in obj]
    if isinstance(obj, (set, frozenset)):
        return sorted(_jsonable(v) for v in obj)
    if isinstance(obj, Decimal):
        return str(obj)
    if isinstance(obj, date):
        return obj.isoformat()
    return obj


class Refusal(Exception):
    """The request cannot be priced from the sheets; the reason decides the queue."""

    def __init__(self, status: str, flag: str, detail: str):
        super().__init__(detail)
        self.status, self.flag, self.detail = status, flag, detail


def _no_rate(detail):
    return Refusal("no_rate", "NO_RATE", detail)


def _expired(detail):
    return Refusal("expired_rate", "EXPIRED_RATE", detail)


def _missing(detail):
    return Refusal("missing_input", "MISSING_INPUT", detail)


def _bad_rate(detail):
    return Refusal("no_rate", "BAD_RATE", detail)


# --- One pricing run: flags raised on the way, rows cited ---------------------------------------------

@dataclass
class _Run:
    flags: list[Flag] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    fx: dict = field(default_factory=dict)
    cited: dict = field(default_factory=dict)  # (sheet, row) -> canonical row content

    def flag(self, code: str, detail: str) -> None:
        if not any(f.code == code and f.detail == detail for f in self.flags):
            self.flags.append(Flag(code, detail))


_RUN: ContextVar[_Run | None] = ContextVar("quote_desk_pricing_run", default=None)


def _flag(code: str, detail: str) -> None:
    run = _RUN.get()
    if run is not None:
        run.flag(code, detail)


def _cite(row: dict | None) -> None:
    run = _RUN.get()
    if run is not None and row is not None and "_sheet" in row:
        run.cited[(row["_sheet"], row["_row"])] = _row_content(row)


# --- Rate book -------------------------------------------------------------------

def _read(path: Path) -> list[dict]:
    """Rows of one rate sheet CSV. `_sheet` and `_row` are what a cost line cites: the CSV file and row
    (header = row 1), or, for files written by the workbook import (columns source_workbook,
    source_sheet, source_row), the workbook's sheet and Excel row the rate came from."""
    with path.open(newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    for i, row in enumerate(rows, start=2):
        workbook, sheet, xl_row = (str(row.get(k) or "").strip() for k in PROVENANCE_COLUMNS)
        if sheet and xl_row.isdigit():
            row["_sheet"] = f"{sheet} ({workbook})" if workbook else sheet
            row["_row"] = int(xl_row)
        else:
            row["_sheet"], row["_row"] = path.name, i
    return rows


# Rate sheet files are found by pattern in the rate sheet folder, so their names need no quarter or
# month. Required files: without them nothing can be priced. Optional files: when one is missing,
# the engine has no rates for that service, and its requests get the usual no-rate handling.
PROVENANCE_COLUMNS = ("source_workbook", "source_sheet", "source_row")
REQUIRED_SHEETS = {"groupage": "road_groupage_tariff*.csv", "surcharges": "surcharges_and_fees*.csv",
                   "distances": "distance_table_km*.csv"}
OPTIONAL_SHEETS = {"ftl": "road_ftl_rates*.csv", "lcl": "sea_lcl_rates*.csv"}
FCL_PATTERN = "sea_fcl_rates*.csv"  # several files allowed; names containing EXPIRED only recognise lanes


class RateSheetsError(RuntimeError):
    """The rate sheet folder cannot be used (missing required file, two files for one sheet)."""


def find_sheet(directory: Path, pattern: str, *, required: bool) -> Path | None:
    """The one file in `directory` matching `pattern`. None when missing and optional."""
    matches = sorted(p for p in Path(directory).glob(pattern) if p.is_file())
    if len(matches) > 1:
        raise RateSheetsError(f"more than one rate sheet file matches {pattern} in {directory}: "
                              + ", ".join(p.name for p in matches) + ". Keep one and move the others away.")
    if not matches:
        if required:
            raise RateSheetsError(f"no rate sheet file matching {pattern} in {directory}. "
                                  "Import a rate sheet workbook (Rate sheets screen, or "
                                  "python -m quote_desk.rate_sheet_import).")
        return None
    return matches[0]


def rate_sheet_status(directory: Path | None = None) -> dict:
    """What the engine finds in the rate sheet folder, for the status page. Never raises."""
    folder = Path(directory if directory is not None else config.RATE_SHEETS_DIR)
    files, missing, problems = {}, [], []
    for key, pattern in {**REQUIRED_SHEETS, **OPTIONAL_SHEETS}.items():
        try:
            found = find_sheet(folder, pattern, required=False)
        except RateSheetsError as e:
            problems.append(str(e))
            continue
        if found is None:
            missing.append(key)
        else:
            files[key] = found.name
    fcl = sorted(p.name for p in folder.glob(FCL_PATTERN) if "EXPIRED" not in p.name.upper())
    if fcl:
        files["fcl"] = ", ".join(fcl)
    else:
        missing.append("fcl")
    blocking = [k for k in REQUIRED_SHEETS if k in missing]
    if blocking:
        problems.append("required rate sheet file(s) missing: " + ", ".join(
            REQUIRED_SHEETS[k] for k in blocking))
    no_rates = [k for k in ("ftl", "fcl", "lcl") if k in missing or (k == "lcl" and "fcl" in missing)]
    return {"ok": not problems, "folder": str(folder), "files": files, "problems": problems,
            "services_without_rates": no_rates}


def _valid_on(row: dict, on: date) -> bool:
    return date.fromisoformat(row["valid_from"]) <= on <= date.fromisoformat(row["valid_to"])


def _key(name: str) -> str:
    return " ".join(name.strip().casefold().split())


def _norm(value) -> str:
    """Case- and space-insensitive form of a code or category cell ("Road " == "road")."""
    return " ".join(str(value or "").strip().casefold().split())


# Columns that do not change what a row prices: provenance, validity and description. Two rows valid on
# the same date that differ in anything else are ambiguous.
_NOT_PRICED = {"description", "valid_from", "valid_to", *PROVENANCE_COLUMNS}


def _row_content(row: dict) -> str:
    return json.dumps({k: v for k, v in row.items() if not str(k).startswith("_")}, sort_keys=True,
                      ensure_ascii=False)


def _cites(rows: list[dict]) -> str:
    return ", ".join(f"{r['_sheet']} row {r['_row']}" for r in rows)


def _unique(rows: list[dict], what: str) -> dict:
    """The row to use when several are valid on the pricing date. Rows that price the same are fine
    (the first is cited); rows that price differently are flagged AMBIGUOUS_RATE for senior review."""
    priced = {json.dumps({k: _norm(v) for k, v in r.items() if not str(k).startswith("_") and k not in _NOT_PRICED},
                         sort_keys=True) for r in rows}
    if len(priced) > 1:
        _flag("AMBIGUOUS_RATE", f"{what}: {len(rows)} different rows are valid ({_cites(rows)}); "
                                f"priced from {rows[0]['_sheet']} row {rows[0]['_row']}: check the rate sheet")
    return rows[0]


def _amount(row: dict, column: str, what: str, *, allow_zero: bool = False) -> Decimal:
    """A rate cell as Decimal. Not a number, negative, or zero (unless allowed) is BAD_RATE: never quoted."""
    raw = row.get(column)
    try:
        value = D(str(raw).strip())
    except (InvalidOperation, ValueError):
        value = None
    if value is None or not value.is_finite() or value < 0 or (value == 0 and not allow_zero):
        raise _bad_rate(f"{what} in {row.get('_sheet')} row {row.get('_row')} is {raw!r}: a zero, negative "
                        "or unreadable rate is never quoted. Check the rate sheet")
    return value


class RateBook:
    """All rate sheets in one directory, with lookups."""

    def __init__(self, directory: Path | None = None):
        # None: the configured folder, read at call time (the server sets it with config.use_data_dir)
        self.dir = Path(directory if directory is not None else config.RATE_SHEETS_DIR)
        if not self.dir.is_dir():
            raise RateSheetsError(f"the rate sheet folder {self.dir} does not exist. Import a rate sheet "
                                  "workbook (Rate sheets screen, or python -m quote_desk.rate_sheet_import).")
        def sheet(pattern: str, required: bool) -> list[dict]:
            path = find_sheet(self.dir, pattern, required=required)
            return _read(path) if path else []

        self.groupage = sheet(REQUIRED_SHEETS["groupage"], True)
        self.surcharges = sheet(REQUIRED_SHEETS["surcharges"], True)
        distance_rows = sheet(REQUIRED_SHEETS["distances"], True)
        self.ftl = sheet(OPTIONAL_SHEETS["ftl"], False)  # missing: no FTL rates
        self.lcl = sheet(OPTIONAL_SHEETS["lcl"], False)  # missing: no LCL rates
        self.fcl, self.fcl_expired = [], []
        for path in sorted(self.dir.glob(FCL_PATTERN)):
            (self.fcl_expired if "EXPIRED" in path.name.upper() else self.fcl).extend(_read(path))
        self.distance_rows = distance_rows

        self.distances = {}
        for row in distance_rows:
            self.distances[(_key(row["from_city"]), _key(row["to_city"]))] = row

        self.cities = {}  # key -> (canonical name, country)
        for row in self.ftl:
            self.cities[_key(row["origin_city"])] = (row["origin_city"], row["origin_country"])
            self.cities[_key(row["destination_city"])] = (row["destination_city"], row["destination_country"])
        for name, country in config.EXTRA_CITY_COUNTRY.items():
            self.cities.setdefault(_key(name), (name, country))

        self.ports = {}  # LOCODE -> port city name
        for row in self.fcl + self.fcl_expired:
            self.ports[row["port_of_loading"]] = row["pol_name"]
            self.ports[row["port_of_discharge"]] = row["pod_name"]
        self._index: dict | None = None

    def row_index(self) -> dict:
        """(sheet, row) -> canonical row content, over every sheet (for the rate fingerprint)."""
        if self._index is None:
            index = {}
            for rows in (self.groupage, self.surcharges, self.distance_rows, self.ftl, self.lcl, self.fcl,
                         self.fcl_expired):
                for r in rows:
                    index[(r["_sheet"], r["_row"])] = _row_content(r)
            self._index = index
        return self._index

    # names and places
    def city(self, name: str | None) -> str | None:
        if not name:
            return None
        k = _key(name)
        k = _key(config.CITY_ALIASES.get(k, name))
        return self.cities[k][0] if k in self.cities else name.strip()

    def country(self, city: str | None, given: str | None = None) -> str | None:
        if given:
            return given.strip().upper()
        entry = self.cities.get(_key(city)) if city else None
        return entry[1] if entry else None

    def port_code(self, name: str | None) -> str | None:
        if not name:
            return None
        k = _key(name)
        if k.upper() in self.ports:
            return k.upper()
        if k in config.SEA_PORT_ALIASES:
            return config.SEA_PORT_ALIASES[k]
        for code, port_name in self.ports.items():
            if _key(port_name) == k:
                return code
        return None

    def distance(self, a: str, b: str) -> tuple[int, dict | None] | None:
        """Road km between two cities; (PORT_CITY_KM, None) for the same city."""
        ka, kb = _key(a), _key(b)
        if ka == kb:
            return config.PORT_CITY_KM, None
        row = self.distances.get((ka, kb)) or self.distances.get((kb, ka))
        return (int(row["road_km"]), row) if row else None

    # surcharges
    def fee(self, code: str, on: date) -> dict:
        want = _norm(code)
        rows = [r for r in self.surcharges if _norm(r["code"]) == want and _valid_on(r, on)]
        if not rows:
            raise _expired(f"no {code} surcharge valid on {on}")
        return _unique(rows, f"{code} surcharge on {on}")

    def road_fuel(self, on: date) -> dict:
        rows = [r for r in self.surcharges if _norm(r["applies_to"]) == "road"
                and _norm(r["unit"]).startswith("percent") and _valid_on(r, on)]
        if not rows:
            raise _expired(f"no road fuel surcharge valid on {on} (pick-up month not on file)")
        return _unique(rows, f"road fuel surcharge on {on}")

    def eurusd_on(self, on: date) -> tuple[Decimal, dict]:
        """The EURUSD rate (USD per EUR) valid on `on`, with its row."""
        rows = [r for r in self.surcharges if _norm(r["code"]) == "eurusd"]
        if not rows:
            raise _no_rate("no EURUSD row in the surcharges sheet: sea rates cannot be converted")
        valid = [r for r in rows if _valid_on(r, on)]
        if not valid:
            raise _expired(f"no EURUSD rate valid on {on}: sea rates cannot be converted")
        row = _unique(valid, f"EURUSD rate on {on}")
        return _amount(row, "amount", "EURUSD rate"), row

    def port_name(self, code: str) -> str:
        """Port city name for a LOCODE (from the FCL sheets). Without it a sea lane cannot be priced."""
        name = self.ports.get(code)
        if not name:
            raise _no_rate(f"port {code} is not in any FCL rate sheet, so its name and haulage are unknown")
        return name


def current_rates_fingerprint(rate_rows: list, book: RateBook | None = None) -> str | None:
    """The fingerprint of the rows `rate_rows` cites as they are on file now; None when one of them is
    no longer on file (or the sheets cannot be read)."""
    try:
        index = (book or default_book()).row_index()
    except (RateSheetsError, OSError, KeyError, ValueError):
        return None
    parts = []
    for sheet, row in rate_rows:
        content = index.get((sheet, int(row)))
        if content is None:
            return None
        parts.append([sheet, int(row), content])
    return _fingerprint(parts)


def _fingerprint(parts: list) -> str:
    return hashlib.sha256(json.dumps(sorted(parts), ensure_ascii=False).encode()).hexdigest()


# The book for the configured folder, reloaded when a file in the folder changes (an import in this
# or another process), so new quotes always price from the current sheets.
_BOOK: dict[str, tuple[tuple, RateBook]] = {}


def _folder_signature(folder: Path) -> tuple:
    try:
        return tuple(sorted((p.name, p.stat().st_mtime_ns, p.stat().st_size) for p in folder.glob("*.csv")))
    except OSError:
        return ()


def default_book() -> RateBook:
    folder = Path(config.RATE_SHEETS_DIR)
    signature = (str(folder.resolve()), _folder_signature(folder))
    hit = _BOOK.get("book")
    if hit and hit[0] == signature:
        return hit[1]
    book = RateBook(folder)
    _BOOK["book"] = (signature, book)
    return book


default_book.cache_clear = _BOOK.clear  # type: ignore[attr-defined]


def _line(label: str, amount: Decimal, row: dict, basis: str = "") -> CostLine:
    _cite(row)
    return CostLine(label, money(amount), row["_sheet"], row["_row"], row["valid_from"], row["valid_to"], basis)


def _fx(book: RateBook, on: date) -> Decimal:
    """The EURUSD rate for `on`, recorded in the run (cited in the draft, caps its validity)."""
    rate, row = book.eurusd_on(on)
    _cite(row)
    run = _RUN.get()
    if run is not None:
        run.fx = {"pair": "EURUSD", "rate": str(rate), "unit": row.get("unit", ""), "sheet": row["_sheet"],
                  "row": row["_row"], "valid_from": row["valid_from"], "valid_to": row["valid_to"]}
    return rate


def _fx_text(book: RateBook, on: date) -> str:
    run = _RUN.get()
    fx = run.fx if run is not None and run.fx else None
    return f" (EURUSD {fx['sheet']} row {fx['row']})" if fx else ""


def _fee_line(book: RateBook, code: str, on: date, label: str, times: int = 1) -> CostLine:
    row = book.fee(code, on)
    amount = _amount(row, "amount", f"{code} amount", allow_zero=True)
    if _norm(row["unit"]).startswith("usd"):
        rate = _fx(book, on)
        unit_eur = money(amount / rate)
        basis = f"USD {amount} / {rate} USD per EUR{_fx_text(book, on)} = EUR {unit_eur}"
    else:
        unit_eur = amount
        basis = f"EUR {amount}"
    if times != 1:
        basis += f" × {times}"
    return _line(label, unit_eur * times, row, basis)


def _fmt(x: Decimal) -> str:
    return f"{x.normalize():f}"


# --- Input checks ------------------------------------------------------------------

def _positive(value, label: str) -> Decimal | None:
    """None stays None (not stated); anything else must be a finite number above 0."""
    if value is None:
        return None
    try:
        d = D(str(value))
    except (InvalidOperation, ValueError):
        raise _missing(f"{label} is not a number ({value!r})") from None
    if not d.is_finite() or d <= 0:
        raise _missing(f"{label} must be more than 0 (the request gives {value})")
    return d


def _check_inputs(req: PricingInput) -> None:
    _positive(req.weight_kg, "gross weight")
    _positive(req.volume_cbm, "volume")
    _positive(req.loading_metres, "loading metres")
    _positive(req.floor_area_m2, "floor area")


def _containers(req: PricingInput) -> list[Container]:
    """The requested containers, one entry per type (duplicate lines of one type are added together).
    A count that is not a whole number of at least 1, or an unknown type, is missing input."""
    merged: dict[str, int] = {}
    for c in req.containers:
        ctype = str(c.type or "").strip().upper()
        count = c.count
        try:
            whole = (not isinstance(count, bool)) and D(str(count)) == D(str(count)).to_integral_value()
        except (InvalidOperation, ValueError):
            whole = False
        if ctype not in config.CONTAINER_TYPES or not whole or int(D(str(count))) < 1:
            raise _missing(f"unknown container {count} × {c.type}")
        merged[ctype] = merged.get(ctype, 0) + int(D(str(count)))
    if len(merged) < len(req.containers):
        run = _RUN.get()
        if run is not None:
            run.notes.append("container lines of the same type added together: "
                             + ", ".join(f"{n} × {t}" for t, n in merged.items()))
    return [Container(t, n) for t, n in merged.items()]


# --- Road --------------------------------------------------------------------------

def _groupage(book: RateBook, origin: str, dest: str, origin_country: str | None,
              dest_country: str | None, on: date, weight_kg, volume_cbm, loading_metres,
              dg: bool, tail_lift: bool, private: bool, prefix: str = "",
              stackable: bool | None = None, floor_area_m2=None) -> tuple[list[CostLine], str]:
    if weight_kg is None:
        raise _missing("gross weight is required for groupage")
    oc = book.country(origin, origin_country)
    dc = book.country(dest, dest_country)
    if not book.groupage:
        raise _no_rate("the groupage tariff has no rows")
    current = [r for r in book.groupage if _valid_on(r, on)] or book.groupage
    networks = {frozenset(r["network_countries"].split()) for r in current}
    if len(networks) > 1:
        _flag("AMBIGUOUS_RATE", f"groupage tariff rows valid on {on} list different network countries "
                                f"({_cites(current)}): only countries in all of them are taken as covered")
    network = frozenset.intersection(*networks)
    outside = [f"{c or '?'} ({city})" for c, city in ((oc, origin), (dc, dest)) if c not in network]
    if outside:
        raise _no_rate(f"groupage network does not cover {', '.join(outside)}")

    dist = book.distance(origin, dest)
    if dist is None:
        raise _no_rate(f"no road distance on file for {origin} → {dest}")
    km, dist_row = dist
    _cite(dist_row)

    band_rows = [r for r in book.groupage if _in_band(km, r["distance_band_km"])]
    valid = [r for r in band_rows if _valid_on(r, on)]
    if not valid:
        raise _expired(f"groupage tariff not valid on {on}")
    row = _unique(valid, f"groupage band for {km} km on {on}")

    weight = D(weight_kg)
    by_volume = D(volume_cbm or 0) * config.GROUPAGE_KG_PER_CBM
    ldm = D(loading_metres or 0)
    ldm_note = ""
    if stackable is False:
        if floor_area_m2 is not None:
            by_floor = (D(floor_area_m2) / TRAILER_WIDTH_M).quantize(CENT, rounding=ROUND_CEILING)
            if by_floor > ldm:
                ldm = by_floor
                ldm_note = f" (not stackable: {_fmt(D(floor_area_m2))} m² floor / {TRAILER_WIDTH_M} m)"
        else:
            _flag("NON_STACKABLE", "the cargo is not stackable and its floor area is not known: the loading "
                                   "metres, and so the chargeable weight, may be too low")
    by_ldm = ldm * config.GROUPAGE_KG_PER_LDM
    chargeable = max(weight, by_volume, by_ldm)
    chargeable_text = (
        f"chargeable {_fmt(chargeable)} kg = max(actual {_fmt(weight)} kg, "
        f"{_fmt(D(volume_cbm or 0))} cbm × {config.GROUPAGE_KG_PER_CBM} = {_fmt(by_volume)} kg, "
        f"{_fmt(ldm)} ldm{ldm_note} × {config.GROUPAGE_KG_PER_LDM:,} = {_fmt(by_ldm)} kg)"
    )
    column = next((col for limit, col in config.GROUPAGE_WEIGHT_COLUMNS if chargeable <= limit), None)
    if column is None:
        raise _no_rate(f"chargeable weight {_fmt(chargeable)} kg is above the groupage tariff's 10,000 kg")

    rate = _amount(row, column, "groupage rate")
    minimum = _amount(row, "minimum_charge_eur", "groupage minimum charge", allow_zero=True)
    by_rate = rate * chargeable / 100
    km_text = f"{km} km" + (" (same city)" if dist_row is None else f", distance table row {dist_row['_row']}")
    if by_rate >= minimum:
        freight = _line(f"{prefix}Groupage freight {origin} → {dest}", by_rate, row,
                        f"EUR {rate}/100 kg × {_fmt(chargeable)} kg; band {row['distance_band_km']} km ({km_text})")
    else:
        freight = _line(f"{prefix}Groupage freight {origin} → {dest} (minimum charge)", minimum, row,
                        f"minimum EUR {minimum} > EUR {rate}/100 kg × {_fmt(chargeable)} kg = {money(by_rate)}; "
                        f"band {row['distance_band_km']} km ({km_text})")
    lines = [freight, _fuel_line(book, freight, on, prefix)]
    if dg:
        lines.append(_fee_line(book, "ADR_GROUPAGE", on, f"{prefix}Dangerous goods surcharge (groupage)"))
    if tail_lift:
        lines.append(_fee_line(book, "TAIL_LIFT", on, f"{prefix}Tail-lift delivery"))
    if private:
        lines.append(_fee_line(book, "PRIVATE", on, f"{prefix}Delivery to private address"))
    return lines, chargeable_text


def _in_band(km: int, band: str) -> bool:
    low, _, high = band.partition("-")
    if band.endswith("+"):
        return km >= int(band[:-1])
    return int(low) <= km <= int(high)


def _fuel_line(book: RateBook, freight: CostLine, on: date, prefix: str = "") -> CostLine:
    row = book.road_fuel(on)
    pct = _amount(row, "amount", "road fuel surcharge", allow_zero=True)
    return _line(f"{prefix}Fuel surcharge {_fmt(pct)}%", freight.amount_eur * pct / 100, row,
                 f"{_fmt(pct)}% × freight EUR {freight.amount_eur} ({on:%B %Y} rate)")


def _ftl(book: RateBook, req: PricingInput, on: date) -> tuple[list[CostLine], str]:
    origin, dest = book.city(req.origin_city), book.city(req.destination_city)
    if not origin or not dest:
        raise _missing("origin and destination are required for FTL")
    lane = [r for r in book.ftl
            if _key(r["origin_city"]) == _key(origin) and _key(r["destination_city"]) == _key(dest)]
    if not lane:
        raise _no_rate(f"no FTL rate on file for {origin} → {dest}")
    valid = [r for r in lane if _valid_on(r, on)]
    if not valid:
        raise _expired(f"FTL rates for {origin} → {dest} not valid on {on}")
    for r in valid:  # a zero or broken row must not win "cheapest"
        _amount(r, "rate_eur_excl_fuel", f"FTL rate ({r.get('carrier')})")
    row = min(valid, key=lambda r: D(r["rate_eur_excl_fuel"]))
    others = len(valid) - 1
    freight = _line(f"FTL freight {origin} → {dest} ({row['carrier']})", D(row["rate_eur_excl_fuel"]), row,
                    f"lane {row['lane_id']}, cheapest of {len(valid)} valid carrier{'s' if others else ''}")
    lines = [freight, _fuel_line(book, freight, on)]
    if req.dangerous_goods:
        lines.append(_fee_line(book, "ADR_FTL", on, "Dangerous goods surcharge (full truck)"))
    return lines, "full truck"


# --- Sea ---------------------------------------------------------------------------

def _sea_scope(req: PricingInput) -> tuple[frozenset, dict]:
    """What the sea quote includes for the request's Incoterm; flags terms without a known scope."""
    code = (req.incoterm or "").strip().upper()[:3] or None
    scope = SEA_INCOTERM_SCOPE.get(code or "")
    if scope is None:
        supported = ", ".join(SEA_INCOTERM_SCOPE)
        what = f"Incoterm {code}" if code else "no Incoterm"
        _flag("INCOTERM", f"{what}: the engine prices sea quotes only for {supported} (the buyer's side). "
                          f"Priced on the FOB scope (ocean freight, destination charges, import customs): "
                          f"check which costs the customer really pays before sending")
        scope = DEFAULT_SEA_SCOPE
    return scope, {"incoterm": code, "supported": code in SEA_INCOTERM_SCOPE, "includes": sorted(scope)}


def _sea_ports(book: RateBook, req: PricingInput, dest: str) -> tuple[str, str, str | None]:
    """Resolve port of loading and discharge; returns (pol, pod, note)."""
    pol = book.port_code(req.port_of_loading) or book.port_code(req.origin_city)
    if pol is None:
        raise _no_rate(f"no sea rates from {req.port_of_loading or req.origin_city}")
    if req.port_of_discharge:
        pod = book.port_code(req.port_of_discharge)
        if pod is None:
            raise _no_rate(f"no sea rates to port {req.port_of_discharge}")
        return pol, pod, None
    country = book.country(dest, req.destination_country)
    if country == "IT":
        return pol, config.DEFAULT_POD_ITALY, "port of discharge not stated: Genoa for Italy"
    options = []
    for code in config.DEFAULT_POD_CANDIDATES:
        if code not in book.ports:
            continue
        dist = book.distance(book.ports[code], dest)
        if dist:
            options.append((dist[0], code))
    if not options:
        raise _no_rate(f"no road distance from Rotterdam or Hamburg to {dest}")
    km, pod = min(options)
    listing = ", ".join(f"{book.ports[c]} {k} km" for k, c in sorted(options))
    return pol, pod, f"port of discharge not stated: shorter haul chosen ({listing})"


def _sea_lane(rows: list[dict], expired_rows: list[dict], pol: str, pod: str, on: date, what: str):
    lane = [r for r in rows if r["port_of_loading"] == pol and r["port_of_discharge"] == pod]
    old = [r for r in expired_rows if r["port_of_loading"] == pol and r["port_of_discharge"] == pod]
    if not lane and not old:
        raise _no_rate(f"no {what} rate on file for {pol} → {pod}")
    valid = [r for r in lane if _valid_on(r, on)]
    if not valid:
        raise _expired(f"{what} rates for {pol} → {pod} not valid on {on}; never priced from an expired sheet")
    return valid


def _fcl(book: RateBook, req: PricingInput, on: date, ports: dict | None = None,
         scope: frozenset = DEFAULT_SEA_SCOPE) -> tuple[list[CostLine], str, list[str]]:
    dest = book.city(req.destination_city)
    if not dest:
        raise _missing("destination is required for FCL")
    if not req.containers:
        raise _missing("container type and count are required for FCL")
    containers = _containers(req)
    if req.weight_kg is not None:
        payload = sum(CONTAINER_MAX_PAYLOAD_KG[c.type] * c.count for c in containers)
        if D(req.weight_kg) > payload:
            _flag("OVERWEIGHT", f"gross weight {_fmt(D(req.weight_kg))} kg is more than "
                                + ", ".join(f"{c.count} × {c.type}" for c in containers)
                                + f" can carry ({_fmt(payload)} kg): more or other containers, or heavy haulage")
    pol, pod, note = _sea_ports(book, req, dest)
    valid = _sea_lane(book.fcl, book.fcl_expired, pol, pod, on, "FCL")
    for r in valid:  # a zero or broken row must not win "cheapest"
        for c in containers:
            _amount(r, f"usd_{c.type}", f"FCL rate {c.type} ({r.get('carrier')})")

    def ocean_usd(r):
        return sum(D(r[f"usd_{c.type}"]) * c.count for c in containers)

    row = min(valid, key=ocean_usd)
    if ports is not None:
        ports["port_of_loading"] = {"code": row["port_of_loading"], "name": row["pol_name"]}
        ports["port_of_discharge"] = {"code": row["port_of_discharge"], "name": row["pod_name"]}
    rate = _fx(book, on)
    origin = "origin" in scope
    port_city = book.port_name(pod)
    dist = book.distance(port_city, dest)
    if dist is None:
        raise _no_rate(f"no road distance for haulage {port_city} → {dest}")
    km, dist_row = dist
    _cite(dist_row)
    per_km, minimum = book.fee("HAULAGE_KM", on), book.fee("HAULAGE_MIN", on)
    per_km_eur = _amount(per_km, "amount", "haulage rate per km")
    min_eur = _amount(minimum, "amount", "haulage minimum", allow_zero=True)

    lines = []
    for c in containers:
        usd = D(row[f"usd_{c.type}"])
        unit = money(usd / rate)
        lines.append(_line(f"Ocean freight {c.type} {row['pol_name']} → {row['pod_name']} ({row['carrier']})",
                           unit * c.count, row,
                           f"USD {_fmt(usd)} / {rate}{_fx_text(book, on)} = EUR {unit} × {c.count}; "
                           f"cheapest of {len(valid)} valid carriers"))
        thc = "THC_20GP" if c.type == "20GP" else "THC_40"
        lines.append(_fee_line(book, thc, on, f"Destination THC {c.type}", c.count))
        by_km = money(km * per_km_eur)
        km_text = f"{km} km" + (" (destination is the port city)" if dist_row is None
                                else f", distance table row {dist_row['_row']}")
        if by_km >= min_eur:
            lines.append(_line(f"Haulage {port_city} → {dest} {c.type}", by_km * c.count, per_km,
                               f"{km_text} × EUR {per_km['amount']}/km = EUR {by_km} × {c.count}"))
        else:
            lines.append(_line(f"Haulage {port_city} → {dest} {c.type} (minimum)", min_eur * c.count,
                               minimum, f"minimum EUR {minimum['amount']} > {km_text} × EUR {per_km['amount']}/km "
                                        f"= EUR {by_km}; × {c.count}"))
        if origin:
            lines.append(_fee_line(book, "ORIGIN_EXW", on, f"Origin pick-up and export clearance {c.type}", c.count))
        if req.dangerous_goods:
            lines.append(_fee_line(book, "HAZ_SEA_FCL", on, f"Dangerous goods surcharge {c.type}", c.count))
    lines.append(_fee_line(book, "DOC", on, "Documentation fee"))
    lines.append(_fee_line(book, "CUSTOMS", on, "Import customs clearance"))
    if origin:
        lines.append(_fee_line(book, "ORIGIN_DOCS", on, "Origin documentation"))
    boxes = ", ".join(f"{c.count} × {c.type}" for c in containers)
    return lines, f"per container: {boxes}", [note] if note else []


_MINIMUM_IN_UNIT = re.compile(r"minimum\s+(?:eur\s*)?(\d+(?:\.\d+)?)", re.I)


def _cfs_minimum(row: dict) -> tuple[Decimal, str]:
    """The CFS minimum from the row (a minimum_eur column, or "..., minimum 75" in its unit), else the
    house constant CFS_MINIMUM_EUR."""
    if str(row.get("minimum_eur") or "").strip():
        return _amount(row, "minimum_eur", "CFS minimum", allow_zero=True), "rate sheet"
    m = _MINIMUM_IN_UNIT.search(str(row.get("unit") or ""))
    if m:
        return D(m.group(1)), "rate sheet"
    return CFS_MINIMUM_EUR, "house rule"


def _lcl(book: RateBook, req: PricingInput, on: date, ports: dict | None = None,
         scope: frozenset = DEFAULT_SEA_SCOPE) -> tuple[list[CostLine], str, list[str]]:
    dest = book.city(req.destination_city)
    if not dest:
        raise _missing("destination is required for LCL")
    if req.volume_cbm is None or req.weight_kg is None:
        raise _missing("volume and gross weight are required for LCL")
    pol, pod, note = _sea_ports(book, req, dest)
    cbm, tonnes = D(req.volume_cbm), D(req.weight_kg) / 1000
    valid = _sea_lane(book.lcl, [], pol, pod, on, "LCL")

    def wm_of(r):
        return max(_amount(r, "minimum_wm", "LCL minimum W/M", allow_zero=True), cbm, tonnes)

    for r in valid:  # a zero or broken row must not win "cheapest"
        _amount(r, "usd_per_wm", f"LCL rate ({r.get('consolidator')})")
    row = min(valid, key=lambda r: D(r["usd_per_wm"]) * wm_of(r))  # cheapest, as for FCL and FTL
    pol_name, port_city = book.port_name(pol), book.port_name(pod)
    if ports is not None:
        ports["port_of_loading"] = {"code": pol, "name": pol_name}
        ports["port_of_discharge"] = {"code": pod, "name": port_city}

    wm = wm_of(row)
    chargeable = (f"W/M {_fmt(wm)} = max(minimum {_fmt(D(row['minimum_wm']))}, "
                  f"{_fmt(cbm)} cbm, {_fmt(tonnes)} t)")
    rate = _fx(book, on)
    usd = D(row["usd_per_wm"]) * wm
    origin = "origin" in scope
    cheapest = f"; cheapest of {len(valid)} valid consolidators" if len(valid) > 1 else ""
    lines = [_line(f"Ocean freight LCL {pol_name} → {port_city} ({row['consolidator']})",
                   usd / rate, row, f"USD {row['usd_per_wm']}/W/M × {_fmt(wm)} = USD {money(usd)} / {rate}"
                                    f"{_fx_text(book, on)}{cheapest}")]

    cfs = book.fee("CFS", on)
    cfs_rate = _amount(cfs, "amount", "CFS rate", allow_zero=True)
    cfs_min, cfs_min_from = _cfs_minimum(cfs)
    by_wm = cfs_rate * wm
    lines.append(_line("Destination CFS handling", max(by_wm, cfs_min), cfs,
                       f"EUR {cfs['amount']}/W/M × {_fmt(wm)} = {money(by_wm)}, minimum EUR {_fmt(cfs_min)}"
                       + (" (house rule)" if cfs_min_from == "house rule" else "")))
    lines.append(_fee_line(book, "DOC", on, "Documentation fee"))
    lines.append(_fee_line(book, "CUSTOMS", on, "Import customs clearance"))
    if origin:
        lines.append(_fee_line(book, "ORIGIN_EXW_LCL", on, "Origin pick-up and export clearance"))
    if req.dangerous_goods:
        lines.append(_fee_line(book, "HAZ_SEA_LCL", on, "Dangerous goods surcharge (sea LCL)"))

    delivery, delivery_chargeable = _groupage(
        book, port_city, dest, None, req.destination_country, on, req.weight_kg, req.volume_cbm, None,
        req.dangerous_goods, req.tail_lift, req.private_address, prefix="Delivery: ",
        stackable=req.stackable, floor_area_m2=req.floor_area_m2)
    lines.extend(delivery)
    notes = [note] if note else []
    notes.append(f"delivery {port_city} → {dest} priced as road groupage ({delivery_chargeable})")
    return lines, chargeable, notes


# --- Entry point ---------------------------------------------------------------------

def price(req: PricingInput, book: RateBook | None = None) -> PricedDraft:
    """Price one request. Never raises for business reasons: refusals come back as flags."""
    book = book or default_book()
    service = req.service.lower()
    if service not in config.SERVICES:
        raise ValueError(f"unknown service {req.service!r}")
    on = max(req.pickup_date or req.quote_date, req.quote_date)
    draft = PricedDraft(service=service, status="priced", pricing_date=on)
    date_basis = "pick-up date" if service in ("groupage", "ftl") else "cargo-ready date"
    draft.notes.append(f"rates valid on {on} ({date_basis if req.pickup_date and on == req.pickup_date else 'quote date'})")

    run = _Run()
    token = _RUN.set(run)
    try:
        _check_inputs(req)
        if service == "groupage":
            origin, dest = book.city(req.origin_city), book.city(req.destination_city)
            if not origin or not dest:
                raise _missing("origin and destination are required for groupage")
            lines, draft.chargeable = _groupage(
                book, origin, dest, req.origin_country, req.destination_country, on, req.weight_kg,
                req.volume_cbm, req.loading_metres, req.dangerous_goods, req.tail_lift, req.private_address,
                stackable=req.stackable, floor_area_m2=req.floor_area_m2)
        elif service == "ftl":
            lines, draft.chargeable = _ftl(book, req, on)
        else:
            scope, draft.scope = _sea_scope(req)
            sea = _fcl if service == "fcl" else _lcl
            lines, draft.chargeable, notes = sea(book, req, on, draft.ports, scope)
            draft.notes.extend(notes)
        cost = sum((l.amount_eur for l in lines), D(0))
        if cost <= 0:
            raise _bad_rate(f"the cost lines add up to EUR {cost}: a quote is never made from a zero cost. "
                            "Check the rate sheet")
    except Refusal as r:
        draft.status = r.status
        draft.flags.append(Flag(r.flag, r.detail))
        draft.notes.extend(run.notes)
        return draft
    finally:
        _RUN.reset(token)

    draft.cost_lines = lines
    draft.cost_eur = cost
    draft.notes.extend(run.notes)
    draft.flags.extend(run.flags)
    draft.fx = run.fx
    draft.rate_rows = sorted([sheet, row] for sheet, row in run.cited)
    draft.rates_fingerprint = _fingerprint([[s, r, c] for (s, r), c in run.cited.items()])

    target, floor = config.TARGET_MARGIN[service], config.MARGIN_FLOOR[service]
    margin = target if req.margin is None else D(req.margin)
    if not D(0) <= margin < D(1):
        raise ValueError(f"margin must be in [0, 1): {margin}")
    draft.margin = margin
    draft.margin_rule = (f"target {_fmt(target * 100)}% for {service}" if req.margin is None
                         else f"set by rep to {_fmt(margin * 100)}% (target {_fmt(target * 100)}%, "
                              f"floor {_fmt(floor * 100)}%)")
    if margin < floor:
        draft.flags.append(Flag("BELOW_FLOOR", f"margin {_fmt(margin * 100)}% is below the "
                                               f"{_fmt(floor * 100)}% floor: needs senior approval"))
    draft.price_eur = price_for_margin(draft.cost_eur, margin, floor)
    if draft.price_eur != round_to_5(draft.cost_eur / (1 - margin)):
        draft.notes.append(f"price rounded up to EUR {draft.price_eur} so the margin after rounding "
                           f"({_fmt(effective_margin(draft.cost_eur, draft.price_eur) * 100)}%) stays at or above "
                           f"{_fmt(min(margin, floor) * 100)}%")
    if draft.price_eur > config.SENIOR_REVIEW_ABOVE_EUR:
        draft.flags.append(Flag("OVER_THRESHOLD", f"quote EUR {draft.price_eur} is above "
                                                  f"EUR {config.SENIOR_REVIEW_ABOVE_EUR:,}"))

    # Validity: the house period, but never past the end of any row the price depends on (road and sea).
    days = config.ROAD_VALIDITY_DAYS if service in ("groupage", "ftl") else config.SEA_VALIDITY_DAYS
    ends = [date.fromisoformat(l.valid_to) for l in lines]
    if draft.fx:
        ends.append(date.fromisoformat(draft.fx["valid_to"]))
    draft.valid_until = min([req.quote_date + timedelta(days=days), *ends])
    return draft
