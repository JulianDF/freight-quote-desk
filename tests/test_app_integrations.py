"""Server application with connectors wired: Microsoft Graph and web form webhooks, sending through the
selected connectors, the TMS payload, retries, demo mode, subscription upkeep and /api/status.

Offline: SQLite in tmp_path, the fake model provider, httpx.MockTransport for Microsoft Graph and for the
TMS webhook. No network, no key.
"""
from __future__ import annotations

import base64
import json
import time
from datetime import UTC, datetime, timedelta, timezone

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text

from quote_desk import config
from quote_desk.app.integrations import GraphSubscriptionKeeper
from quote_desk.app.main import create_app
from quote_desk.connectors import build_connectors
from quote_desk.connectors.signing import signed_headers
from quote_desk.providers.fake import FakeProvider
from tests.connectors.graph_fixtures import NOTIFICATION, TOKEN_OK
from tests.test_app_support import (
    EXTRACTION,
    LIVE_PASSWORD,
    MESSAGE,
    RecordingSender,
    RecordingTms,
    act,
    csrf,
    demo_client,  # noqa: F401
    live_env,
    login,
    restore_data_dir,
    seeded_db,
)

FAKE = config.LLMSettings("fake", "fake-model", None, None)
STATE = "s3cret-state"  # the clientState in graph_fixtures.NOTIFICATION
MAILBOX = "quotes@shared.test"
MESSAGE_ID = NOTIFICATION["value"][0]["resourceData"]["id"]
GRAPH_ENV = {"GRAPH_TENANT_ID": "tenant-1", "GRAPH_CLIENT_ID": "client-1", "GRAPH_CLIENT_SECRET": "secret-1",
             "GRAPH_MAILBOX": MAILBOX, "GRAPH_WEBHOOK_CLIENT_STATE": STATE}
FORM_SECRET = "form-secret-0123456789"
TMS_PAYLOAD_KEYS = {"quote_id", "request_id", "customer", "service", "origin", "destination", "pickup_date",
                    "currency", "cost_eur", "price_eur", "margin", "valid_until", "approved_by", "approved_at",
                    "accept_url", "cost_lines", "shipment"}
COST_LINE_KEYS = {"label", "amount_eur", "sheet", "row", "valid_from", "valid_to", "basis"}


class GraphMock:
    """A Microsoft Graph stand-in: token endpoint, one message with no attachments, sendMail/reply,
    subscriptions. Records every request."""

    def __init__(self):
        self.requests: list[httpx.Request] = []
        self.subscriptions: list[dict] = []
        self.fail_subscriptions = False

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.host == "login.microsoftonline.com":
            return httpx.Response(200, json=TOKEN_OK)
        path, method = request.url.path, request.method
        if method == "GET" and path.endswith(f"/messages/{MESSAGE_ID}"):
            return httpx.Response(200, json={
                "id": MESSAGE_ID, "subject": MESSAGE["subject"], "receivedDateTime": "2026-09-07T07:42:00Z",
                "internetMessageId": "<orig-1@customer.test>", "conversationId": "conv-1", "hasAttachments": False,
                "body": {"contentType": "text", "content": MESSAGE["body"]},
                "from": {"emailAddress": {"name": MESSAGE["from_name"], "address": MESSAGE["from_email"]}}})
        if method == "POST" and (path.endswith("/reply") or path.endswith("/sendMail")):
            return httpx.Response(202)
        if path.endswith("/subscriptions"):
            if self.fail_subscriptions:
                return httpx.Response(500, json={"error": {"code": "InternalServerError"}})
            if method == "GET":
                return httpx.Response(200, json={"value": self.subscriptions})
            if method == "POST":
                body = json.loads(request.content)
                sub = {**body, "id": f"sub-{len(self.subscriptions) + 1}"}
                self.subscriptions.append(sub)
                return httpx.Response(201, json=sub)
        if method == "PATCH" and "/subscriptions/" in path:
            sub = self.subscriptions[0]
            sub.update(json.loads(request.content))
            return httpx.Response(200, json=sub)
        return httpx.Response(404, json={"error": {"code": "NotFound"}})

    def calls(self, method: str, suffix: str) -> list[httpx.Request]:
        return [r for r in self.requests if r.method == method and r.url.path.endswith(suffix)]


