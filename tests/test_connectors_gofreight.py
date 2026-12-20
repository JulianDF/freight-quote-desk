"""GoFreight TMS connector, against a local mock built from GoFreight's public OpenAPI document.

Every quotation body the connector sends is validated against the request schema in
tests/connectors/gofreight_openapi_excerpt.yaml (an excerpt of https://api.gofreight.com/bundle-prod.yaml).
"""
from __future__ import annotations

import copy
import json
import re
from datetime import date
from decimal import Decimal
from pathlib import Path

import httpx
import jsonschema
import pytest
import yaml
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text

from quote_desk import config
from quote_desk.app.integrations import select_connectors
from quote_desk.app.main import create_app
from quote_desk.connectors import ConnectorError, ConnectorNotConfigured, build_connectors
from quote_desk.connectors.gofreight import (PRODUCTION_URL, TOKEN_HEADER, GoFreightTmsRecorder, QuotationMaybeCreated, from_env,
                                             load_mapping)
from quote_desk.connectors.registry import FallbackTmsRecorder, build_tms
from quote_desk.connectors.simulated import SimulatedTms
from quote_desk.connectors.tms_generic import CompositeTmsRecorder, FileExportRecorder, WebhookTmsRecorder
from quote_desk.providers.fake import FakeProvider
from tests.test_app_support import (EXTRACTION, LIVE_PASSWORD, MESSAGE, RecordingSender, act, csrf, live_env,
                                    login, restore_data_dir)  # noqa: F401 (autouse fixture)

EXCERPT = Path(__file__).parent / "connectors" / "gofreight_openapi_excerpt.yaml"
SPEC = yaml.safe_load(EXCERPT.read_text(encoding="utf-8"))
TOKEN = "gf-test-token-0123456789"
BASE = "https://gofreight.mock.test"
FAKE = config.LLMSettings("fake", "fake-model", None, None)


# --- OpenAPI 3.0 schema to JSON Schema -------------------------------------------------------------
def _to_json_schema(node):
    """nullable -> type/enum with null; `pattern` dropped (the document uses it for placeholders such as
    YYYY-MM-DD, checked by `format` instead); objects with properties reject undocumented keys."""
    if isinstance(node, list):
        return [_to_json_schema(n) for n in node]
    if not isinstance(node, dict):
        return node
    out = {k: _to_json_schema(v) for k, v in node.items() if k not in ("pattern", "example", "examples",
                                                                        "nullable", "description")}
    if "properties" in node:
        out["properties"] = {k: _to_json_schema(v) for k, v in node["properties"].items()}
        if node.get("type") == "object":
            out["additionalProperties"] = False
    if node.get("nullable"):
        if "type" in out:
            out["type"] = [out["type"], "null"]
        if "enum" in out:
            out["enum"] = [*out["enum"], None]
    return out


CHECKER = jsonschema.FormatChecker()


@CHECKER.checks("digits")
def _digits(value):
    return not isinstance(value, str) or bool(re.fullmatch(r"[0-9]+", value))


@CHECKER.checks("number")
def _number(value):
    return not isinstance(value, str) or bool(re.fullmatch(r"-?[0-9]+(\.[0-9]+)?", value))


@CHECKER.checks("date")
def _date(value):
    if not isinstance(value, str):
        return True
    date.fromisoformat(value)
    return bool(re.fullmatch(r"\d{4}-\d{2}-\d{2}", value))


@CHECKER.checks("date-time")
def _date_time(value):
    return not isinstance(value, str) or bool(re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}", value))


CREATE_SCHEMA = _to_json_schema(
    SPEC["paths"]["/api/v1/quotations"]["post"]["requestBody"]["content"]["application/json"]["schema"])
VALIDATOR = jsonschema.Draft7Validator(CREATE_SCHEMA, format_checker=CHECKER)


def assert_valid(body: dict) -> None:
    errors = sorted(VALIDATOR.iter_errors(body), key=lambda e: list(e.path))
    assert not errors, "; ".join(f"{list(e.path)}: {e.message}" for e in errors)


def test_the_excerpt_is_the_documented_api():
    assert {s["url"] for s in SPEC["servers"]} == {PRODUCTION_URL, "https://api-stage.core.gofreight.co"}
    scheme = SPEC["components"]["securitySchemes"]["apiKeyAuth"]
    assert (scheme["type"], scheme["in"], scheme["name"]) == ("apiKey", "header", TOKEN_HEADER)
    props = SPEC["paths"]["/api/v1/quotations"]["post"]["requestBody"]["content"]["application/json"]["schema"]
    assert props["properties"]["transportation_mode"]["enum"] == ["OI", "OE"]
    assert SPEC["info"]["license"]["name"] == "Apache 2.0"


def test_the_validator_catches_a_wrong_body():
    errors = list(VALIDATOR.iter_errors({"office_ref": "x1", "transportation_mode": "AIR", "invented": 1}))
    messages = " ".join(e.message for e in errors)
    assert "'quotation_date' is a required property" in messages and "'AIR' is not one of" in messages
    assert "'x1' is not a 'digits'" in messages and "Additional properties" in messages


