"""Red-team fixes in the connectors and the webhook routes: variable groups, recipients, signature
headers, retries, Graph hardening, file export recovery. Offline: httpx.MockTransport and stubs only."""
from __future__ import annotations

import csv
import json
import logging
from datetime import datetime, timezone
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from quote_desk.app.db import create_tables, make_engine, make_sessionmaker
from quote_desk.app.integrations import (ConnectorConfigError, GraphSubscriptionKeeper, select_connectors,
                                         unintended_simulation)
from quote_desk.app.webhooks import RequestGuard, register
from quote_desk.connectors import (ConnectorError, ConnectorNotConfigured, EventReference, build_connectors)
from quote_desk.connectors.base import single_address
from quote_desk.connectors.gofreight import GoFreightTmsRecorder
from quote_desk.connectors.microsoft_graph import (GraphClient, GraphEmailSender, GraphMailbox, GraphWebhook,
                                                   client_state_fingerprint)
from quote_desk.connectors.registry import build_tms, unknown_variables
from quote_desk.connectors.signing import check_signature, compute_signature, signed_headers
from quote_desk.connectors.smtp_email import SmtpEmailSender
from quote_desk.connectors.tms_generic import (CompositeTmsRecorder, FileExportRecorder, WebhookTmsRecorder,
                                               export_name)
from quote_desk.connectors.web_form import WebFormWebhook
from quote_desk.connectors.web_form import from_env as web_form_from_env
from tests.connectors.graph_fixtures import NOTIFICATION, TOKEN_OK, attachment

SECRET = "form-secret-0123456789"
GRAPH_ENV = {"GRAPH_TENANT_ID": "t", "GRAPH_CLIENT_ID": "c", "GRAPH_CLIENT_SECRET": "s",
             "GRAPH_MAILBOX": "q@x.test", "GRAPH_WEBHOOK_CLIENT_STATE": "st"}


# --- 1. partial or misspelled variable groups ----------------------------------------------------------

@pytest.mark.parametrize("env,needle", [
    ({"SMTP_HOST": "smtp.example.test"}, "SMTP_FROM"),
    ({"SMTP_FROM": "a@b.test"}, "SMTP_HOST"),
    ({"SMTP_USER": "u"}, "SMTP_HOST and SMTP_FROM"),
    ({k: v for k, v in GRAPH_ENV.items() if k != "GRAPH_MAILBOX"}, "GRAPH_MAILBOX"),
    ({"TMS_WEBHOOK_URL": "https://t.example.test/h"}, "TMS_WEBHOOK_SECRET"),
    ({"TMS_WEBHOOK_SECRET": "x"}, "TMS_WEBHOOK_URL"),
    ({"GOFREIGHT_OFFICE_REF": "12"}, "GOFREIGHT_API_TOKEN"),
    ({"WEBFORM_REPLAY_WINDOW_SECONDS": "300"}, "WEBFORM_WEBHOOK_SECRET"),
])
def test_partly_set_groups_are_refused_naming_the_missing_variables(env, needle):
    with pytest.raises(ConnectorNotConfigured, match=needle):
        build_connectors(env)


def test_misspelled_connector_variables_are_listed():
    env = {"GRAPH_CLIENT_SECERT": "x", "SMTP_HOSTNAME": "h", "TMS_WEBHOOK_SECRT": "y", "GOFREIGHT_TOKEN": "z",
           "WEBFORM_SECRET": "w", "UNRELATED": "1"}
    assert unknown_variables(env) == ["GOFREIGHT_TOKEN", "GRAPH_CLIENT_SECERT", "SMTP_HOSTNAME",
                                      "TMS_WEBHOOK_SECRT", "WEBFORM_SECRET"]
    with pytest.raises(ConnectorNotConfigured, match="GRAPH_CLIENT_SECERT"):
        build_connectors(env)
    with pytest.raises(ConnectorConfigError, match="SMTP_HOSTNAME"):
        select_connectors({"SMTP_HOSTNAME": "h"}, demo=False)
    assert build_connectors({}).demo_mode  # nothing set stays simulated