def graph_connectors(env: dict, mock: GraphMock):
    cs = build_connectors(env)
    cs.graph.http = httpx.Client(transport=httpx.MockTransport(mock))
    return cs


def graph_app(tmp_path, mock, *, extra=None, answers=1, **kwargs):
    env = live_env(tmp_path, **GRAPH_ENV, **(extra or {}))
    fake = FakeProvider(script={"fake-model": [EXTRACTION] * answers})
    app = create_app(environ=env, provider=fake, llm_settings=FAKE, connectors=graph_connectors(env, mock), **kwargs)
    return app, env, fake


def rows(tmp_path, sql, db="live"):
    engine = create_engine(f"sqlite:///{tmp_path / (db + '.sqlite3')}")
    with engine.connect() as c:
        return [tuple(r) for r in c.execute(text(sql))]


def live_login(client):
    return login(client, "admin", LIVE_PASSWORD)


# --- Microsoft Graph webhook ------------------------------------------------------------------------

def test_graph_validation_handshake_echoes_the_token_as_plain_text(tmp_path):
    app, _, _ = graph_app(tmp_path, GraphMock())
    client = TestClient(app, base_url="https://testserver")
    r = client.post("/webhooks/microsoft-graph?validationToken=Validation%3A%20Testing%20client", content=b"")
    assert r.status_code == 200 and r.text == "Validation: Testing client"
    assert r.headers["content-type"].startswith("text/plain")
    assert r.headers["x-content-type-options"] == "nosniff"


def test_graph_notification_with_a_wrong_client_state_is_rejected(tmp_path):
    mock = GraphMock()
    app, _, fake = graph_app(tmp_path, mock)
    client = TestClient(app, base_url="https://testserver")
    bad = {"value": [{**NOTIFICATION["value"][0], "clientState": "guessed"}]}
    r = client.post("/webhooks/microsoft-graph", json=bad)
    assert r.status_code == 401
    assert mock.calls("GET", f"/messages/{MESSAGE_ID}") == [] and fake.calls == []
    assert rows(tmp_path, "SELECT count(*) FROM requests") == [(0,)]
    assert client.post("/webhooks/microsoft-graph", content=b"not json").status_code == 400
    big = b"{" + b" " * (1024 * 1024 + 10) + b"}"
    assert client.post("/webhooks/microsoft-graph", content=big).status_code == 413


def test_graph_notification_fetches_the_message_and_stores_it_once(tmp_path):
    mock = GraphMock()
    app, env, fake = graph_app(tmp_path, mock)
    client = TestClient(app, base_url="https://testserver")
    r = client.post("/webhooks/microsoft-graph", json=NOTIFICATION)
    assert r.status_code == 202 and r.content == b""
    assert len(mock.calls("GET", f"/messages/{MESSAGE_ID}")) == 1 and fake.calls == ["fake-model"]
    stored = rows(tmp_path, "SELECT id, source, external_id, from_email FROM requests")
    assert stored == [("R00001", "microsoft_graph", MESSAGE_ID, MESSAGE["from_email"])]
    assert rows(tmp_path, "SELECT bucket FROM pipeline_results") == [("ready",)]
    # Graph redelivers: the same notification again, in this process...
    assert client.post("/webhooks/microsoft-graph", json=NOTIFICATION).status_code == 202
    # ...and after a restart (the connector's in-memory memory is gone; the database still knows the id)
    app2 = create_app(environ=env, provider=fake, llm_settings=FAKE, connectors=graph_connectors(env, mock))
    assert TestClient(app2, base_url="https://testserver").post(
        "/webhooks/microsoft-graph", json=NOTIFICATION).status_code == 202
    assert rows(tmp_path, "SELECT count(*) FROM requests") == [(1,)]
    assert len(mock.calls("GET", f"/messages/{MESSAGE_ID}")) == 1 and fake.calls == ["fake-model"]


def test_webhooks_need_no_session_or_csrf_but_refuse_everything_when_not_configured(tmp_path, seeded_db):
    client = demo_client(tmp_path, seeded_db)  # demo mode: no real inputs
    assert client.post("/webhooks/microsoft-graph?validationToken=x").status_code == 503
    assert client.post("/webhooks/microsoft-graph", json=NOTIFICATION).status_code == 503
    assert client.post("/webhooks/web-form", json={"message": "hi"}).status_code == 503