# --- mock GoFreight ----------------------------------------------------------------------------------
class MockGoFreight:
    """Answers the four documented operations the connector uses; records every request."""

    def __init__(self, *, quotation_responses=None, partners=None):
        self.requests: list[httpx.Request] = []
        self.quotation_responses = list(quotation_responses or [])
        self.partners = [{"ref": "TP-00042", "name": "Pat Example"}] if partners is None else partners
        self.bodies: list[dict] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.headers.get(TOKEN_HEADER) != TOKEN:
            return httpx.Response(401, headers={"WWW-Authenticate": "apiKey"})
        path = request.url.path
        if request.method == "GET" and path.startswith("/api/v1/users/username/"):
            return httpx.Response(200, json={"data": {"ref": "7", "username": path.rsplit("/", 1)[-1],
                                                      "default_office": {"ref": "3", "uri": "/offices/3"}}})
        if request.method == "GET" and path == "/api/v1/currency-codes":
            return httpx.Response(200, json={"data": [
                {"ref": "1", "name": "USD", "symbol": "$", "decimal_places": 2},
                {"ref": "2", "name": "EUR", "symbol": "€", "decimal_places": 2}]})
        if request.method == "GET" and path == "/api/v1/trade-partners":
            rows = [p for p in self.partners if p["name"] == request.url.params.get("name")]
            return httpx.Response(200, json={"meta": {"total": len(rows), "current_page": 1, "total_pages": 1},
                                             "data": rows})
        if request.method == "POST" and path == "/api/v1/quotations":
            body = json.loads(request.content)
            assert_valid(body)  # every body sent must match the documented schema
            self.bodies.append(body)
            if self.quotation_responses:
                item = self.quotation_responses.pop(0)
                if isinstance(item, Exception):
                    raise item
                return item
            return httpx.Response(201, json={"ref": str(100 + len(self.bodies))})
        return httpx.Response(404)

    def calls(self, method: str, path: str) -> list[httpx.Request]:
        return [r for r in self.requests if r.method == method and r.url.path == path]


def make(mock: MockGoFreight, **kw) -> tuple[GoFreightTmsRecorder, list[float]]:
    sleeps: list[float] = []
    opts = {"office_ref": "1", **kw}
    rec = GoFreightTmsRecorder(TOKEN, base_url=BASE, http=httpx.Client(transport=httpx.MockTransport(mock)),
                               sleep=sleeps.append, **opts)
    return rec, sleeps


FCL = {
    "quote_id": "Q-E0101", "request_id": "E0101", "customer": {"name": "Pat Example", "email": "pat@customer.test"},
    "service": "fcl", "origin": "Shanghai", "destination": "Milan", "pickup_date": "2026-09-15", "currency": "EUR",
    "cost_eur": "4200.00", "price_eur": "4719.10", "margin": "0.11", "valid_until": "2026-09-30",
    "approved_by": "admin", "approved_at": "2026-09-08T09:30:00+00:00", "accept_url": "https://desk.test/accept/x",
    "cost_lines": [
        {"label": "Ocean freight 40HC Shanghai → Genoa (Oriental Star Line)", "amount_eur": "3300.00",
         "sheet": "sea_fcl_rates_2026-09.csv", "row": 7, "valid_from": "2026-09-01", "valid_to": "2026-09-30",
         "basis": "USD 3600 / 1.0909"},
        {"label": "Destination THC 40HC", "amount_eur": "290.00", "sheet": "surcharges_and_fees.csv", "row": 4,
         "valid_from": "2026-01-01", "valid_to": "2026-12-31", "basis": ""},
        {"label": "Haulage Genoa → Milan 40HC", "amount_eur": "540.00", "sheet": "surcharges_and_fees.csv",
         "row": 9, "valid_from": "2026-01-01", "valid_to": "2026-12-31", "basis": "150 km × EUR 3.60/km"},
        {"label": "Documentation fee", "amount_eur": "70.00", "sheet": "surcharges_and_fees.csv", "row": 2,
         "valid_from": "2026-01-01", "valid_to": "2026-12-31", "basis": ""}],
    "shipment": {"port_of_loading": "CNSHA", "port_of_discharge": "ITGOA", "incoterm": "FOB", "pieces": 20,
                 "weight_kg": 12000.0, "volume_cbm": 58.5, "containers": [{"type": "40HC", "count": 1}]},
}
LCL = {**FCL, "quote_id": "Q-E0102", "service": "lcl", "origin": "Shanghai", "destination": "Hamburg",
       "cost_eur": "905.00", "price_eur": "1064.71", "margin": "0.15",
       "cost_lines": [{"label": "Ocean freight LCL Shanghai → Hamburg (Eurasia Consol Services)",
                       "amount_eur": "700.00", "sheet": "sea_lcl_rates_2026-09.csv", "row": 3,
                       "valid_from": "2026-09-01", "valid_to": "2026-09-30", "basis": "W/M 3"},
                      {"label": "Destination CFS handling", "amount_eur": "135.00", "sheet": "fees.csv", "row": 5,
                       "valid_from": "2026-01-01", "valid_to": "2026-12-31", "basis": ""},
                      {"label": "Documentation fee", "amount_eur": "70.00", "sheet": "fees.csv", "row": 2,
                       "valid_from": "2026-01-01", "valid_to": "2026-12-31", "basis": ""}],
       "shipment": {"port_of_loading": "Shanghai", "port_of_discharge": "Hamburg", "incoterm": None,
                    "pieces": None, "weight_kg": 2100, "volume_cbm": 3.0, "containers": []}}