def test_demo_mode_ignores_even_a_partly_set_group():
    assert select_connectors({"GRAPH_TENANT_ID": "t", "SMTP_HOSTNAME": "h"}, demo=True).demo_mode


def test_simulated_outputs_need_an_explicit_choice_when_the_app_asks_for_it():
    with pytest.raises(ConnectorConfigError) as e:
        select_connectors({}, demo=False, require_explicit_simulation=True)
    assert "EMAIL_SENDER=simulated" in str(e.value) and "TMS_PROVIDER=simulated" in str(e.value)
    ok = select_connectors({"EMAIL_SENDER": "simulated", "TMS_PROVIDER": "simulated"}, demo=False,
                           require_explicit_simulation=True)
    assert ok.simulated["email"] and ok.simulated["tms"]
    assert unintended_simulation(ok, {"EMAIL_SENDER": "simulated", "TMS_PROVIDER": "simulated"}) == []
    # default stays permissive, for callers that bring their own sender and recorder
    assert select_connectors({}, demo=False).demo_mode


def test_tms_provider_simulated_is_only_valid_alone():
    assert build_tms({"TMS_PROVIDER": "simulated"}) is None
    with pytest.raises(ConnectorNotConfigured, match="unknown target"):
        build_tms({"TMS_PROVIDER": "simulated,file", "TMS_EXPORT_DIR": "x"})


# --- 6. one recipient only -----------------------------------------------------------------------------

@pytest.mark.parametrize("bad", ["a@x.test, b@y.test", "a@x.test;b@y.test", "a@x.test b@y.test", "Pat <a@x.test>",
                                 "a@x.test\r\nBcc: z@y.test", "", "nobody", "a@@x.test", "a@x",
                                 "ａ@x.test", "a..b@x.test", None])
def test_single_address_rejects_lists_names_and_injection(bad):
    with pytest.raises(ConnectorError):
        single_address(bad)


def test_single_address_accepts_a_plain_address():
    assert single_address(" pat.o+tag@customer.example.com ") == "pat.o+tag@customer.example.com"


class FakeSMTP:
    sent: list = []

    def __init__(self, host, port, timeout=None): ...
    def ehlo(self): ...
    def starttls(self, context=None): ...
    def login(self, u, p): ...
    def send_message(self, msg): FakeSMTP.sent.append(msg)
    def quit(self): raise OSError("boom")  # logged at debug, never raised
    def close(self): raise OSError("boom")


def test_smtp_sends_to_exactly_one_recipient_and_refuses_lists(caplog):
    FakeSMTP.sent = []
    s = SmtpEmailSender("h", 25, "", "", "desk@x.test", smtp_factory=FakeSMTP)
    for bad in ("a@x.test, b@y.test", "a@x.test;b@y.test", "a@x.test\r\nBcc: b@y.test", "A <a@x.test>"):
        with pytest.raises(ConnectorError):
            s.send(bad, "s", "b")
    assert FakeSMTP.sent == []
    with caplog.at_level(logging.DEBUG, logger="quote_desk.smtp"):
        assert s.send("a@x.test", "s", "b").ok  # a failing QUIT after acceptance does not undo the send
    assert FakeSMTP.sent[0]["To"] == "a@x.test"
    assert any("QUIT failed" in m for m in caplog.messages)
    with pytest.raises(ConnectorError, match="could not be built"):
        s.send("a@x.test", "line\nbreak", "b")


def test_graph_sender_also_refuses_lists():
    sender = GraphEmailSender(GraphClient("t", "c", "s", "q@x.test", http=httpx.Client(
        transport=httpx.MockTransport(lambda r: httpx.Response(202)))))
    with pytest.raises(ConnectorError):
        sender.send("a@x.test, b@y.test", "s", "b")


