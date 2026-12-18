"""Rule-based pricing (demo/pricing_rules.md for the demo data). No AI: these rules calculate every euro.

Every cost line cites the rate sheet, the row (spreadsheet row number, header = row 1) and the
valid dates it came from. For sheets written by the workbook import (quote_desk/rate_sheet_import.py)
the citation is the workbook's sheet and Excel row, kept in the source_* columns. Files are found by
name pattern (see REQUIRED_SHEETS and OPTIONAL_SHEETS). Money is Decimal, each cost line rounded to the cent (half up), the
price rounded to the nearest EUR 5 (half up).

Rates must be valid on the pricing date: the pick-up or cargo-ready date, or the quote date if
that is later. A lane that exists only in rates not valid on that date is refused as
`expired_rate`; a lane not on file at all is `no_rate`. Both go to senior review. Sheets whose
file name contains EXPIRED are loaded only to recognise lanes, never to price.
"""
from __future__ import annotations

import csv
from dataclasses import asdict, dataclass, field, is_dataclass
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

from quote_desk import config

D = Decimal
CENT = D("0.01")


def money(x: Decimal) -> Decimal:
    return x.quantize(CENT, rounding=ROUND_HALF_UP)


def round_to_5(x: Decimal) -> Decimal:
    step = config.ROUND_TO_EUR
    return (x / step).quantize(D(1), rounding=ROUND_HALF_UP) * step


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
    code: str  # NO_RATE, EXPIRED_RATE, OVER_THRESHOLD, BELOW_FLOOR, MISSING_INPUT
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
    if isinstance(obj, list):
        return [_jsonable(v) for v in obj]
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
        for row in self.surcharges:
            if row["code"] == code and _valid_on(row, on):
                return row
        raise _expired(f"no {code} surcharge valid on {on}")

    def road_fuel(self, on: date) -> dict:
        for row in self.surcharges:
            if row["applies_to"] == "road" and row["unit"].startswith("percent") and _valid_on(row, on):
                return row
        raise _expired(f"no road fuel surcharge valid on {on} (pick-up month not on file)")

    @property
    def eurusd(self) -> tuple[Decimal, dict]:
        row = next((r for r in self.surcharges if r["code"] == "EURUSD"), None)
        if row is None:
            raise _no_rate("no EURUSD row in the surcharges sheet: sea rates cannot be converted")
        return D(row["amount"]), row

    def port_name(self, code: str) -> str:
        """Port city name for a LOCODE (from the FCL sheets). Without it a sea lane cannot be priced."""
        name = self.ports.get(code)
        if not name:
            raise _no_rate(f"port {code} is not in any FCL rate sheet, so its name and haulage are unknown")
        return name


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
    return CostLine(label, money(amount), row["_sheet"], row["_row"], row["valid_from"], row["valid_to"], basis)


def _fee_line(book: RateBook, code: str, on: date, label: str, times: int = 1) -> CostLine:
    row = book.fee(code, on)
    amount = D(row["amount"])
    if row["unit"].startswith("USD"):
        rate, fx = book.eurusd
        unit_eur = money(amount / rate)
        basis = f"USD {amount} / {rate} USD per EUR = EUR {unit_eur}"
    else:
        unit_eur = amount
        basis = f"EUR {amount}"
    if times != 1:
        basis += f" × {times}"
    return _line(label, unit_eur * times, row, basis)


def _fmt(x: Decimal) -> str:
    return f"{x.normalize():f}"


# --- Road --------------------------------------------------------------------------