GROUPAGE = {**FCL, "quote_id": "Q-E0103", "service": "groupage", "origin": "Hamburg", "destination": "Milan"}


def _sum(values) -> Decimal:
    return sum((Decimal(v) for v in values), Decimal(0))


# --- mapping -----------------------------------------------------------------------------------------
def test_fcl_quote_becomes_a_documented_quotation():
    mock = MockGoFreight()
    rec, _ = make(mock)
    res = rec.record_quote(copy.deepcopy(FCL))
    assert res.ok and res.reference == "101" and not res.skipped and not res.duplicate
    assert "quotation no. Q-E0101" in res.detail
    (post,) = mock.calls("POST", "/api/v1/quotations")
    assert str(post.url) == f"{BASE}/api/v1/quotations" and post.headers[TOKEN_HEADER] == TOKEN
    assert post.headers["content-type"] == "application/json"
    body = mock.bodies[0]
    assert TOKEN not in post.content.decode()
    assert (body["office_ref"], body["transportation_mode"], body["ship_mode"]) == ("1", "OI", "FCL")
    assert body["quotation_no"] == "Q-E0101" and body["quotation_date"] == "2026-09-08" and body["is_valid"] is True
    assert (body["validity_date_from"], body["validity_date_to"]) == ("2026-09-08", "2026-09-30")
    assert body["incoterms"] == "FOB" and body["package"] == 20 and body["weight_kg"] == 12000.0
    assert body["measurement_cbm"] == 58.5 and body["customer_ref"] == "TP-00042"
    assert body["description"] == "Ocean FCL Shanghai to Milan (1 x 40HC)"
    assert "Q-E0101" in body["remark"] and "pat@customer.test" in body["remark"]
    assert "desk.test/accept" not in json.dumps(body)  # the one-time accept link stays out of the TMS
    assert body["quoted_by_ref"] is None and "package_unit_ref" not in body
    (item,) = body["items"]
    assert (item["port_of_loading_ref"], item["port_of_discharge_ref"]) == ("CNSHA", "ITGOA")
    assert item["currency_ref"] == "2" and item["carrier_ref"] is None
    assert item["price_data"] == [{"quantity": "1", "rate": "3707.86", "cost": "3300.00"}]
    (group,) = body["charge_groups"]
    charges = group["charge_items"]
    assert [c["description"] for c in charges] == ["Destination THC 40HC", "Haulage Genoa → Milan 40HC",
                                                   "Documentation fee"]
    assert all(c["unit"] == "LPS" and c["use_separate_rate"] is False and c["currency_ref"] == "2" for c in charges)
    assert "sheet surcharges_and_fees.csv row 9" in charges[1]["remark"]
    sells = [item["price_data"][0]["rate"]] + [c["all_price_data"]["rate"] for c in charges]
    costs = [item["price_data"][0]["cost"]] + [c["all_price_data"]["cost"] for c in charges]
    assert _sum(sells) == Decimal(FCL["price_eur"]) and _sum(costs) == Decimal(FCL["cost_eur"])
    # lookups: currency by ISO code for the office, customer by exact name among active customers
    (cur,) = mock.calls("GET", "/api/v1/currency-codes")
    assert cur.url.params["office_ref"] == "1"
    (tp,) = mock.calls("GET", "/api/v1/trade-partners")
    assert tp.url.params["name"] == "Pat Example" and tp.url.params["type[]"] == "CS"


def test_lcl_quote_uses_the_mapping_file_for_port_names(tmp_path):
    path = tmp_path / "gofreight-mapping.json"
    path.write_text(json.dumps({"locations": {"Shanghai": "CNSHA", "hamburg": "DEHAM"},
                                "customers": {"@customer.test": "TP-00099"}}))
    mock = MockGoFreight()
    rec, _ = make(mock, mapping=load_mapping(str(path)), transportation_mode="oe", currency_ref="5")
    assert rec.record_quote(copy.deepcopy(LCL)).ok
    body = mock.bodies[0]
    assert (body["ship_mode"], body["transportation_mode"]) == ("LCL", "OE")
    item = body["items"][0]
    assert (item["port_of_loading_ref"], item["port_of_discharge_ref"]) == ("CNSHA", "DEHAM")
    assert item["place_of_receipt_ref"] is None and item["place_of_delivery_ref"] is None  # same as the ports
    assert item["currency_ref"] == "5" and body["customer_ref"] == "TP-00099"
    assert "incoterms" not in body and "package" not in body and body["description"] == "Ocean LCL Shanghai to Hamburg"
    assert mock.calls("GET", "/api/v1/currency-codes") == [] and mock.calls("GET", "/api/v1/trade-partners") == []
    sells = [item["price_data"][0]["rate"]] + [c["all_price_data"]["rate"] for c in body["charge_groups"][0]["charge_items"]]
    assert _sum(sells) == Decimal("1064.71")