# --- web form webhook --------------------------------------------------------------------------------

def form_body(**over) -> bytes:
    payload = {"id": "form-77", "name": MESSAGE["from_name"], "email": MESSAGE["from_email"],
               "subject": MESSAGE["subject"], "message": MESSAGE["body"], "submitted_at": "2026-09-07T07:42:00Z",
               "attachments": [{"name": "list.csv", "media_type": "text/csv",
                                "content_base64": base64.b64encode(b"pallets,4\n").decode()}], **over}
    return json.dumps(payload).encode()


def form_app(tmp_path, **extra):
    env = live_env(tmp_path, WEBFORM_WEBHOOK_SECRET=FORM_SECRET, **extra)
    fake = FakeProvider(script={"fake-model": [EXTRACTION]})
    return TestClient(create_app(environ=env, provider=fake, llm_settings=FAKE), base_url="https://testserver"), fake


def test_web_form_valid_submission_is_stored_and_processed(tmp_path):
    client, fake = form_app(tmp_path)
    body = form_body()
    r = client.post("/webhooks/web-form", content=body,
                    headers={"Content-Type": "application/json", **signed_headers(FORM_SECRET, body)})
    assert r.status_code == 202 and r.json() == {"status": "accepted", "id": "form-77"}
    assert rows(tmp_path, "SELECT source, external_id, from_email FROM requests") == [
        ("web_form", "form-77", MESSAGE["from_email"])]
    assert rows(tmp_path, "SELECT filename FROM attachments") == [("list.csv",)]
    assert fake.calls == ["fake-model"]
    again = client.post("/webhooks/web-form", content=body, headers=signed_headers(FORM_SECRET, body))
    assert again.status_code == 200 and again.json()["status"] == "duplicate"
    assert rows(tmp_path, "SELECT count(*) FROM requests") == [(1,)]


def test_web_form_rejects_bad_signatures_stale_timestamps_and_large_bodies(tmp_path):
    client, fake = form_app(tmp_path)
    body = form_body()
    assert client.post("/webhooks/web-form", content=body).status_code == 401  # unsigned
    wrong = signed_headers("another-secret", body)
    assert client.post("/webhooks/web-form", content=body, headers=wrong).status_code == 401
    tampered = signed_headers(FORM_SECRET, body)
    assert client.post("/webhooks/web-form", content=body + b" ", headers=tampered).status_code == 401
    stale = signed_headers(FORM_SECRET, body, timestamp=int(time.time()) - 3600)
    r = client.post("/webhooks/web-form", content=body, headers=stale)
    assert r.status_code == 401 and "replay window" in r.json()["detail"]
    huge = b"x" * (25 * 1024 * 1024 + 1)
    assert client.post("/webhooks/web-form", content=huge, headers=signed_headers(FORM_SECRET, huge)).status_code == 413
    bad_att = form_body(attachments=[{"name": "a", "content_base64": "%%%"}])
    assert client.post("/webhooks/web-form", content=bad_att,
                       headers=signed_headers(FORM_SECRET, bad_att)).status_code == 400
    assert rows(tmp_path, "SELECT count(*) FROM requests") == [(0,)] and fake.calls == []


def test_web_form_is_refused_when_its_secret_is_not_set(tmp_path):
    client = TestClient(create_app(environ=live_env(tmp_path)), base_url="https://testserver")
    body = form_body()
    r = client.post("/webhooks/web-form", content=body, headers=signed_headers("", body))
    assert r.status_code == 503 and "not configured" in r.json()["detail"]


# --- sending through the selected connectors ---------------------------------------------------------

def _approve_and_send(client, rid):
    token = csrf(client)
    assert act(client, rid, token, action="approved").status_code == 200
    return token, act(client, rid, token, action="quote_sent")