def _groupage(book: RateBook, origin: str, dest: str, origin_country: str | None,
              dest_country: str | None, on: date, weight_kg, volume_cbm, loading_metres,
              dg: bool, tail_lift: bool, private: bool, prefix: str = "") -> tuple[list[CostLine], str]:
    if weight_kg is None:
        raise _missing("gross weight is required for groupage")
    oc = book.country(origin, origin_country)
    dc = book.country(dest, dest_country)
    if not book.groupage:
        raise _no_rate("the groupage tariff has no rows")
    network = set(book.groupage[0]["network_countries"].split())
    outside = [f"{c or '?'} ({city})" for c, city in ((oc, origin), (dc, dest)) if c not in network]
    if outside:
        raise _no_rate(f"groupage network does not cover {', '.join(outside)}")

    dist = book.distance(origin, dest)
    if dist is None:
        raise _no_rate(f"no road distance on file for {origin} → {dest}")
    km, dist_row = dist

    band_rows = [r for r in book.groupage if _in_band(km, r["distance_band_km"])]
    valid = [r for r in band_rows if _valid_on(r, on)]
    if not valid:
        raise _expired(f"groupage tariff not valid on {on}")
    row = valid[0]

    weight = D(weight_kg)
    by_volume = D(volume_cbm or 0) * config.GROUPAGE_KG_PER_CBM
    by_ldm = D(loading_metres or 0) * config.GROUPAGE_KG_PER_LDM
    chargeable = max(weight, by_volume, by_ldm)
    chargeable_text = (
        f"chargeable {_fmt(chargeable)} kg = max(actual {_fmt(weight)} kg, "
        f"{_fmt(D(volume_cbm or 0))} cbm × {config.GROUPAGE_KG_PER_CBM} = {_fmt(by_volume)} kg, "
        f"{_fmt(D(loading_metres or 0))} ldm × {config.GROUPAGE_KG_PER_LDM:,} = {_fmt(by_ldm)} kg)"
    )
    column = next((col for limit, col in config.GROUPAGE_WEIGHT_COLUMNS if chargeable <= limit), None)
    if column is None:
        raise _no_rate(f"chargeable weight {_fmt(chargeable)} kg is above the groupage tariff's 10,000 kg")

    rate = D(row[column])
    minimum = D(row["minimum_charge_eur"])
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
    pct = D(row["amount"])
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
    row = min(valid, key=lambda r: D(r["rate_eur_excl_fuel"]))
    others = len(valid) - 1
    freight = _line(f"FTL freight {origin} → {dest} ({row['carrier']})", D(row["rate_eur_excl_fuel"]), row,
                    f"lane {row['lane_id']}, cheapest of {len(valid)} valid carrier{'s' if others else ''}")
    lines = [freight, _fuel_line(book, freight, on)]
    if req.dangerous_goods:
        lines.append(_fee_line(book, "ADR_FTL", on, "Dangerous goods surcharge (full truck)"))
    return lines, "full truck"


# --- Sea ---------------------------------------------------------------------------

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


def _fcl(book: RateBook, req: PricingInput, on: date, ports: dict | None = None) -> tuple[list[CostLine], str, list[str]]:
    dest = book.city(req.destination_city)
    if not dest:
        raise _missing("destination is required for FCL")
    if not req.containers:
        raise _missing("container type and count are required for FCL")
    for c in req.containers:
        if c.type not in config.CONTAINER_TYPES or c.count < 1:
            raise _missing(f"unknown container {c.count} × {c.type}")
    pol, pod, note = _sea_ports(book, req, dest)
    valid = _sea_lane(book.fcl, book.fcl_expired, pol, pod, on, "FCL")

    def ocean_usd(r):
        return sum(D(r[f"usd_{c.type}"]) * c.count for c in req.containers)

    row = min(valid, key=ocean_usd)
    if ports is not None:
        ports["port_of_loading"] = {"code": row["port_of_loading"], "name": row["pol_name"]}
        ports["port_of_discharge"] = {"code": row["port_of_discharge"], "name": row["pod_name"]}
    rate, _ = book.eurusd
    exw = (req.incoterm or "").upper() in {"EXW", "FCA"}
    port_city = book.port_name(pod)
    dist = book.distance(port_city, dest)
    if dist is None:
        raise _no_rate(f"no road distance for haulage {port_city} → {dest}")
    km, dist_row = dist
    per_km, minimum = book.fee("HAULAGE_KM", on), book.fee("HAULAGE_MIN", on)

    lines = []
    for c in req.containers:
        usd = D(row[f"usd_{c.type}"])
        unit = money(usd / rate)
        lines.append(_line(f"Ocean freight {c.type} {row['pol_name']} → {row['pod_name']} ({row['carrier']})",
                           unit * c.count, row,
                           f"USD {_fmt(usd)} / {rate} = EUR {unit} × {c.count}; cheapest of {len(valid)} valid carriers"))
        thc = "THC_20GP" if c.type == "20GP" else "THC_40"
        lines.append(_fee_line(book, thc, on, f"Destination THC {c.type}", c.count))
        by_km = money(km * D(per_km["amount"]))
        km_text = f"{km} km" + (" (destination is the port city)" if dist_row is None
                                else f", distance table row {dist_row['_row']}")
        if by_km >= D(minimum["amount"]):
            lines.append(_line(f"Haulage {port_city} → {dest} {c.type}", by_km * c.count, per_km,
                               f"{km_text} × EUR {per_km['amount']}/km = EUR {by_km} × {c.count}"))
        else:
            lines.append(_line(f"Haulage {port_city} → {dest} {c.type} (minimum)", D(minimum["amount"]) * c.count,
                               minimum, f"minimum EUR {minimum['amount']} > {km_text} × EUR {per_km['amount']}/km "
                                        f"= EUR {by_km}; × {c.count}"))
        if exw:
            lines.append(_fee_line(book, "ORIGIN_EXW", on, f"Origin pick-up and export clearance {c.type}", c.count))
        if req.dangerous_goods:
            lines.append(_fee_line(book, "HAZ_SEA_FCL", on, f"Dangerous goods surcharge {c.type}", c.count))
    lines.append(_fee_line(book, "DOC", on, "Documentation fee"))
    lines.append(_fee_line(book, "CUSTOMS", on, "Import customs clearance"))
    if exw:
        lines.append(_fee_line(book, "ORIGIN_DOCS", on, "Origin documentation"))
    boxes = ", ".join(f"{c.count} × {c.type}" for c in req.containers)
    return lines, f"per container: {boxes}", [note] if note else []


