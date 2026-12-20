import csv
import json
from decimal import Decimal

import httpx
import pytest

from quote_desk.connectors import ConnectorError
from quote_desk.connectors.signing import check_signature
from quote_desk.connectors.tms_generic import (CompositeTmsRecorder, FileExportRecorder, export_name,
                                               WebhookTmsRecorder, build_payload)


def _csv_rows(path) -> list[dict]:
    with path.open(newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


QUOTE = {"quote_id": "Q-1001", "request_id": "r1", "customer": {"name": "Pat", "email": "pat@customer.test"},
         "service": "groupage", "origin": "Hamburg", "destination": "Milan", "currency": "EUR",
         "cost_eur": Decimal("300.00"), "price_eur": Decimal("410.00"), "margin": "0.27",
         "valid_until": "2026-12-31", "approved_by": "rep1", "approved_at": "2026-12-01T10:00:00Z",
         "accept_url": "https://desk.example.test/accept/abc",
         "cost_lines": [{"label": "Freight", "amount_eur": Decimal("250.00"), "sheet": "road.xlsx", "row": 12,
                         "valid_from": "2026-01-01", "valid_to": "2026-12-31", "basis": "per 100 kg"},
                        {"label": "Fuel, 8%", "amount_eur": Decimal("50.00"), "sheet": "fees.xlsx", "row": 3,
                         "valid_from": "2026-01-01", "valid_to": "2026-12-31"}]}


def recorder(*responses, **kw):
    calls = []
    queue = list(responses)

    def handler(request):
        calls.append(request)
        item = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(item, Exception):
            raise item
        return item
    sleeps = []
    rec = WebhookTmsRecorder("https://tms.example.test/hook", "tms-secret",
                             http=httpx.Client(transport=httpx.MockTransport(handler)),
                             sleep=sleeps.append, **kw)
    return rec, calls, sleeps


def test_signature_and_idempotency_header():
    rec, calls, _ = recorder(httpx.Response(200))
    res = rec.record_quote(QUOTE)
    assert res.ok and res.reference == "quote-Q-1001"
    req = calls[0]
    assert req.headers["Idempotency-Key"] == "quote-Q-1001"
    assert check_signature("tms-secret", dict(req.headers), req.content)[0]
    body = json.loads(req.content)
    assert body["schema_version"] == "1" and body["event"] == "quote.approved"
    assert body["quote"]["price_eur"] == "410.00"  # Decimal serialised as string, not float


def test_retries_5xx_and_timeouts_with_same_body_and_key():
    rec, calls, sleeps = recorder(httpx.Response(502), httpx.ReadTimeout("slow"), httpx.Response(200))
    assert rec.record_quote(QUOTE).ok
    assert len(calls) == 3 and sleeps == [1.0, 2.0]
    assert len({c.content for c in calls}) == 1 and len({c.headers["Idempotency-Key"] for c in calls}) == 1


def test_gives_up_after_max_attempts():
    rec, calls, _ = recorder(httpx.Response(503), max_attempts=3)
    with pytest.raises(ConnectorError, match="3 attempts"):
        rec.record_quote(QUOTE)
    assert len(calls) == 3


def test_no_retry_on_4xx():
    rec, calls, sleeps = recorder(httpx.Response(422))
    with pytest.raises(ConnectorError, match="422"):
        rec.record_quote(QUOTE)
    assert len(calls) == 1 and sleeps == []


def test_409_is_a_duplicate_success():
    rec, calls, _ = recorder(httpx.Response(409))
    res = rec.record_quote(QUOTE)
    assert res.ok and res.duplicate and len(calls) == 1


def test_quote_without_id_rejected():
    with pytest.raises(ConnectorError):
        build_payload({"price_eur": 1})


def test_export_files(tmp_path):
    rec = FileExportRecorder(tmp_path / "out")
    res = rec.record_quote(QUOTE)
    data = json.loads((tmp_path / "out" / "Q-1001.json").read_text())
    assert res.ok and data["quote"]["customer"]["email"] == "pat@customer.test"
    headers = _csv_rows(tmp_path / "out" / "quote_headers.csv")
    assert len(headers) == 1 and headers[0]["price_eur"] == "410.00" and headers[0]["customer_email"] == "pat@customer.test"
    lines = _csv_rows(tmp_path / "out" / "quote_cost_lines.csv")
    assert [(r["line_no"], r["label"], r["amount_eur"]) for r in lines] == [("1", "Freight", "250.00"), ("2", "Fuel, 8%", "50.00")]
    # second quote appends without repeating the header row; same quote again is a no-op
    assert rec.record_quote({**QUOTE, "quote_id": "Q/1002"}).ok
    assert rec.record_quote(QUOTE).duplicate
    assert len(_csv_rows(tmp_path / "out" / "quote_headers.csv")) == 2
    assert (tmp_path / "out" / f"{export_name('Q/1002')}.json").exists()  # unsafe characters replaced in file names


def test_composite_reports_failed_target(tmp_path):
    hook, _, _ = recorder(httpx.Response(400))
    comp = CompositeTmsRecorder([hook, FileExportRecorder(tmp_path)])
    with pytest.raises(ConnectorError, match="WebhookTmsRecorder"):
        comp.record_quote(QUOTE)
    assert (tmp_path / "Q-1001.json").exists()  # the other target still ran