def test_graph_request_is_answered_as_a_reply_and_recorded_with_the_documented_payload(tmp_path):
    mock = GraphMock()
    export = tmp_path / "tms-export"
    app, _, _ = graph_app(tmp_path, mock, extra={"TMS_EXPORT_DIR": str(export)})
    client = TestClient(app, base_url="https://testserver")
    client.post("/webhooks/microsoft-graph", json=NOTIFICATION)
    live_login(client)
    status = client.get("/api/status").json()
    assert status["connectors"]["email"] == "microsoft_graph" and status["connectors"]["tms"] == "tms_file_export"
    assert status["simulated"] == {"email": False, "tms": False, "extraction": False, "mailbox": False}
    _, r = _approve_and_send(client, "R00001")
    assert r.status_code == 200, r.text
    replies = mock.calls("POST", f"/messages/{MESSAGE_ID}/reply")
    assert len(replies) == 1 and mock.calls("POST", "/sendMail") == []
    sent = json.loads(replies[0].content)["message"]
    assert sent["toRecipients"] == [{"emailAddress": {"address": MESSAGE["from_email"]}}]
    assert r.json()["quote"]["accept_url"] in sent["body"]["content"]
    envelope = json.loads((export / "Q-R00001.json").read_text())
    assert envelope["schema_version"] == "1" and envelope["event"] == "quote.approved"
    quote = envelope["quote"]
    assert set(quote) == TMS_PAYLOAD_KEYS and all(set(line) == COST_LINE_KEYS for line in quote["cost_lines"])
    assert quote["quote_id"] == "Q-R00001" and quote["customer"]["email"] == MESSAGE["from_email"]
    assert quote["service"] == "ftl" and quote["currency"] == "EUR" and quote["cost_lines"]
    assert r.json()["tms"]["ok"] is True


def test_quote_goes_through_stub_sender_and_stub_tms(tmp_path):
    sender, tms = RecordingSender(), RecordingTms()
    env = live_env(tmp_path)
    fake = FakeProvider(script={"fake-model": [EXTRACTION]})
    client = TestClient(create_app(environ=env, provider=fake, llm_settings=FAKE, email_sender=sender,
                                   tms_recorder=tms), base_url="https://testserver")
    live_login(client)
    rid = client.post("/api/requests", json={**MESSAGE, "external_id": "m-1"},
                      headers={"X-CSRF-Token": csrf(client)}).json()["id"]
    _, r = _approve_and_send(client, rid)
    assert r.status_code == 200 and len(sender.sent) == 1 and len(tms.quotes) == 1
    assert set(tms.quotes[0]) == TMS_PAYLOAD_KEYS
    assert all(set(line) == COST_LINE_KEYS for line in tms.quotes[0]["cost_lines"])


def test_sender_failure_leaves_the_quote_unsent_and_a_retry_sends_it(tmp_path):
    class Flaky:
        name = "flaky"

        def __init__(self):
            self.fail, self.sent = True, []

        def send(self, to, subject, body_text, *, reply_to_external_id=None, html=None):
            if self.fail:
                raise ConnectionError("mail server down")
            self.sent.append(to)
            from quote_desk.app.ports import SendResult
            return SendResult(ok=True, reference="m-1")

    sender, tms = Flaky(), RecordingTms()
    env = live_env(tmp_path)
    client = TestClient(create_app(environ=env, provider=FakeProvider(script={"fake-model": [EXTRACTION]}),
                                   llm_settings=FAKE, email_sender=sender, tms_recorder=tms),
                        base_url="https://testserver")
    live_login(client)
    token = csrf(client)
    rid = client.post("/api/requests", json=MESSAGE, headers={"X-CSRF-Token": token}).json()["id"]
    _, r = _approve_and_send(client, rid)
    assert r.status_code == 502 and "mail server down" in r.json()["detail"]
    rec = client.get(f"/api/requests/{rid}").json()
    assert [d["action"] for d in rec["decisions"]] == ["approved"] and rec["quote"] is None
    assert [(o["state"], o["sender"]) for o in rec["outbound"]] == [("failed", "flaky")]
    assert "mail server down" in rec["outbound"][0]["detail"] and tms.quotes == []
    sender.fail = False
    r = act(client, rid, token, action="quote_sent")
    assert r.status_code == 200 and sender.sent == [MESSAGE["from_email"]] and len(tms.quotes) == 1
    assert [o["state"] for o in client.get(f"/api/requests/{rid}").json()["outbound"]] == ["failed", "sent"]