def form_body(**over) -> bytes:
    return json.dumps({"id": "f1", "name": "Pat", "email": "pat@customer.test", "message": "Quote please", **over}).encode()


def test_web_form_rejects_multiple_recipients_and_bad_types_with_400():
    hook = WebFormWebhook(SECRET)
    for over in ({"email": "a@x.test, b@y.test"}, {"email": ["a@x.test"]}, {"message": 5}, {"name": "n" * 201},
                 {"fields": {"k": {"nested": 1}}}, {"fields": "x"}, {"attachments": ["x"]},
                 {"fields": {f"k{i}": 1 for i in range(51)}}, {"id": "i" * 129}):
        body = form_body(**over)
        res = hook.verify(signed_headers(SECRET, body), body)
        assert not res.ok and res.status == 400, over
    body = form_body(email="")
    assert hook.verify(signed_headers(SECRET, body), body).ok  # an empty email is still allowed
    body = form_body()
    assert hook.verify(signed_headers(SECRET, body), body).ok


# --- 8. signature headers ------------------------------------------------------------------------------

def test_non_ascii_timestamp_is_a_clean_rejection_not_an_exception():
    body = b"{}"
    for ts in ("\u00a01700000000", "\u0661\u0662\u0663", "17000000\u00b2", "+1700000000", "1e9", ""):
        ok, reason = check_signature(SECRET, {"X-Timestamp": ts, "X-Signature-256": "sha256=" + "0" * 64}, body,
                                     now=1700000000)
        assert not ok and reason in ("invalid timestamp", "missing signature or timestamp header"), ts


def test_signature_hex_may_be_upper_case_and_bad_formats_are_named():
    body = b'{"a":1}'
    now = 1_700_000_000
    h = signed_headers(SECRET, body, timestamp=now)
    h["X-Signature-256"] = "sha256=" + h["X-Signature-256"][7:].upper()
    assert check_signature(SECRET, h, body, now=now) == (True, "")
    assert check_signature(SECRET, {**h, "X-Signature-256": "sha256=zz"}, body, now=now)[1] == "invalid signature format"
    assert check_signature(SECRET, {**h, "X-Signature-256": "md5=" + "0" * 64}, body, now=now)[0] is False
    assert compute_signature(SECRET, str(now), body).startswith("sha256=")


@pytest.mark.parametrize("window", ["0", "-5", "abc", "86401", "1.5"])
def test_replay_window_is_validated_at_start_up(window):
    with pytest.raises(ConnectorNotConfigured, match="WEBFORM_REPLAY_WINDOW_SECONDS"):
        web_form_from_env({"WEBFORM_WEBHOOK_SECRET": SECRET, "WEBFORM_REPLAY_WINDOW_SECONDS": window})
    with pytest.raises(ConnectorNotConfigured):
        WebFormWebhook(SECRET, window_seconds=0)
    assert web_form_from_env({"WEBFORM_WEBHOOK_SECRET": SECRET, "WEBFORM_REPLAY_WINDOW_SECONDS": "600"})


def test_precheck_refuses_from_headers_alone():
    hook = WebFormWebhook(SECRET, now=lambda: 1_700_000_000)
    assert hook.precheck({}).status == 401
    assert hook.precheck({"X-Timestamp": "1699000000", "X-Signature-256": "sha256=" + "0" * 64}).status == 401
    assert hook.precheck({"X-Timestamp": "1700000000", "X-Signature-256": "sha256=" + "0" * 64}).ok
    assert WebFormWebhook("").precheck({}).status == 503


# --- 7. the routes: headers before body, per-address limits -------------------------------------------

class Jobs:
    def __init__(self): self.refs = []
    def enqueue(self, ref): self.refs.append(ref); return True
    def enqueue_all(self, refs): self.refs += refs
    def run_due(self): ...