def test_values_outside_the_documented_enums_and_limits_are_left_out():
    mock = MockGoFreight(partners=[{"ref": "TP-1", "name": "Pat Example"}, {"ref": "TP-2", "name": "Pat Example"}])
    rec, _ = make(mock)
    quote = copy.deepcopy(FCL)
    quote["quote_id"] = "Q-" + "x" * 40  # longer than quotation_no's maxLength of 32
    quote["shipment"].update(incoterm="C&F", port_of_loading="Shanghai port", port_of_discharge=None)
    quote["cost_lines"][1]["label"] = "Destination charge " + "y" * 200
    assert rec.record_quote(quote).ok
    body = mock.bodies[0]
    assert "quotation_no" not in body and "incoterms" not in body and "customer_ref" not in body  # ambiguous name
    assert body["items"][0]["port_of_loading_ref"] is None and body["items"][0]["port_of_discharge_ref"] is None
    assert len(body["charge_groups"][0]["charge_items"][0]["description"]) == 128
    assert quote["quote_id"] in body["remark"]


def test_username_lookup_supplies_the_quoting_user_and_the_default_office():
    mock = MockGoFreight()
    rec, _ = make(mock, office_ref="", quoted_by_username="quote.desk")
    rec.record_quote(copy.deepcopy(FCL))
    rec.record_quote({**copy.deepcopy(FCL), "quote_id": "Q-E0109"})
    body = mock.bodies[0]
    assert body["quoted_by_ref"] == "7" and body["office_ref"] == "3"
    assert len(mock.calls("GET", "/api/v1/users/username/quote.desk")) == 1  # cached
    assert len(mock.calls("GET", "/api/v1/currency-codes")) == 1


def test_unsupported_services_are_skipped_without_a_call():
    mock = MockGoFreight()
    rec, _ = make(mock)
    for service in ("groupage", "ftl", "air", None):
        res = rec.record_quote({**GROUPAGE, "service": service})
        assert res.ok and res.skipped and res.reference is None and "not supported" in res.detail
    assert mock.requests == []


def test_a_quote_is_created_once_per_process():
    mock = MockGoFreight()
    rec, _ = make(mock)
    first, second = rec.record_quote(copy.deepcopy(FCL)), rec.record_quote(copy.deepcopy(FCL))
    assert second.duplicate and second.reference == first.reference == "101"
    assert len(mock.calls("POST", "/api/v1/quotations")) == 1


def test_quote_without_id_is_refused():
    rec, _ = make(MockGoFreight())
    with pytest.raises(ConnectorError):
        rec.record_quote({**FCL, "quote_id": ""})


# --- HTTP behaviour ------------------------------------------------------------------------------
def test_wrong_token_gives_a_clear_error_without_retry_or_token():
    mock = MockGoFreight()
    rec = GoFreightTmsRecorder("wrong-token", base_url=BASE, office_ref="1", currency_ref="2",
                               http=httpx.Client(transport=httpx.MockTransport(mock)), sleep=lambda s: None)
    with pytest.raises(ConnectorError, match="HTTP 401") as err:
        rec.record_quote({**copy.deepcopy(FCL), "customer": {}})
    assert len(mock.requests) == 1 and "wrong-token" not in str(err.value)
    assert mock.requests[0].headers[TOKEN_HEADER] == "wrong-token"


@pytest.mark.parametrize("status", [400, 403, 422])
def test_client_errors_are_surfaced_once_with_the_token_redacted(status):
    echo = {"detail": "invalid office_ref", "token": TOKEN}
    mock = MockGoFreight(quotation_responses=[httpx.Response(status, json=echo)])
    rec, sleeps = make(mock, currency_ref="2")
    with pytest.raises(ConnectorError) as err:
        rec.record_quote(copy.deepcopy(FCL))
    text = str(err.value)
    assert f"HTTP {status}" in text and "invalid office_ref" in text and TOKEN not in text and "[token]" in text
    assert len(mock.calls("POST", "/api/v1/quotations")) == 1 and sleeps == []


