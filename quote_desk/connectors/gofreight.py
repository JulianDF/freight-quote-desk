"""GoFreight TMS output: records an approved ocean quote as a GoFreight quotation.

Written against GoFreight's public OpenAPI document (https://api.gofreight.com/bundle-prod.yaml,
retrieved 2026-12-18) and tested against a local mock built from it. Not run against GoFreight.

Endpoint: POST /api/v1/quotations, API key in the X-GATEWAY-TOKEN header. The documented
`transportation_mode` enum has only OI (ocean import) and OE (ocean export), so this connector takes
FCL and LCL quotes only. Other services return a skipped result (RecordResult.skipped), which the
registry hands to the generic webhook or file export when one is configured.

Lookups used (all documented GET endpoints): GET /api/v1/users/username/{username} (quoting user and
its default office), GET /api/v1/currency-codes (currency id for the ISO code), GET
/api/v1/trade-partners?name=... (customer by exact name). Port codes are UN/LOCODEs taken from the
quote or from a mapping file; GoFreight has no documented search of locations by name.

Variables: GOFREIGHT_API_TOKEN, GOFREIGHT_BASE_URL, GOFREIGHT_OFFICE_REF, GOFREIGHT_QUOTED_BY_REF,
GOFREIGHT_QUOTED_BY_USERNAME, GOFREIGHT_TRANSPORTATION_MODE, GOFREIGHT_CURRENCY_REF,
GOFREIGHT_PACKAGE_UNIT_REF, GOFREIGHT_MAPPING_FILE. Details: docs/connectors.md, section "GoFreight".
"""
from __future__ import annotations

import json
import re
import time
from collections.abc import Callable, Mapping
from datetime import date, datetime, timezone
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote as quote_path

import httpx

from .base import ConnectorError, ConnectorNotConfigured, RecordResult, clean

PRODUCTION_URL = "https://api.core.gofreight.co"
STAGING_URL = "https://api-stage.core.gofreight.co"
TOKEN_HEADER = "X-GATEWAY-TOKEN"
QUOTATIONS_PATH = "/api/v1/quotations"
SUPPORTED_SERVICES = {"fcl": "FCL", "lcl": "LCL"}  # desk service -> documented ship_mode value
TRANSPORTATION_MODES = ("OI", "OE")
INCOTERMS = {"CFR", "CIF", "CIP", "CPT", "DAP", "DAT", "DDP", "DDU", "DPU", "EXW", "FAS", "FCA", "FOB", "LDP"}
QUOTATION_NO_MAX = 32
TEXT_MAX = 128  # charge group and charge item descriptions
MAX_RETRY_AFTER_SECONDS = 60
OCEAN_FREIGHT_PREFIX = "Ocean freight"  # label of the ocean freight cost lines (quote_desk/pricing.py)
_LOCODE = re.compile(r"^[A-Z]{2}[A-Z2-9]{3}$")
_DIGITS = re.compile(r"^[0-9]+$")
_CENT = Decimal("0.01")
_TOKEN_ECHO = re.compile(r"((?:x-gateway-token|authorization)\s*[:=]\s*\"?(?:bearer\s+)?)[^\s\",;]+", re.I)


class QuotationMaybeCreated(ConnectorError):
    """A POST to /quotations got no definite answer (read timeout, 5xx): GoFreight may or may not have
    created the quotation. It is never retried automatically (no idempotency key is documented); a
    person checks GoFreight for `quotation_no` before recording the quote again."""

    def __init__(self, message: str, quotation_no: str | None = None) -> None:
        super().__init__(message)
        self.quotation_no = quotation_no