def route_client(monkeypatch=None, **kw):
    hook, reader = web_form_from_env({"WEBFORM_WEBHOOK_SECRET": SECRET})
    connectors = SimpleNamespace(webhooks={"web_form": hook}, readers={"web_form": reader})
    pipeline = SimpleNamespace(exists=lambda s, i: False)
    app = FastAPI()
    register(app, pipeline=pipeline, connectors=connectors, jobs=Jobs())
    return TestClient(app)


def test_web_form_route_checks_headers_before_reading_the_body(monkeypatch):
    monkeypatch.setenv("WEBFORM_MAX_BODY_BYTES", "1000")
    client = route_client()
    big = b"x" * 5000
    # stale timestamp with an oversize body: refused on the headers (401), not after reading it (413)
    stale = {"X-Timestamp": "1000", "X-Signature-256": "sha256=" + "0" * 64}
    assert client.post("/webhooks/web-form", content=big, headers=stale).status_code == 401
    assert client.post("/webhooks/web-form", content=big).status_code == 401  # no headers at all
    assert client.post("/webhooks/web-form", content=big, headers=signed_headers(SECRET, big)).status_code == 413
    body = form_body()
    assert client.post("/webhooks/web-form", content=body, headers=signed_headers(SECRET, body)).status_code == 202
    multi = form_body(email="a@x.test, b@y.test")
    res = client.post("/webhooks/web-form", content=multi, headers=signed_headers(SECRET, multi))
    assert res.status_code == 400


def test_request_guard_limits_rate_and_concurrency_per_address():
    now = [0.0]
    g = RequestGuard(3, 2, clock=lambda: now[0])
    assert g.enter("a") and g.enter("a")
    assert not g.enter("a")  # two in flight
    g.leave("a")
    assert g.enter("a")  # third request this minute
    g.leave("a"); g.leave("a")
    assert not g.enter("a")  # per-minute budget used
    assert g.enter("b")  # another address is unaffected
    now[0] = 61
    assert g.enter("a")


def test_route_answers_429_when_an_address_floods(monkeypatch):
    import quote_desk.app.webhooks as w
    monkeypatch.setattr(w, "FORM_PER_MINUTE", 2)
    client = route_client()
    codes = [client.post("/webhooks/web-form", content=b"{}").status_code for _ in range(4)]
    assert codes[:2] == [401, 401] and codes[2:] == [429, 429]


# --- 9, 10. generic TMS --------------------------------------------------------------------------------

QUOTE = {"quote_id": "Q-1", "request_id": "r1", "customer": {"name": "Pat", "email": "p@c.test"},
         "service": "groupage", "cost_eur": "300.00", "price_eur": "410.00",
         "cost_lines": [{"label": "Freight", "amount_eur": "300.00"}]}


@pytest.mark.parametrize("url", ["http://tms.example.test/hook", "ftp://x.test/h", "https:///nohost", "tms.example.test"])
def test_tms_webhook_url_must_be_https(url):
    with pytest.raises(ConnectorNotConfigured, match="https"):
        WebhookTmsRecorder(url, "s")
    with pytest.raises(ConnectorNotConfigured):
        build_tms({"TMS_WEBHOOK_URL": url, "TMS_WEBHOOK_SECRET": "s"})


@pytest.mark.parametrize("url", ["https://tms.example.test/hook", "http://localhost:8080/h", "http://127.0.0.1/h",
                                 "http://[::1]:9000/h"])
def test_tms_webhook_url_accepts_https_and_local_http(url):
    assert WebhookTmsRecorder(url, "s")


def test_tms_webhook_retries_429_and_408_with_the_same_idempotency_key():
    seen, sleeps = [], []

    def handler(req):
        seen.append(req.headers["Idempotency-Key"])
        return httpx.Response([408, 429, 200][len(seen) - 1])

    rec = WebhookTmsRecorder("https://t.example.test/h", "s", http=httpx.Client(transport=httpx.MockTransport(handler)),
                             sleep=sleeps.append)
    assert rec.record_quote(QUOTE).ok
    assert seen == ["quote-Q-1"] * 3 and sleeps == [1.0, 2.0]