def test_429_waits_for_retry_after_then_succeeds():
    mock = MockGoFreight(quotation_responses=[httpx.Response(429, headers={"Retry-After": "7"}),
                                              httpx.Response(429, headers={"Retry-After": "600"}),
                                              httpx.Response(201, json={"ref": "555"})])
    rec, sleeps = make(mock, currency_ref="2")
    assert rec.record_quote(copy.deepcopy(FCL)).reference == "555"
    assert sleeps == [7.0, 60.0]  # capped at 60 seconds
    bodies = [r.content for r in mock.calls("POST", "/api/v1/quotations")]
    assert len(bodies) == 3 and len(set(bodies)) == 1  # the same body each time


def test_429_on_create_is_retried_with_backoff_and_gives_up_after_four_attempts():
    mock = MockGoFreight(quotation_responses=[httpx.Response(429), httpx.Response(429),
                                              httpx.Response(201, json={"ref": "9"})])
    rec, sleeps = make(mock, currency_ref="2")
    assert rec.record_quote(copy.deepcopy(FCL)).reference == "9" and sleeps == [1.0, 2.0]
    mock = MockGoFreight(quotation_responses=[httpx.Response(429)] * 4)
    rec, sleeps = make(mock, currency_ref="2")
    with pytest.raises(ConnectorError, match="after 4 attempts"):
        rec.record_quote(copy.deepcopy(FCL))
    assert sleeps == [1.0, 2.0, 4.0]


@pytest.mark.parametrize("status", [500, 502, 503, 504])
def test_5xx_on_create_is_never_retried_and_names_the_quotation_number(status):
    mock = MockGoFreight(quotation_responses=[httpx.Response(status), httpx.Response(201, json={"ref": "9"})])
    rec, sleeps = make(mock, currency_ref="2")
    with pytest.raises(QuotationMaybeCreated, match="may have been created") as e:
        rec.record_quote(copy.deepcopy(FCL))
    assert e.value.quotation_no == FCL["quote_id"] and FCL["quote_id"] in str(e.value)
    assert len(mock.calls("POST", "/api/v1/quotations")) == 1 and sleeps == []


def test_connect_failures_are_retried_but_a_read_timeout_on_create_is_not():
    mock = MockGoFreight(quotation_responses=[httpx.ConnectTimeout("connect"), httpx.ConnectError("refused"),
                                              httpx.Response(201, json={"ref": "77"})])
    rec, sleeps = make(mock, currency_ref="2")
    assert rec.record_quote(copy.deepcopy(FCL)).reference == "77" and sleeps == [1.0, 2.0]
    mock = MockGoFreight(quotation_responses=[httpx.ReadTimeout("read"), httpx.Response(201, json={"ref": "78"})])
    rec, sleeps = make(mock, currency_ref="2")
    with pytest.raises(ConnectorError, match="may have been created"):
        rec.record_quote(copy.deepcopy(FCL))
    assert len(mock.calls("POST", "/api/v1/quotations")) == 1 and sleeps == []


def test_a_read_timeout_on_a_lookup_is_retried():
    calls = []
    inner = MockGoFreight()

    def handler(request):
        calls.append(request.url.path)
        if request.url.path == "/api/v1/currency-codes" and calls.count("/api/v1/currency-codes") == 1:
            raise httpx.ReadTimeout("slow")
        return inner(request)

    rec = GoFreightTmsRecorder(TOKEN, base_url=BASE, office_ref="1", sleep=lambda s: None,
                               http=httpx.Client(transport=httpx.MockTransport(handler)))
    assert rec.record_quote(copy.deepcopy(FCL)).ok and calls.count("/api/v1/currency-codes") == 2


def test_missing_currency_and_bad_lookup_bodies_are_errors():
    mock = MockGoFreight()
    rec, _ = make(mock)
    with pytest.raises(ConnectorError, match="currency GBP is not set up"):
        rec.record_quote({**copy.deepcopy(FCL), "currency": "GBP"})
    rec = GoFreightTmsRecorder(TOKEN, base_url=BASE, office_ref="1", sleep=lambda s: None, http=httpx.Client(
        transport=httpx.MockTransport(lambda r: httpx.Response(200, text="not json"))))
    with pytest.raises(ConnectorError, match="unexpected body"):
        rec.record_quote(copy.deepcopy(FCL))