class GoFreightTmsRecorder:
    """TmsRecorder for GoFreight. One instance caches the lookups and the quotations it created."""

    name = "gofreight"

    def __init__(self, token: str, *, base_url: str = PRODUCTION_URL, office_ref: str = "",
                 quoted_by_ref: str = "", quoted_by_username: str = "", transportation_mode: str = "OI",
                 currency_ref: str = "", package_unit_ref: str = "", mapping: Mapping | None = None,
                 http: httpx.Client | None = None, sleep: Callable[[float], None] = time.sleep,
                 max_attempts: int = 4, backoff_seconds: float = 1.0,
                 today: Callable[[], date] = lambda: datetime.now(timezone.utc).date()) -> None:
        if not token:
            raise ConnectorNotConfigured("GOFREIGHT_API_TOKEN must be set")
        if not (office_ref or quoted_by_username):
            raise ConnectorNotConfigured("GoFreight needs GOFREIGHT_OFFICE_REF, or GOFREIGHT_QUOTED_BY_USERNAME "
                                         "to take the user's default office")
        for var, value in (("GOFREIGHT_OFFICE_REF", office_ref), ("GOFREIGHT_QUOTED_BY_REF", quoted_by_ref),
                           ("GOFREIGHT_CURRENCY_REF", currency_ref)):
            if value and not _DIGITS.match(value):
                raise ConnectorNotConfigured(f"{var} must be digits (a GoFreight ref)")
        mode = (transportation_mode or "OI").upper()
        if mode not in TRANSPORTATION_MODES:
            raise ConnectorNotConfigured("GOFREIGHT_TRANSPORTATION_MODE must be OI or OE")
        if not base_url.startswith("https://"):
            raise ConnectorNotConfigured("GOFREIGHT_BASE_URL must be an https:// address")
        self.base_url = base_url.rstrip("/")
        self._token = token
        self.office_ref, self.quoted_by_ref, self.quoted_by_username = office_ref, quoted_by_ref, quoted_by_username
        self.transportation_mode, self.currency_ref, self.package_unit_ref = mode, currency_ref, package_unit_ref
        mapping = mapping or {}
        self.locations = {_key(k): str(v).strip().upper() for k, v in (mapping.get("locations") or {}).items()}
        self.customers = {_key(k): str(v).strip() for k, v in (mapping.get("customers") or {}).items()}
        self.http = http or httpx.Client(timeout=httpx.Timeout(20.0, connect=10.0))
        self._sleep, self.max_attempts, self.backoff, self._today = sleep, max_attempts, backoff_seconds, today
        self._currency_cache: dict[str, str] = {}
        self._user_loaded = False
        self._created: dict[str, str] = {}  # desk quote id -> GoFreight quotation ref (this process only)

    # --- TmsRecorder ------------------------------------------------------------------------------
    def supports(self, quote: Mapping) -> bool:
        return str(quote.get("service") or "").lower() in SUPPORTED_SERVICES

    def record_quote(self, quote: dict) -> RecordResult:
        qid = str(quote.get("quote_id") or "").strip()
        if not qid:
            raise ConnectorError("quote has no quote_id")
        if not self.supports(quote):
            return RecordResult(ok=True, skipped=True, detail=(
                f"not recorded in GoFreight: service {quote.get('service')!r} is not supported by this TMS "
                "connector (GoFreight's documented quotation API covers ocean import and export only; FCL and "
                "LCL are sent)"))
        if qid in self._created:
            ref = self._created[qid]
            return RecordResult(ok=True, reference=ref, duplicate=True,
                                detail=f"already recorded as GoFreight quotation ref {ref}")
        body, notes = self.build_body_and_notes(quote)
        resp = self._call("POST", QUOTATIONS_PATH, json=body, _quotation_no=body.get("quotation_no"))
        try:
            ref = str(resp.json()["ref"])
        except (ValueError, KeyError, TypeError) as exc:
            raise ConnectorError(f"GoFreight answered HTTP {resp.status_code} without a quotation ref") from exc
        self._created[qid] = ref
        number = body.get("quotation_no") or "assigned by GoFreight"
        return RecordResult(ok=True, reference=ref,
                            detail=f"GoFreight quotation ref {ref} (quotation no. {number})"
                                   + "".join(f"; NOTE: {n}" for n in notes))

    # --- request body ------------------------------------------------------------------------------
    def build_body(self, quote: Mapping) -> dict:
        """The CreateAQuotation request body for one approved quote (see docs/connectors.md)."""
        return self.build_body_and_notes(quote)[0]

    def build_body_and_notes(self, quote: Mapping) -> tuple[dict, list[str]]:
        """The request body and notes for the rep (for example: the customer could not be matched)."""
        notes: list[str] = []
        self._load_user()
        qid = str(quote["quote_id"])
        ship = quote.get("shipment") or {}
        currency = str(quote.get("currency") or "EUR").upper()
        currency_ref = self._currency(currency)
        approved = _as_date(quote.get("approved_at")) or self._today()
        valid_to = _as_date(quote.get("valid_until"))
        cost_total = _dec(quote.get("cost_eur"))
        price_total = _dec(quote.get("price_eur"))
        lines = [dict(line) for line in quote.get("cost_lines") or []]
        sells = _sell_split([_dec(line.get("amount_eur")) for line in lines], cost_total, price_total)

        freight = [(line, sell) for line, sell in zip(lines, sells)
                   if str(line.get("label") or "").startswith(OCEAN_FREIGHT_PREFIX)]
        others = [(line, sell) for line, sell in zip(lines, sells)
                  if not str(line.get("label") or "").startswith(OCEAN_FREIGHT_PREFIX)]

        origin, destination = quote.get("origin"), quote.get("destination")
        # ports as extracted; when the request did not state them, the ports the desk priced from
        pol = (self._locode(ship.get("port_of_loading")) or self._locode(origin)
               or self._priced_port(ship.get("priced_port_of_loading")))
        pod = self._locode(ship.get("port_of_discharge")) or self._priced_port(ship.get("priced_port_of_discharge"))
        receipt = self._locode(origin)
        delivery = self._locode(destination)
        item = {
            "port_of_loading_ref": pol,
            "port_of_discharge_ref": pod,
            "place_of_receipt_ref": receipt if receipt != pol else None,
            "place_of_delivery_ref": delivery if delivery != pod else None,
            "carrier_ref": None,
            "currency_ref": currency_ref,
            "price_data": [_price(sum((_dec(line.get("amount_eur")) for line, _ in freight), Decimal(0)),
                                  sum((sell for _, sell in freight), Decimal(0)))] if freight else [],
            "validity_date_from": approved.isoformat(),
            "validity_date_to": valid_to.isoformat() if valid_to else None,
            "transit_time": None,
            "estimated_arrival_date": None,
            "estimated_departure_date": None,
            "estimated_completion_date": None,
            "via_ref": None,
        }
        charge_items = [{
            "billing_code_ref": None,
            "description": _text(line.get("label") or "Charge"),
            "unit": "LPS",
            "currency_ref": currency_ref,
            "use_separate_rate": False,
            "all_price_data": _price(_dec(line.get("amount_eur")), sell),
            "remark": _line_source(line),
        } for line, sell in others]

        body: dict[str, Any] = {
            "office_ref": self.office_ref,
            "transportation_mode": self.transportation_mode,
            "quotation_date": approved.isoformat(),
            "ship_mode": SUPPORTED_SERVICES[str(quote["service"]).lower()],
            "description": _description(quote, ship),
            "is_valid": True,
            "validity_date_from": approved.isoformat(),
            "validity_date_to": valid_to.isoformat() if valid_to else None,
            "remark": _remark(quote, currency),
            "quoted_by_ref": self.quoted_by_ref or None,
            "items": [item],
            "charge_groups": [{"description": "Charges", "location_ref": None, "charge_items": charge_items}]
                             if charge_items else [],
        }
        if len(qid) <= QUOTATION_NO_MAX:
            body["quotation_no"] = qid
        incoterm = str(ship.get("incoterm") or "").strip().upper()
        if incoterm in INCOTERMS:
            body["incoterms"] = incoterm
        if ship.get("pieces") is not None:
            body["package"] = int(ship["pieces"])
            if self.package_unit_ref:
                body["package_unit_ref"] = self.package_unit_ref
        if ship.get("weight_kg") is not None:
            body["weight_kg"] = float(ship["weight_kg"])
        if ship.get("volume_cbm") is not None:
            body["measurement_cbm"] = float(ship["volume_cbm"])
        customer_ref, note = self._customer(quote.get("customer") or {})
        if customer_ref:
            body["customer_ref"] = customer_ref
        if note:
            notes.append(note)
        return body, notes

    # --- lookups -----------------------------------------------------------------------------------
    def _load_user(self) -> None:
        if self._user_loaded or not self.quoted_by_username:
            return
        resp = self._call("GET", f"/api/v1/users/username/{quote_path(self.quoted_by_username, safe='')}")
        try:
            data = resp.json()["data"]
            user_ref = str(data["ref"])
            default_office = (data.get("default_office") or {}).get("ref")
        except (ValueError, KeyError, TypeError) as exc:
            raise ConnectorError("GoFreight user lookup returned an unexpected body") from exc
        self.quoted_by_ref = self.quoted_by_ref or user_ref
        if not self.office_ref:
            if not default_office:
                raise ConnectorError("the GoFreight user has no default office; set GOFREIGHT_OFFICE_REF")
            self.office_ref = str(default_office)
        self._user_loaded = True

    def _currency(self, code: str) -> str:
        if self.currency_ref:
            return self.currency_ref
        if code not in self._currency_cache:
            resp = self._call("GET", "/api/v1/currency-codes", params={"office_ref": self.office_ref})
            try:
                rows = resp.json()["data"]
                match = [str(r["ref"]) for r in rows if str(r.get("name") or "").upper() == code]
            except (ValueError, KeyError, TypeError) as exc:
                raise ConnectorError("GoFreight currency lookup returned an unexpected body") from exc
            if not match:
                raise ConnectorError(f"currency {code} is not set up in GoFreight; set GOFREIGHT_CURRENCY_REF")
            self._currency_cache[code] = match[0]
        return self._currency_cache[code]

    def _customer(self, customer: Mapping) -> tuple[str | None, str]:
        """(customer ref or None, note for the rep when the quotation will carry no customer)."""
        email = str(customer.get("email") or "").strip().lower()
        if email:
            if _key(email) in self.customers:
                return self.customers[_key(email)], ""
            domain = "@" + email.rsplit("@", 1)[-1]
            if _key(domain) in self.customers:
                return self.customers[_key(domain)], ""
        name = str(customer.get("name") or "").strip()
        if not name:
            return None, "no customer name on the quote: the GoFreight quotation has no customer, set it there"
        resp = self._call("GET", "/api/v1/trade-partners",
                          params={"name": name, "type[]": "CS", "is_active": "true", "limit": "2"})
        try:
            rows = resp.json()["data"]
        except (ValueError, KeyError, TypeError) as exc:
            raise ConnectorError("GoFreight trade partner lookup returned an unexpected body") from exc
        if len(rows) == 1 and rows[0].get("ref"):
            return str(rows[0]["ref"]), ""
        what = "no active customer" if not rows else "more than one customer"
        return None, (f"{what} named {name!r} in GoFreight: the quotation was created without a customer; "
                      "set it in GoFreight or add the email to GOFREIGHT_MAPPING_FILE")

    def _priced_port(self, port: Any) -> str | None:
        """A port the pricing engine chose: {"code", "name"} from the rate sheet row (code is a UN/LOCODE)."""
        if not isinstance(port, Mapping):
            return None
        return self._locode(port.get("code")) or self._locode(port.get("name"))

    def _locode(self, value: Any) -> str | None:
        text = str(value or "").strip()
        if not text:
            return None
        if _LOCODE.match(text):  # already a UN/LOCODE, written in capitals as in a rate sheet
            return text
        return self.locations.get(_key(text))

    # --- HTTP ------------------------------------------------------------------------------------
    def _call(self, method: str, path: str, _quotation_no: str | None = None, **kw) -> httpx.Response:
        """One API call with retries. GET: 429, 5xx (honouring Retry-After) and connection failures.
        POST (create quotation): only 429 (the request was refused) and connect-level failures (it never
        reached GoFreight). A read timeout or any 5xx on a POST is not retried, because the quotation may
        already exist (no documented idempotency key): it raises QuotationMaybeCreated, carrying the
        quotation number to look for."""
        url = self.base_url + path
        headers = {TOKEN_HEADER: self._token, "Accept": "application/json"}
        last = ""
        for attempt in range(1, self.max_attempts + 1):
            wait = self.backoff * 2 ** (attempt - 1)
            try:
                resp = self.http.request(method, url, headers=headers, **kw)
            except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout) as exc:
                last = exc.__class__.__name__  # the request never reached GoFreight: safe to retry
            except httpx.TransportError as exc:
                if method == "POST":
                    raise _maybe_created(f"did not answer ({exc.__class__.__name__})", _quotation_no) from exc
                last = exc.__class__.__name__
            else:
                status = resp.status_code
                if 200 <= status < 300:
                    return resp
                if status == 401:
                    raise ConnectorError("GoFreight rejected the API token (HTTP 401)")
                if status == 403:
                    raise ConnectorError(f"GoFreight refused access to {path} (HTTP 403): {self._excerpt(resp)}")
                if method == "POST" and 500 <= status < 600:
                    raise _maybe_created(f"answered HTTP {status}", _quotation_no)
                if status != 429 and not 500 <= status < 600:
                    raise ConnectorError(f"GoFreight rejected {method} {path} with HTTP {status}: "
                                         f"{self._excerpt(resp)}")
                last = f"HTTP {status}"
                wait = _retry_after(resp, wait)
            if attempt < self.max_attempts:
                self._sleep(wait)
        raise ConnectorError(f"GoFreight {method} {path} failed after {self.max_attempts} attempts ({last})")

    def _excerpt(self, resp: httpx.Response) -> str:
        """Up to 500 characters of the error body, with the API token (and any echoed token header) removed."""
        text = (resp.text or "").strip().replace("\n", " ")[:500] or "(empty body)"
        if self._token:
            text = text.replace(self._token, "[token]")
        return _TOKEN_ECHO.sub(r"\1[token]", text)