def test_export_names_never_collide_and_never_hide(tmp_path):
    assert export_name("Q-1001") == "Q-1001"
    a, b = export_name("a/b"), export_name("a_b")
    assert a != b and b == "a_b" and a.startswith("a_b-")
    assert not export_name(".hidden").startswith(".") and ".." not in export_name("../x")
    rec = FileExportRecorder(tmp_path)
    assert rec.record_quote({**QUOTE, "quote_id": "a/b"}).ok and rec.record_quote({**QUOTE, "quote_id": "a_b"}).ok
    assert len(list(tmp_path.glob("*.json"))) == 2


def test_a_crash_between_csv_and_json_is_recovered_without_duplicate_rows(tmp_path, monkeypatch):
    rec = FileExportRecorder(tmp_path)
    real = FileExportRecorder._write_json
    calls = {"n": 0}

    def flaky(target, quote):
        calls["n"] += 1
        if calls["n"] == 1:
            raise OSError(28, "No space left on device")
        real(target, quote)

    monkeypatch.setattr(FileExportRecorder, "_write_json", staticmethod(flaky))
    with pytest.raises(ConnectorError, match="file export failed"):
        rec.record_quote(QUOTE)
    assert not (tmp_path / "Q-1.json").exists()  # the commit marker is missing, so the quote is not "done"
    res = rec.record_quote(QUOTE)  # the retry completes it
    assert res.ok and not res.duplicate and (tmp_path / "Q-1.json").exists()
    with (tmp_path / "quote_headers.csv").open(newline="") as fh:
        assert len(list(csv.DictReader(fh))) == 1
    with (tmp_path / "quote_cost_lines.csv").open(newline="") as fh:
        assert len(list(csv.DictReader(fh))) == 1
    assert rec.record_quote(QUOTE).duplicate


def test_json_is_written_after_the_csv_rows(tmp_path, monkeypatch):
    order = []
    real_csv, real_json = FileExportRecorder._append_csv, FileExportRecorder._write_json
    monkeypatch.setattr(FileExportRecorder, "_append_csv",
                        staticmethod(lambda p, c, r: (order.append(p.name), real_csv(p, c, r))))
    monkeypatch.setattr(FileExportRecorder, "_write_json",
                        staticmethod(lambda t, q: (order.append(t.name), real_json(t, q))))
    FileExportRecorder(tmp_path).record_quote(QUOTE)
    assert order[-1] == "Q-1.json" and set(order[:-1]) == {"quote_headers.csv", "quote_cost_lines.csv"}


def test_composite_survives_an_os_error_in_one_target(tmp_path):
    class Broken:
        def record_quote(self, q): raise OSError("disk")
    ok = FileExportRecorder(tmp_path)
    with pytest.raises(ConnectorError, match="Broken"):
        CompositeTmsRecorder([Broken(), ok]).record_quote(QUOTE)
    assert (tmp_path / "Q-1.json").exists()  # the later target still ran
    blocked = tmp_path / "file"
    blocked.write_text("x")
    with pytest.raises(ConnectorError, match="file export failed"):
        FileExportRecorder(blocked / "sub").record_quote(QUOTE)  # mkdir under a file: OSError becomes ConnectorError


# --- 11. GoFreight notes -------------------------------------------------------------------------------