def test_tms_failure_is_shown_and_can_be_retried(tmp_path):
    attempts = []

    def tms_server(request: httpx.Request) -> httpx.Response:
        attempts.append(request)
        return httpx.Response(400 if len(attempts) == 1 else 200)

    env = live_env(tmp_path, TMS_WEBHOOK_URL="https://tms.example.test/hook", TMS_WEBHOOK_SECRET="tms-secret")
    cs = build_connectors(env)
    cs.tms.http = httpx.Client(transport=httpx.MockTransport(tms_server))
    client = TestClient(create_app(environ=env, provider=FakeProvider(script={"fake-model": [EXTRACTION]}),
                                   llm_settings=FAKE, connectors=cs, email_sender=RecordingSender()),
                        base_url="https://testserver")
    live_login(client)
    token = csrf(client)
    rid = client.post("/api/requests", json=MESSAGE, headers={"X-CSRF-Token": token}).json()["id"]
    _, r = _approve_and_send(client, rid)
    assert r.status_code == 200 and r.json()["tms"]["ok"] is False  # the email went out; the TMS refused
    assert client.get(f"/api/requests/{rid}").json()["tms"][-1]["ok"] is False
    assert client.post(f"/api/requests/{rid}/tms-retry").status_code == 403  # CSRF still applies
    retry = client.post(f"/api/requests/{rid}/tms-retry", headers={"X-CSRF-Token": token})
    assert retry.status_code == 200 and retry.json()["tms"]["ok"] is True
    body = json.loads(attempts[-1].content)
    assert body["event"] == "quote.approved" and set(body["quote"]) == TMS_PAYLOAD_KEYS
    assert attempts[-1].headers["Idempotency-Key"] == f"quote-Q-{rid}"
    assert [t["ok"] for t in client.get(f"/api/requests/{rid}").json()["tms"]] == [False, True]
    again = client.post(f"/api/requests/{rid}/tms-retry", headers={"X-CSRF-Token": token})
    assert again.status_code == 409


# --- demo mode and status ------------------------------------------------------------------------------

def test_demo_mode_ignores_configured_real_connectors(tmp_path, seeded_db):
    real = {**GRAPH_ENV, "SMTP_HOST": "smtp.example.test", "SMTP_FROM": "desk@example.test",
            "TMS_WEBHOOK_URL": "https://tms.example.test/hook", "TMS_WEBHOOK_SECRET": "x",
            "WEBFORM_WEBHOOK_SECRET": FORM_SECRET, "QUOTE_DESK_PUBLIC_URL": "https://desk.example.test"}
    target = tmp_path / "demo.sqlite3"
    import shutil
    shutil.copy(seeded_db, target)
    app = create_app(environ={"QUOTE_DESK_DATABASE_URL": f"sqlite:///{target}", "QUOTE_DESK_DEMO": "1", **real})
    client = TestClient(app)
    assert app.state.connectors.graph is None and app.state.graph_keeper is None
    login(client)
    st = client.get("/api/status").json()
    assert st["simulated"] == {"email": True, "tms": True, "extraction": True, "mailbox": True}
    assert st["connectors"]["email"] == "simulated" and st["connectors"]["tms"] == "simulated"
    assert st["inputs"]["microsoft_graph"]["active"] is False and st["inputs"]["web_form"]["active"] is False
    assert "SMTP_HOST" in st["ignored_in_demo_mode"] and "GRAPH_CLIENT_SECRET" in st["ignored_in_demo_mode"]
    dumped = json.dumps(st)
    assert "secret-1" not in dumped and FORM_SECRET not in dumped and STATE not in dumped  # names only
    body = form_body()
    assert client.post("/webhooks/web-form", content=body, headers=signed_headers(FORM_SECRET, body)).status_code == 503


def test_status_explains_why_the_graph_subscription_is_not_managed(tmp_path):
    # outside demo mode the app refuses to start without QUOTE_DESK_PUBLIC_URL or with a non-local http:// one
    for extra, reason in (({"QUOTE_DESK_PUBLIC_URL": "http://localhost:8000"}, "not an https://"),):
        folder = tmp_path / reason[:8].replace(" ", "_")
        folder.mkdir()
        app, _, _ = graph_app(folder, GraphMock(), extra=extra)
        assert app.state.graph_keeper is None
        client = TestClient(app, base_url="https://testserver")
        live_login(client)
        st = client.get("/api/status").json()
        assert st["graph_subscription"]["managed"] is False and reason in st["graph_subscription"]["reason"]
        assert st["inputs"]["microsoft_graph"]["active"] is True