def _maybe_created(what: str, quotation_no: str | None) -> QuotationMaybeCreated:
    where = f" Look for quotation no. {quotation_no!r} in GoFreight" if quotation_no else \
        " Look for the quote desk reference in the quotation remark in GoFreight"
    return QuotationMaybeCreated(f"GoFreight {what}; the quotation may have been created.{where} before "
                                 "recording this quote again.", quotation_no)


def from_env(env: Mapping[str, str]) -> GoFreightTmsRecorder | None:
    token = clean(env, "GOFREIGHT_API_TOKEN")
    if not token:
        return None
    mapping = load_mapping(clean(env, "GOFREIGHT_MAPPING_FILE"))
    return GoFreightTmsRecorder(
        token, base_url=clean(env, "GOFREIGHT_BASE_URL") or PRODUCTION_URL,
        office_ref=clean(env, "GOFREIGHT_OFFICE_REF"), quoted_by_ref=clean(env, "GOFREIGHT_QUOTED_BY_REF"),
        quoted_by_username=clean(env, "GOFREIGHT_QUOTED_BY_USERNAME"),
        transportation_mode=clean(env, "GOFREIGHT_TRANSPORTATION_MODE") or "OI",
        currency_ref=clean(env, "GOFREIGHT_CURRENCY_REF"), package_unit_ref=clean(env, "GOFREIGHT_PACKAGE_UNIT_REF"),
        mapping=mapping)