def test_gofreight_says_when_the_customer_could_not_be_matched():
    def handler(req):
        if req.url.path == "/api/v1/trade-partners":
            return httpx.Response(200, json={"data": []})
        return httpx.Response(201, json={"ref": "9"})

    rec = GoFreightTmsRecorder("tok", office_ref="1", quoted_by_ref="2", currency_ref="3",
                               http=httpx.Client(transport=httpx.MockTransport(handler)))
    q = {"quote_id": "Q-9", "service": "fcl", "origin": "Rotterdam", "destination": "Shanghai", "currency": "EUR",
         "cost_eur": "100", "price_eur": "120", "customer": {"name": "Acme", "email": "a@acme.test"},
         "cost_lines": [], "shipment": {}}
    res = rec.record_quote(q)
    assert res.ok and "NOTE" in res.detail and "without a customer" in res.detail


def test_gofreight_error_excerpt_redacts_the_token_and_echoed_header():
    rec = GoFreightTmsRecorder("tok-secret-123", office_ref="1")
    resp = httpx.Response(400, text="bad X-GATEWAY-TOKEN: tok-secret-123 and Authorization: Bearer abc.def")
    out = rec._excerpt(resp)
    assert "tok-secret-123" not in out and "abc.def" not in out


# --- 3, 4, 5. Microsoft Graph --------------------------------------------------------------------------

class GraphMock:
    def __init__(self):
        self.requests, self.subs, self.routes, self.created = [], [], {}, 0

    def __call__(self, req: httpx.Request) -> httpx.Response:
        self.requests.append(req)
        if req.url.host == "login.microsoftonline.com":
            return httpx.Response(200, json=TOKEN_OK)
        for (method, suffix), resp in self.routes.items():
            if req.method == method and req.url.path.endswith(suffix):
                return resp(req) if callable(resp) else resp
        path = req.url.path
        if path.endswith("/subscriptions"):
            if req.method == "GET":
                return httpx.Response(200, json={"value": self.subs})
            self.created += 1
            sub = {**json.loads(req.content), "id": f"sub-{self.created}"}
            self.subs.append(sub)
            return httpx.Response(201, json=sub)
        if "/subscriptions/" in path:
            sid = path.rsplit("/", 1)[-1]
            if req.method == "DELETE":
                self.subs = [s for s in self.subs if s["id"] != sid]
                return httpx.Response(204)
            return httpx.Response(200, json=next(s for s in self.subs if s["id"] == sid))
        return httpx.Response(404, json={"error": {"code": "NotFound"}})

    def calls(self, method, suffix):
        return [r for r in self.requests if r.method == method and r.url.path.endswith(suffix)]


def graph(mock, **kw) -> GraphClient:
    return GraphClient("t", "c", "s", "q@x.test", http=httpx.Client(transport=httpx.MockTransport(mock)),
                       sleep=lambda s: None, **kw)


URL = "https://desk.example.test/webhooks/microsoft-graph"


def test_ensure_subscription_recreates_one_it_cannot_attribute():
    mock = GraphMock()
    client = graph(mock)
    first = client.ensure_subscription(URL, "old-state")
    assert first["id"] == "sub-1"
    assert client.ensure_subscription(URL, "old-state")["id"] == "sub-1"  # attributed: renewed, not recreated
    assert len(mock.calls("PATCH", "/subscriptions/sub-1")) == 1
    new = client.ensure_subscription(URL, "new-state", attributed=False)
    assert new["id"] != "sub-1" and new["clientState"] == "new-state"
    assert len(mock.calls("DELETE", "/subscriptions/sub-1")) == 1 and len(mock.subs) == 1