def _lcl(book: RateBook, req: PricingInput, on: date, ports: dict | None = None) -> tuple[list[CostLine], str, list[str]]:
    dest = book.city(req.destination_city)
    if not dest:
        raise _missing("destination is required for LCL")
    if req.volume_cbm is None or req.weight_kg is None:
        raise _missing("volume and gross weight are required for LCL")
    pol, pod, note = _sea_ports(book, req, dest)
    row = _sea_lane(book.lcl, [], pol, pod, on, "LCL")[0]
    pol_name, port_city = book.port_name(pol), book.port_name(pod)
    if ports is not None:
        ports["port_of_loading"] = {"code": pol, "name": pol_name}
        ports["port_of_discharge"] = {"code": pod, "name": port_city}

    cbm, tonnes = D(req.volume_cbm), D(req.weight_kg) / 1000
    wm = max(D(row["minimum_wm"]), cbm, tonnes)
    chargeable = (f"W/M {_fmt(wm)} = max(minimum {_fmt(D(row['minimum_wm']))}, "
                  f"{_fmt(cbm)} cbm, {_fmt(tonnes)} t)")
    rate, _ = book.eurusd
    usd = D(row["usd_per_wm"]) * wm
    exw = (req.incoterm or "").upper() in {"EXW", "FCA"}
    lines = [_line(f"Ocean freight LCL {pol_name} → {port_city} ({row['consolidator']})",
                   usd / rate, row, f"USD {row['usd_per_wm']}/W/M × {_fmt(wm)} = USD {money(usd)} / {rate}")]

    cfs = book.fee("CFS", on)
    by_wm = D(cfs["amount"]) * wm
    lines.append(_line("Destination CFS handling", max(by_wm, D(75)), cfs,
                       f"EUR {cfs['amount']}/W/M × {_fmt(wm)} = {money(by_wm)}, minimum EUR 75"))
    lines.append(_fee_line(book, "DOC", on, "Documentation fee"))
    lines.append(_fee_line(book, "CUSTOMS", on, "Import customs clearance"))
    if exw:
        lines.append(_fee_line(book, "ORIGIN_EXW_LCL", on, "Origin pick-up and export clearance"))
    if req.dangerous_goods:
        lines.append(_fee_line(book, "HAZ_SEA_LCL", on, "Dangerous goods surcharge (sea LCL)"))

    delivery, delivery_chargeable = _groupage(
        book, port_city, dest, None, req.destination_country, on, req.weight_kg, req.volume_cbm, None,
        req.dangerous_goods, req.tail_lift, req.private_address, prefix="Delivery: ")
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

    try:
        if service == "groupage":
            origin, dest = book.city(req.origin_city), book.city(req.destination_city)
            if not origin or not dest:
                raise _missing("origin and destination are required for groupage")
            lines, draft.chargeable = _groupage(
                book, origin, dest, req.origin_country, req.destination_country, on, req.weight_kg,
                req.volume_cbm, req.loading_metres, req.dangerous_goods, req.tail_lift, req.private_address)
        elif service == "ftl":
            lines, draft.chargeable = _ftl(book, req, on)
        elif service == "fcl":
            lines, draft.chargeable, notes = _fcl(book, req, on, draft.ports)
            draft.notes.extend(notes)
        else:
            lines, draft.chargeable, notes = _lcl(book, req, on, draft.ports)
            draft.notes.extend(notes)
    except Refusal as r:
        draft.status = r.status
        draft.flags.append(Flag(r.flag, r.detail))
        return draft

    draft.cost_lines = lines
    draft.cost_eur = sum((l.amount_eur for l in lines), D(0))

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
    draft.price_eur = round_to_5(draft.cost_eur / (1 - margin))
    if draft.price_eur > config.SENIOR_REVIEW_ABOVE_EUR:
        draft.flags.append(Flag("OVER_THRESHOLD", f"quote EUR {draft.price_eur} is above "
                                                  f"EUR {config.SENIOR_REVIEW_ABOVE_EUR:,}"))

    if service in ("groupage", "ftl"):
        draft.valid_until = req.quote_date + timedelta(days=config.ROAD_VALIDITY_DAYS)
    else:
        sheet_end = min(date.fromisoformat(l.valid_to) for l in lines)
        draft.valid_until = min(req.quote_date + timedelta(days=config.SEA_VALIDITY_DAYS), sheet_end)
    return draft