def load_mapping(path: str) -> dict:
    """The optional mapping file: {"locations": {name: UN/LOCODE}, "customers": {email or @domain: ref}}."""
    if not path:
        return {}
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ConnectorNotConfigured(f"GOFREIGHT_MAPPING_FILE could not be read as JSON: {exc}") from exc
    if not isinstance(data, dict) or not all(isinstance(data.get(k, {}), dict) for k in ("locations", "customers")):
        raise ConnectorNotConfigured('GOFREIGHT_MAPPING_FILE must hold {"locations": {...}, "customers": {...}}')
    for code in (data.get("locations") or {}).values():
        if not _LOCODE.match(str(code).strip().upper()):
            raise ConnectorNotConfigured(f"GOFREIGHT_MAPPING_FILE: {code!r} is not a UN/LOCODE")
    return data


# --- helpers ---------------------------------------------------------------------------------------
def _key(text: Any) -> str:
    return " ".join(str(text).strip().lower().split())


def _dec(value: Any) -> Decimal:
    try:
        return Decimal(str(value)) if value not in (None, "") else Decimal(0)
    except InvalidOperation as exc:
        raise ConnectorError(f"not a number: {value!r}") from exc


def _money(value: Decimal) -> str:
    return str(value.quantize(_CENT, rounding=ROUND_HALF_UP))