# --- configuration -----------------------------------------------------------------------------------
def test_configuration_is_checked_at_start_up(tmp_path):
    with pytest.raises(ConnectorNotConfigured, match="GOFREIGHT_API_TOKEN"):
        GoFreightTmsRecorder("", office_ref="1")
    with pytest.raises(ConnectorNotConfigured, match="GOFREIGHT_OFFICE_REF"):
        GoFreightTmsRecorder(TOKEN)
    with pytest.raises(ConnectorNotConfigured, match="digits"):
        GoFreightTmsRecorder(TOKEN, office_ref="HQ")
    with pytest.raises(ConnectorNotConfigured, match="OI or OE"):
        GoFreightTmsRecorder(TOKEN, office_ref="1", transportation_mode="AI")
    with pytest.raises(ConnectorNotConfigured, match="https"):
        GoFreightTmsRecorder(TOKEN, office_ref="1", base_url="http://api.core.gofreight.co")
    assert from_env({"GOFREIGHT_OFFICE_REF": "1"}) is None
    rec = from_env({"GOFREIGHT_API_TOKEN": TOKEN, "GOFREIGHT_OFFICE_REF": "1"})
    assert rec.base_url == PRODUCTION_URL and rec.transportation_mode == "OI"
    bad = tmp_path / "map.json"
    for text in ("{not json", json.dumps({"locations": {"Shanghai": "Shanghai"}}), json.dumps({"locations": []})):
        bad.write_text(text)
        with pytest.raises(ConnectorNotConfigured, match="GOFREIGHT_MAPPING_FILE"):
            load_mapping(str(bad))
    with pytest.raises(ConnectorNotConfigured):
        load_mapping(str(tmp_path / "missing.json"))


# --- registry: TMS_PROVIDER and fallback ---------------------------------------------------------------
GF_ENV = {"GOFREIGHT_API_TOKEN": TOKEN, "GOFREIGHT_OFFICE_REF": "1"}
HOOK_ENV = {"TMS_WEBHOOK_URL": "https://tms.example.test/hook", "TMS_WEBHOOK_SECRET": "s"}


def test_registry_selects_targets_from_tms_provider(tmp_path):
    export = {"TMS_EXPORT_DIR": str(tmp_path / "out")}
    assert build_tms({}) is None and isinstance(build_connectors({}).tms, SimulatedTms)
    auto = build_tms(GF_ENV)
    assert isinstance(auto, FallbackTmsRecorder) and auto.fallback is None and auto.name == "gofreight"
    with_file = build_tms({**GF_ENV, **export})
    assert isinstance(with_file.fallback, FileExportRecorder) and with_file.name == "gofreight, fallback file export"
    both = build_tms({**GF_ENV, **export, **HOOK_ENV})
    assert isinstance(both.fallback, CompositeTmsRecorder)
    # without TMS_PROVIDER and without GoFreight: as before
    assert isinstance(build_tms({**export, **HOOK_ENV}), CompositeTmsRecorder)
    # an explicit list uses exactly those targets
    assert isinstance(build_tms({**GF_ENV, **export, "TMS_PROVIDER": "file"}), FileExportRecorder)
    assert isinstance(build_tms({**GF_ENV, **HOOK_ENV, **export, "TMS_PROVIDER": " webhook "}), WebhookTmsRecorder)
    only = build_tms({**GF_ENV, **export, "TMS_PROVIDER": "gofreight"})
    assert isinstance(only, FallbackTmsRecorder) and only.fallback is None
    assert build_connectors({**GF_ENV, "TMS_PROVIDER": "gofreight,webhook", **HOOK_ENV}).describe()["tms"] == \
        "gofreight, fallback webhook"
    # GoFreight variables are not even read when the list leaves it out
    assert isinstance(build_tms({"GOFREIGHT_API_TOKEN": TOKEN, **export, "TMS_PROVIDER": "file"}), FileExportRecorder)


@pytest.mark.parametrize("env, message", [
    ({"TMS_PROVIDER": "cargowise"}, "unknown target"),
    ({"TMS_PROVIDER": "gofreight"}, "GOFREIGHT_API_TOKEN"),
    ({"TMS_PROVIDER": "webhook", "TMS_WEBHOOK_URL": "https://x.test"}, "TMS_WEBHOOK_SECRET"),
    ({"TMS_PROVIDER": "gofreight,file", **GF_ENV}, "TMS_EXPORT_DIR"),
    ({"GOFREIGHT_API_TOKEN": TOKEN}, "GOFREIGHT_OFFICE_REF"),
])
def test_registry_refuses_incomplete_settings(env, message):
    with pytest.raises(ConnectorNotConfigured, match=message):
        build_connectors(env)


def test_fallback_takes_the_quotes_gofreight_does_not_cover(tmp_path):
    mock = MockGoFreight()
    gf, _ = make(mock, currency_ref="2")
    out = tmp_path / "out"
    rec = FallbackTmsRecorder(gf, FileExportRecorder(out))
    road = rec.record_quote(copy.deepcopy(GROUPAGE))
    assert road.ok and not road.skipped and road.reference == str(out / "Q-E0103.json")
    assert "not supported" in road.detail and "recorded by file export instead" in road.detail
    ocean = rec.record_quote(copy.deepcopy(FCL))
    assert ocean.reference == "101" and not (out / "Q-E0101.json").exists()  # ocean goes to GoFreight only
    assert len(mock.bodies) == 1
    alone = FallbackTmsRecorder(gf, None).record_quote({**copy.deepcopy(GROUPAGE), "quote_id": "Q-E0104"})
    assert alone.ok and alone.skipped