def test_bad_connector_settings_refuse_start_up_with_a_clear_message(tmp_path):
    from quote_desk.app import auth
    with pytest.raises(auth.StartupRefused, match="EMAIL_SENDER"):
        create_app(environ=live_env(tmp_path, EMAIL_SENDER="smtp"))


# --- Microsoft Graph subscription upkeep ----------------------------------------------------------------

def test_subscription_is_created_at_start_up_and_renewed_only_when_due(tmp_path):
    mock = GraphMock()
    app, env, _ = graph_app(tmp_path, mock, extra={"QUOTE_DESK_PUBLIC_URL": "https://desk.example.test"})
    keeper = app.state.graph_keeper
    assert keeper.notification_url == "https://desk.example.test/webhooks/microsoft-graph"
    with TestClient(app, base_url="https://testserver") as client:  # runs the lifespan: upkeep starts
        deadline = time.time() + 5
        while not mock.calls("POST", "/subscriptions") and time.time() < deadline:
            time.sleep(0.02)
        assert len(mock.calls("POST", "/subscriptions")) == 1
        while not keeper.status().get("ok") and time.time() < deadline:
            time.sleep(0.02)
        live_login(client)
        st = client.get("/api/status").json()["graph_subscription"]
        assert st["managed"] and st["last"]["ok"] and st["last"]["subscription_id"] == "sub-1"
    created = json.loads(mock.calls("POST", "/subscriptions")[0].content)
    assert created["clientState"] == STATE and created["changeType"] == "created"
    assert created["resource"] == f"users/{MAILBOX}/mailFolders('inbox')/messages"
    # a second process: not due yet, so it leaves Graph alone
    other = GraphSubscriptionKeeper(app.state.sessions, app.state.connectors.graph, keeper.notification_url, STATE)
    other.run_once()
    assert len(mock.calls("PATCH", "/subscriptions/sub-1")) == 0
    # a day later it renews the existing subscription (PATCH), it does not create a second one
    later = GraphSubscriptionKeeper(app.state.sessions, app.state.connectors.graph, keeper.notification_url, STATE,
                                    now=lambda: datetime.now(UTC) + timedelta(hours=25))
    assert later.run_once()["ok"]
    assert len(mock.calls("PATCH", "/subscriptions/sub-1")) == 1 and len(mock.calls("POST", "/subscriptions")) == 1


def test_subscription_upkeep_failure_is_logged_and_the_app_keeps_serving(tmp_path, caplog):
    mock = GraphMock()
    mock.fail_subscriptions = True
    app, _, _ = graph_app(tmp_path, mock, extra={"QUOTE_DESK_PUBLIC_URL": "https://desk.example.test"})
    with caplog.at_level("WARNING", logger="quote_desk.integrations"):
        result = app.state.graph_keeper.run_once(force=True)
    assert result["ok"] is False and "ConnectorError" in result["error"]
    assert any("subscription upkeep failed" in m for m in caplog.messages)
    client = TestClient(app, base_url="https://testserver")
    assert client.get("/healthz").json()["status"] == "ok"
    live_login(client)
    assert client.get("/api/status").json()["graph_subscription"]["last"]["ok"] is False


def test_only_one_process_holds_the_upkeep_lease(tmp_path):
    mock = GraphMock()
    app, _, _ = graph_app(tmp_path, mock, extra={"QUOTE_DESK_PUBLIC_URL": "https://desk.example.test"})
    from quote_desk.app.db import acquire_lease, release_lease
    assert acquire_lease(app.state.sessions, GraphSubscriptionKeeper.LEASE, "other-process", 60)
    result = app.state.graph_keeper.run_once(force=True)
    assert "skipped" in result and mock.calls("POST", "/subscriptions") == []
    release_lease(app.state.sessions, GraphSubscriptionKeeper.LEASE, "other-process")
    assert app.state.graph_keeper.run_once(force=True)["ok"]