def _price(cost: Decimal, sell: Decimal) -> dict:
    """GoFreight price data for one lump sum: quantity 1, rate = sell amount, cost = buy amount."""
    return {"quantity": "1", "rate": _money(sell), "cost": _money(cost)}


def _sell_split(costs: list[Decimal], cost_total: Decimal, price_total: Decimal) -> list[Decimal]:
    """Spread the approved price over the cost lines in proportion to cost, in cents, so the sell
    amounts add up to the approved price exactly (the last line takes the rounding)."""
    if not costs:
        return []
    base = sum(costs, Decimal(0)) or cost_total
    if base == 0:
        return [price_total] + [Decimal(0)] * (len(costs) - 1)
    sells = [(c * price_total / base).quantize(_CENT, rounding=ROUND_HALF_UP) for c in costs[:-1]]
    return sells + [price_total.quantize(_CENT, rounding=ROUND_HALF_UP) - sum(sells, Decimal(0))]


def _as_date(value: Any) -> date | None:
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc).date() if value.tzinfo else value.date()
    if isinstance(value, date):
        return value
    text = str(value).strip()
    try:
        if len(text) == 10:
            return date.fromisoformat(text)
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        return parsed.astimezone(timezone.utc).date() if parsed.tzinfo else parsed.date()
    except ValueError:
        return None