def test_demo_mode_never_uses_gofreight(tmp_path):
    env = {**GF_ENV, "TMS_PROVIDER": "gofreight"}
    cs = select_connectors(env, demo=True)
    assert isinstance(cs.tms, SimulatedTms) and cs.simulated["tms"] is True
    assert isinstance(select_connectors(env, demo=False).tms, FallbackTmsRecorder)


# --- the app ------------------------------------------------------------------------------------------
FCL_MESSAGE = {
    "from_name": "Pat Example", "from_email": "pat@customer.test", "subject": "FCL Shanghai - Rotterdam",
    "received_at": "2026-09-07 07:42",
    "body": "Hello,\n\nplease quote:\n\nPOL: Shanghai\nPOD: Rotterdam\nDelivery: Rotterdam (NL)\n"
            "1 x 40HC\nCargo ready: September 15\nIncoterm: FOB\nGross weight: 12000 kg\n\nThanks",
}
FCL_EXTRACTION = {
    "email_id": "x", "kind": "quote_request", "language": "en", "service": "fcl",
    "port_of_loading": {"value": "Shanghai", "source": "body", "quote": "POL: Shanghai"},
    "port_of_discharge": {"value": "Rotterdam", "source": "body", "quote": "POD: Rotterdam"},
    "destination_city": {"value": "Rotterdam", "source": "body", "quote": "Delivery: Rotterdam (NL)"},
    "destination_country": {"value": "NL", "source": "body", "quote": "Rotterdam (NL)"},
    "pickup_date": {"value": "2026-09-15", "source": "body", "quote": "Cargo ready: September 15"},
    "containers": {"value": [{"type": "40HC", "count": 1}], "source": "body", "quote": "1 x 40HC"},
    "incoterm": {"value": "FOB", "source": "body", "quote": "Incoterm: FOB"},
    "gross_weight_kg": {"value": 12000.0, "source": "body", "quote": "Gross weight: 12000 kg"},
}


def _app(tmp_path, extraction, tms):
    env = live_env(tmp_path)
    client = TestClient(create_app(environ=env, provider=FakeProvider(script={"fake-model": [extraction]}),
                                   llm_settings=FAKE, email_sender=RecordingSender(), tms_recorder=tms),
                        base_url="https://testserver")
    login(client, "admin", LIVE_PASSWORD)
    return client


def _send(client, message):
    token = csrf(client)
    rid = client.post("/api/requests", json={**message, "external_id": message["subject"]},
                      headers={"X-CSRF-Token": token}).json()["id"]
    assert act(client, rid, token, action="approved").status_code == 200
    return rid, act(client, rid, token, action="quote_sent")


def test_app_records_an_approved_fcl_quote_in_gofreight(tmp_path):
    mock = MockGoFreight()
    gf, _ = make(mock, currency_ref="2", mapping={"locations": {"Shanghai": "CNSHA", "Rotterdam": "NLRTM"}})
    client = _app(tmp_path, FCL_EXTRACTION, FallbackTmsRecorder(gf, None))
    rid, r = _send(client, FCL_MESSAGE)
    assert r.status_code == 200, r.text
    tms = r.json()["tms"]
    assert tms == {"ok": True, "recorder": "gofreight", "reference": "101", "skipped": False, "maybe_created": False,
                   "detail": f"GoFreight quotation ref 101 (quotation no. Q-{rid})"}
    body = mock.bodies[0]
    assert body["ship_mode"] == "FCL" and body["incoterms"] == "FOB" and body["weight_kg"] == 12000.0
    assert body["items"][0]["port_of_loading_ref"] == "CNSHA" and body["items"][0]["port_of_discharge_ref"] == "NLRTM"
    assert body["description"] == "Ocean FCL Shanghai to Rotterdam (1 x 40HC)"
    quote = client.get(f"/api/requests/{rid}").json()
    assert quote["tms"][-1]["ok"] is True and quote["tms"][-1]["reference"] == "101"


def test_app_marks_a_road_quote_as_skipped_when_gofreight_is_the_only_target(tmp_path):
    mock = MockGoFreight()
    gf, _ = make(mock, currency_ref="2")
    client = _app(tmp_path, EXTRACTION, FallbackTmsRecorder(gf, None))
    rid, r = _send(client, MESSAGE)
    assert r.status_code == 200, r.text
    tms = r.json()["tms"]
    assert tms["ok"] is True and tms["skipped"] is True and "not supported" in tms["detail"]
    assert mock.requests == []
    with create_engine(f"sqlite:///{tmp_path / 'live.sqlite3'}").connect() as conn:
        actions = [row[0] for row in conn.execute(text("SELECT action FROM audit_log WHERE request_id = :r"),
                                                  {"r": rid})]
    assert "tms_skipped" in actions and "tms_recorded" not in actions


# --- skipped records, retry, chosen ports -----------------------------------------------------------------
class SwitchableTms:
    """Stands in for the configured recorder; the test swaps `inner` to 'configure a fallback target'."""
    name = "gofreight"

    def __init__(self, inner):
        self.inner = inner

    def record_quote(self, quote):
        return self.inner.record_quote(quote)