def test_rotating_the_client_state_recreates_the_subscription_through_the_keeper(tmp_path):
    sessions = make_sessionmaker(make_engine(f"sqlite:///{tmp_path / 'k.sqlite3'}"))
    create_tables(sessions.kw["bind"])
    mock = GraphMock()
    client = graph(mock)
    keeper = GraphSubscriptionKeeper(sessions, client, URL, "state-1")
    assert keeper.run_once(force=True)["ok"]
    assert keeper.status()["client_state_fingerprint"] == client_state_fingerprint("state-1", URL)
    assert len(mock.calls("POST", "/subscriptions")) == 1
    keeper.run_once()  # not due, same secret: nothing happens
    assert len(mock.calls("POST", "/subscriptions")) == 1 and mock.calls("DELETE", "/subscriptions/sub-1") == []
    rotated = GraphSubscriptionKeeper(sessions, client, URL, "state-2")  # GRAPH_WEBHOOK_CLIENT_STATE changed
    detail = rotated.run_once()  # due at once, even though the last success is recent
    assert detail["ok"] and detail["client_state_fingerprint"] == client_state_fingerprint("state-2", URL)
    assert len(mock.calls("DELETE", "/subscriptions/sub-1")) == 1
    assert [s["clientState"] for s in mock.subs] == ["state-2"]
    rotated.run_once()
    assert len(mock.calls("POST", "/subscriptions")) == 2  # and then it settles


def test_repeated_client_state_rejections_are_logged_as_errors_and_counted(caplog):
    hook = GraphWebhook("right-state")
    body = json.dumps({"value": [{**NOTIFICATION["value"][0], "clientState": "old-state"}]}).encode()
    with caplog.at_level(logging.ERROR, logger="quote_desk.graph"):
        for _ in range(11):
            assert hook.verify({}, body).status == 401
    errors = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert len(errors) == 2 and "clientState" in errors[0].getMessage()  # the first and the eleventh
    st = hook.status()
    assert st["client_state_rejections"] == 11 and st["last_client_state_rejection_at"]


def test_subscription_and_tenant_ids_are_checked_when_known():
    hook = GraphWebhook("st", tenant_id="t1")
    good = {**NOTIFICATION["value"][0], "clientState": "st"}
    body = lambda item: json.dumps({"value": [item]}).encode()  # noqa: E731
    assert hook.verify({}, body(good)).ok
    assert hook.verify({}, body({**good, "tenantId": "other"})).status == 401
    hook.expect_subscription("sub-1")
    assert hook.verify({}, body({**good, "subscriptionId": "sub-1"})).ok
    assert hook.verify({}, body({**good, "subscriptionId": "sub-evil"})).status == 401


def test_every_graph_call_asks_for_immutable_ids_and_keeps_the_body_preference():
    mock = GraphMock()
    mock.routes[("GET", "/messages/m1")] = httpx.Response(200, json={"id": "m1", "hasAttachments": False,
                                                                     "receivedDateTime": "2026-12-01T09:15:08Z"})
    client = graph(mock)
    GraphMailbox(client).fetch(EventReference("microsoft_graph", "m1"))
    client.create_subscription(URL, "st")
    msg_call, sub_call = [r for r in mock.requests if r.url.host == "graph.microsoft.com"]
    assert msg_call.headers["Prefer"] == 'outlook.body-content-type="text", IdType="ImmutableId"'
    assert sub_call.headers["Prefer"] == 'IdType="ImmutableId"'


def test_next_link_to_another_host_never_gets_the_token():
    mock = GraphMock()
    mock.routes[("GET", "/messages")] = httpx.Response(200, json={
        "value": [{"id": "m1"}], "@odata.nextLink": "https://evil.example.test/steal?x=1"})
    with pytest.raises(ConnectorError, match="different host"):
        GraphMailbox(graph(mock)).list_since(datetime(2026, 12, 1, tzinfo=timezone.utc))
    assert all(r.url.host != "evil.example.test" for r in mock.requests)
    # an http:// link to the Graph host, or another port, is not the same origin either
    c = graph(mock)
    for url in ("http://graph.microsoft.com/v1.0/x", "https://graph.microsoft.com:8443/v1.0/x",
                "https://graph.microsoft.com.evil.test/v1.0/x"):
        with pytest.raises(ConnectorError):
            c.request("GET", url)
    mock.routes[("GET", "/ok")] = httpx.Response(200, json={})
    assert graph(mock).request("GET", "https://graph.microsoft.com/v1.0/ok").status_code == 200