def _text(value: Any, limit: int = TEXT_MAX) -> str:
    text = " ".join(str(value).split()) or "-"
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _description(quote: Mapping, ship: Mapping) -> str:
    service = SUPPORTED_SERVICES[str(quote["service"]).lower()]
    boxes = ", ".join(f"{c.get('count')} x {c.get('type')}" for c in ship.get("containers") or [] if c)
    route = f"{quote.get('origin') or '?'} to {quote.get('destination') or '?'}"
    return f"Ocean {service} {route}" + (f" ({boxes})" if boxes else "")


def _remark(quote: Mapping, currency: str) -> str:
    cust = quote.get("customer") or {}
    who = " ".join(p for p in (str(cust.get("name") or "").strip(),
                               f"<{cust['email']}>" if cust.get("email") else "") if p)
    parts = [f"Quote desk reference {quote.get('quote_id')}",
             f"customer {who}" if who else "",
             f"sell {currency} {_money(_dec(quote.get('price_eur')))}, cost {currency} "
             f"{_money(_dec(quote.get('cost_eur')))}, margin {quote.get('margin')}",
             f"approved by {quote.get('approved_by')} at {quote.get('approved_at')}" if quote.get("approved_by") else ""]
    return "; ".join(p for p in parts if p)


def _line_source(line: Mapping) -> str:
    src = f"rate sheet {line.get('sheet')} row {line.get('row')}" if line.get("sheet") else ""
    valid = f"valid {line.get('valid_from')} to {line.get('valid_to')}" if line.get("valid_to") else ""
    return "; ".join(p for p in (src, valid, str(line.get("basis") or "")) if p) or ""


def _retry_after(resp: httpx.Response, default: float) -> float:
    header = resp.headers.get("Retry-After")
    if header is None:
        return min(default, MAX_RETRY_AFTER_SECONDS)
    try:
        return max(0.0, min(float(header), MAX_RETRY_AFTER_SECONDS))
    except ValueError:
        pass
    try:
        when = parsedate_to_datetime(header)
        return max(0.0, min((when - datetime.now(timezone.utc)).total_seconds(), MAX_RETRY_AFTER_SECONDS))
    except (TypeError, ValueError):
        return min(default, MAX_RETRY_AFTER_SECONDS)