def test_ports_chosen_by_pricing_are_sent_to_gofreight():
    mock = MockGoFreight()
    gf, _ = make(mock, currency_ref="2")
    quote = copy.deepcopy(FCL)
    quote["shipment"].update({"port_of_loading": None, "port_of_discharge": None,
                              "priced_port_of_loading": {"code": "CNSHA", "name": "Shanghai"},
                              "priced_port_of_discharge": {"code": "NLRTM", "name": "Rotterdam"}})
    quote["origin"] = None
    assert gf.record_quote(quote).ok
    item = mock.bodies[0]["items"][0]
    assert item["port_of_loading_ref"] == "CNSHA" and item["port_of_discharge_ref"] == "NLRTM"
    # extracted ports win over the priced ones
    quote2 = copy.deepcopy(FCL)
    quote2.update({"quote_id": "Q-E0199"})
    quote2["shipment"]["priced_port_of_discharge"] = {"code": "NLRTM", "name": "Rotterdam"}
    gf.record_quote(quote2)
    assert mock.bodies[1]["items"][0]["port_of_discharge_ref"] == "ITGOA"


def test_app_passes_the_ports_the_pricing_chose(tmp_path):
    extraction = {k: v for k, v in FCL_EXTRACTION.items() if k != "port_of_discharge"}
    mock = MockGoFreight()
    gf, _ = make(mock, currency_ref="2", mapping={"locations": {"Shanghai": "CNSHA"}})
    client = _app(tmp_path, extraction, FallbackTmsRecorder(gf, None))
    rid, r = _send(client, {**FCL_MESSAGE, "subject": "FCL no discharge port"})
    assert r.status_code == 200, r.text
    assert r.json()["tms"]["ok"] and not r.json()["tms"]["skipped"]
    item = mock.bodies[0]["items"][0]
    assert item["port_of_loading_ref"] == "CNSHA" and item["port_of_discharge_ref"]  # chosen by the pricing engine
    draft = client.get(f"/api/requests/{rid}").json()["assessment"]["draft"]
    assert draft["ports"]["port_of_discharge"]["code"] == item["port_of_discharge_ref"]


def test_skipped_record_is_stored_shown_retryable_and_then_recorded(tmp_path):
    mock = MockGoFreight()
    gf, _ = make(mock, currency_ref="2")
    out = tmp_path / "export"
    tms = SwitchableTms(FallbackTmsRecorder(gf, None))
    client = _app(tmp_path, EXTRACTION, tms)
    rid, r = _send(client, MESSAGE)
    assert r.status_code == 200, r.text
    assert r.json()["tms"]["skipped"] is True
    page = client.get(f"/api/requests/{rid}").json()["tms"][-1]
    assert page["ok"] is True and page["skipped"] is True and "not supported" in page["detail"]
    token = csrf(client)
    # still skipped while no fallback target exists; the retry is allowed and says it was skipped
    again = client.post(f"/api/requests/{rid}/tms-retry", headers={"X-CSRF-Token": token})
    assert again.status_code == 200 and again.json()["tms"]["skipped"] is True
    # the operator configures a fallback target; the retry records the quote
    tms.inner = FallbackTmsRecorder(gf, FileExportRecorder(out))
    done = client.post(f"/api/requests/{rid}/tms-retry", headers={"X-CSRF-Token": token})
    assert done.status_code == 200, done.text
    assert done.json()["tms"]["ok"] and not done.json()["tms"]["skipped"]
    assert list(out.glob("*.json"))
    flags = [(t["ok"], t["skipped"]) for t in client.get(f"/api/requests/{rid}").json()["tms"]]
    assert flags == [(True, True), (True, True), (True, False)]
    refused = client.post(f"/api/requests/{rid}/tms-retry", headers={"X-CSRF-Token": token})
    assert refused.status_code == 409  # now recorded


def test_page_template_shows_skipped_records_as_not_recorded():
    html = (Path(config.__file__).parent / "templates" / "desk.html").read_text(encoding="utf-8")
    assert "Not recorded in the TMS" in html and "t.skipped" in html


def test_existing_database_gets_the_skipped_column():
    from quote_desk.app.db import create_tables, make_engine
    engine = make_engine("sqlite://")
    with engine.begin() as conn:  # a database from before the column existed
        conn.execute(text("CREATE TABLE tms_records (id INTEGER PRIMARY KEY, request_id VARCHAR, quote_id INTEGER, "
                          "recorder VARCHAR, ok BOOLEAN, reference VARCHAR, detail TEXT, payload JSON, "
                          "created_at VARCHAR)"))
        conn.execute(text("INSERT INTO tms_records (id, request_id, quote_id, recorder, ok) VALUES (1, 'r', 1, 'x', 1)"))
    create_tables(engine)
    create_tables(engine)  # idempotent
    with engine.connect() as conn:
        assert conn.execute(text("SELECT skipped FROM tms_records")).scalar() in (0, False)