def test_list_since_reports_and_logs_truncation(caplog):
    mock = GraphMock()
    n = {"i": 0}

    def page(req):
        n["i"] += 1
        return httpx.Response(200, json={"value": [{"id": f"m{n['i']}"}],
                                         "@odata.nextLink": "https://graph.microsoft.com/v1.0/next"})

    mock.routes[("GET", "/messages")] = page
    mock.routes[("GET", "/next")] = page
    with caplog.at_level(logging.WARNING, logger="quote_desk.graph"):
        refs = GraphMailbox(graph(mock)).list_since(datetime(2026, 12, 1, tzinfo=timezone.utc), max_pages=3)
    assert refs.truncated and len(refs) == 3
    assert any("catch-up stopped" in m for m in caplog.messages)
    mock.routes[("GET", "/messages")] = httpx.Response(200, json={"value": [{"id": "m1"}]})
    assert not GraphMailbox(graph(mock)).list_since(datetime(2026, 12, 1, tzinfo=timezone.utc)).truncated


def test_get_is_retried_on_502_and_504_but_a_post_is_not():
    mock = GraphMock()
    answers = [httpx.Response(502), httpx.Response(504), httpx.Response(200, json={"value": []})]
    mock.routes[("GET", "/subscriptions")] = lambda req: answers.pop(0)
    assert graph(mock).list_subscriptions() == []
    mock.routes[("POST", "/sendMail")] = httpx.Response(502)
    with pytest.raises(ConnectorError, match="502"):
        GraphEmailSender(graph(mock)).send("a@x.test", "s", "b")
    assert len(mock.calls("POST", "/sendMail")) == 1


def test_oversize_attachments_are_skipped_and_named_without_decoding(monkeypatch):
    import quote_desk.connectors.microsoft_graph as g
    monkeypatch.setattr(g, "MAX_ATTACHMENT_BYTES", 10)
    monkeypatch.setattr(g, "MAX_ATTACHMENTS_TOTAL_BYTES", 12)
    mock = GraphMock()
    mock.routes[("GET", "/messages/m1")] = httpx.Response(200, json={"id": "m1", "hasAttachments": True,
                                                                     "receivedDateTime": "2026-12-01T09:15:08Z"})
    small, big, third = (attachment("a1", "ok.txt", "text/plain", b"12345678"),
                         attachment("a2", "big.bin", "application/octet-stream", b"x" * 50),
                         attachment("a3", "next.txt", "text/plain", b"12345678"))
    mock.routes[("GET", "/messages/m1/attachments")] = httpx.Response(200, json={"value": [small, big, third]})
    msg = GraphMailbox(graph(mock)).fetch(EventReference("microsoft_graph", "m1"))
    assert [a.name for a in msg.attachments] == ["ok.txt"]
    assert msg.raw["skipped_attachments"] == ["big.bin (too large)", "next.txt (too large)"]


def test_malformed_token_and_date_responses_are_connector_errors():
    for body in ("not json", '{"expires_in": 3600}', '{"access_token": "t", "expires_in": "soon"}', "[]"):
        c = GraphClient("t", "c", "s", "q@x.test", http=httpx.Client(
            transport=httpx.MockTransport(lambda r, b=body: httpx.Response(200, content=b))))
        with pytest.raises(ConnectorError, match="token response"):
            c.token()
    mock = GraphMock()
    mock.routes[("GET", "/messages/m1")] = httpx.Response(200, json={"id": "m1", "receivedDateTime": "yesterday"})
    with pytest.raises(ConnectorError, match="malformed date"):
        GraphMailbox(graph(mock)).fetch(EventReference("microsoft_graph", "m1"))
    mock.routes[("GET", "/messages/m2")] = httpx.Response(200, content=b"<html>")
    with pytest.raises(ConnectorError, match="not JSON"):
        GraphMailbox(graph(mock)).fetch(EventReference("microsoft_graph", "m2"))
