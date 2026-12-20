"""Regression tests for security and reliability behaviour:
script-data escaping, brand values read at use time, sends exactly once under concurrency, durable
inbound jobs and the Graph catch-up, implicit demo mode, quote validity, the value-against-quote check,
and smaller fixes. Offline: SQLite in tmp_path, the fake model provider, httpx.MockTransport.
"""
from __future__ import annotations

import base64
import csv
import io
import json
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from urllib.parse import parse_qs, unquote, urlparse

import httpx
import openpyxl
import pytest
from fastapi.testclient import TestClient

from quote_desk import citations, render
from quote_desk.app import auth, workflow
from quote_desk.app.db import utcnow
from quote_desk.app.main import create_app
from quote_desk.app.ports import SendResult
from quote_desk.connectors.smtp_email import SmtpEmailSender
from quote_desk.connectors.signing import signed_headers
from quote_desk.connectors.tms_generic import FileExportRecorder
from quote_desk.providers.fake import FakeProvider

from tests.test_app_integrations import (FAKE, GRAPH_ENV, MESSAGE_ID, GraphMock, graph_connectors, live_login,
                                         rows)
from tests.test_app_support import (EXTRACTION, LIVE_PASSWORD, LIVE_SECRET, MESSAGE, RecordingSender, act, csrf,
                                    demo_client, env_for, first_in_bucket, live_env, login, payload_of,
                                    restore_data_dir, seeded_db)  # noqa: F401
from tests.connectors.graph_fixtures import NOTIFICATION


def _csv_rows(path) -> list[dict]:
    with path.open(newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


HOSTILE = "<!--<script> x </script><script>alert(1)</script>     & > end"


def live_client(tmp_path, answers, sender=None, **env):
    fake = FakeProvider(script={"fake-model": list(answers)})
    app = create_app(environ=live_env(tmp_path, **env), provider=fake, llm_settings=FAKE,
                     email_sender=sender or RecordingSender())
    client = TestClient(app, base_url="https://testserver")
    assert login(client, "admin", LIVE_PASSWORD).status_code == 303
    return client


def intake(client, token, **fields):
    body = {"from_name": MESSAGE["from_name"], "from_email": MESSAGE["from_email"], "subject": MESSAGE["subject"],
            "body": MESSAGE["body"], "received_at": "2026-09-07T07:42:00", **fields}
    r = client.post("/api/requests", json=body, headers={"X-CSRF-Token": token})
    assert r.status_code == 201, r.text
    return r.json()


def xlsx_with(text: str) -> bytes:
    wb = openpyxl.Workbook()
    wb.active["A1"] = "Note"
    wb.active["B1"] = text
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def data_block(html: str) -> str:
    return re.search(r'<script id="desk-data" type="application/json">(.*?)</script>', html, re.S).group(1)


# --- data embedded in the page is safe against any email content ---------------------------------

def test_script_json_escapes_every_character_that_can_end_or_confuse_a_script_element():
    value = {"s": HOSTILE, "n": [1, 2.5, None, True]}
    text = render.script_json(value)
    assert json.loads(text) == value
    for bad in ("<", ">", "&", " ", " "):
        assert bad not in text


def test_hostile_subject_body_and_attachment_cannot_break_the_desk_page(tmp_path, seeded_db):
    client = demo_client(tmp_path, seeded_db)
    login(client)
    token = csrf(client)
    hostile_name = "<!--<script>報價.xlsx"
    att = {"filename": hostile_name, "content_base64": base64.b64encode(xlsx_with(HOSTILE)).decode()}
    rid = intake(client, token, subject="Quote " + HOSTILE, body="hello " + HOSTILE,
                 from_name="</script><b>x</b>", attachments=[att])["id"]
    html = client.get("/").text
    block = data_block(html)
    assert "<" not in block and ">" not in block and " " not in block and " " not in block
    data = json.loads(block)  # the JSON block round-trips
    rec = next(r for r in data["records"] if r["email"]["email_id"] == rid)
    assert rec["email"]["subject"] == "Quote " + HOSTILE and rec["email"]["body"] == "hello " + HOSTILE
    assert rec["email"]["from_name"] == "</script><b>x</b>"
    core = "<!--<script> x </script><script>alert(1)</script>"  # the parser folds the line separators to spaces
    # the page's list is slim (no parsed sheets); the request view's full record carries the cell
    full = client.get(f"/api/requests/{rid}").json()
    assert any(core in json.dumps(a, ensure_ascii=False) for a in full["attachments"])
    # the data element closes where it should: the application script follows it intact
    assert html.count("</script>") == 2 and html.index("const DATA = JSON.parse") > html.index("desk-data")
    assert payload_of(html)["records"]  # the helper the other tests use still reads it
    # the attachment downloads with its (sanitised) UTF-8 name: RFC 5987, not a 500
    r = client.get(f"/api/requests/{rid}/attachments/0")
    assert r.status_code == 200 and "filename*=UTF-8''" in r.headers["content-disposition"]
    assert unquote(r.headers["content-disposition"].split("UTF-8''")[1]).endswith("報價.xlsx")


def test_hostile_brand_values_are_escaped_on_every_page(tmp_path):
    """The Branding screen refuses HTML in names; a kit file placed by hand (QUOTE_DESK_BRAND_DIR or
    the saved kit folder) is not validated, so the pages must still escape it."""
    client = live_client(tmp_path, [])
    token = csrf(client)
    fields = {"company_name": "</script><script>alert(1)</script>", "short_name": "<!--x",
              "product_name": "Desk", "business_description": "a forwarder", "about_note": "</style><b>",
              "signoff": {"en": "</script>"}, "colors": {"light": {"accent": "red</style><script>alert(1)</script>"}}}
    kit = client.app.state.kit_dir
    kit.mkdir(parents=True, exist_ok=True)
    (kit / "brand.json").write_text(json.dumps(fields), encoding="utf-8")
    from quote_desk import brand, config
    config.BRAND_SAVED_DIR = kit
    brand.reload()
    desk = client.get("/").text
    assert "<script>alert(1)</script>" not in desk and "&lt;/script&gt;&lt;script&gt;" in desk
    assert json.loads(data_block(desk))["meta"]["brand"]["company_name"] == fields["company_name"]
    for path in ("/admin/branding", "/admin/rate-sheets"):
        page = client.get(path).text
        assert "<script>alert(1)</script>" not in page
        # the CSRF token is embedded as JSON, not as HTML-escaped text inside a script
        assert re.search(r'const CSRF = "[A-Za-z0-9_-]+";', page)
    client.post("/logout", headers={"X-CSRF-Token": token})
    assert "<script>alert(1)</script>" not in client.get("/login").text


def test_page_substitution_is_single_pass():
    html = render.substitute("<a>__ONE__</a><b>__TWO__</b>", {"__ONE__": "__TWO__", "__TWO__": "two"})
    assert html == "<a>__TWO__</a><b>two</b>"


# --- brand values read at use time ---------------------------------------------------------------

def _missing_pickup():
    return {k: v for k, v in EXTRACTION.items() if k != "pickup_date"}


def test_clarification_uses_the_sign_off_of_the_kit_saved_through_the_api(tmp_path):
    sender = RecordingSender()
    client = live_client(tmp_path, [_missing_pickup(), _missing_pickup()], sender=sender)
    token = csrf(client)
    before = intake(client, token)
    assert before["bucket"] == "missing_info"
    fields = {"company_name": "Neutral Freight", "short_name": "Neutral", "product_name": "Quote Desk",
              "business_description": "a forwarder", "about_note": "",
              "signoff": {"en": "Neutral Freight · Quotes team"}}
    assert client.post("/api/brand", data={"fields": json.dumps(fields)},
                       headers={"X-CSRF-Token": token}).status_code == 200
    after = intake(client, token, subject="Second request")
    new = client.get(f"/api/requests/{after['id']}").json()["assessment"]["clarification"]
    assert new["body"].endswith("Neutral Freight · Quotes team")
    # a draft made before the change shows and sends the new sign-off too
    old = client.get(f"/api/requests/{before['id']}").json()["assessment"]["clarification"]
    assert old["body"].endswith("Neutral Freight · Quotes team")
    assert act(client, before["id"], token, action="clarification_sent").status_code == 200
    assert sender.sent[-1]["body"].endswith("Neutral Freight · Quotes team")


def test_extraction_prompt_reads_the_company_name_at_call_time(tmp_path):
    from quote_desk import brand, config, extract
    kit = tmp_path / "kit"
    kit.mkdir()
    (kit / "brand.json").write_text(json.dumps({"company_name": "Kit Company", "business_description": "a carrier"}))
    config.BRAND_SAVED_DIR = kit
    brand.reload()
    assert "Kit Company, a carrier" in extract.instructions() and extract.INSTRUCTIONS == extract.instructions()


# --- exactly one send per approval under concurrency ----------------------------------------

class SlowSender(RecordingSender):
    def __init__(self):
        super().__init__()
        self.lock = threading.Lock()

    def send(self, to, subject, body_text, *, reply_to_external_id=None, html=None):
        time.sleep(0.3)  # a slow SMTP server or Graph call: the window in which a second click arrives
        with self.lock:
            self.sent.append({"to": to, "subject": subject, "body": body_text})
            return SendResult(ok=True, reference=f"msg-{len(self.sent)}")


def test_parallel_sends_of_one_approval_send_exactly_once(tmp_path, seeded_db):
    sender = SlowSender()
    client = demo_client(tmp_path, seeded_db, email_sender=sender)
    login(client)
    token = csrf(client)
    rid = first_in_bucket(client, "ready", "groupage")["email"]["email_id"]
    assert act(client, rid, token, action="approved").status_code == 200
    with ThreadPoolExecutor(6) as pool:
        codes = sorted(pool.map(lambda _: act(client, rid, token, action="quote_sent").status_code, range(6)))
    assert codes.count(200) == 1 and set(codes) <= {200, 409}, codes
    assert len(sender.sent) == 1
    engine_rows = client.app.state.sessions
    from quote_desk.app.db import Quote, SendClaim
    with engine_rows() as s:
        assert s.query(Quote).filter_by(request_id=rid).count() == 1
        assert [c.state for c in s.query(SendClaim).filter_by(request_id=rid)] == ["sent"]


def test_the_server_answers_health_checks_while_a_send_is_in_progress(tmp_path, seeded_db):
    sender = SlowSender()
    client = demo_client(tmp_path, seeded_db, email_sender=sender)
    login(client)
    token = csrf(client)
    rid = first_in_bucket(client, "ready", "groupage")["email"]["email_id"]
    act(client, rid, token, action="approved")
    with TestClient(client.app) as shared:  # one event loop for both requests, as in uvicorn
        shared.cookies = client.cookies
        with ThreadPoolExecutor(2) as pool:
            send = pool.submit(lambda: act(shared, rid, token, action="quote_sent"))
            time.sleep(0.05)
            started = time.monotonic()
            assert shared.get("/healthz").status_code == 200
            assert time.monotonic() - started < 0.25  # not held behind the 0.3 s send
            assert send.result().status_code == 200


# --- Graph messages are never lost ---------------------------------------------------------------

class FlakyGraph(GraphMock):
    """GraphMock whose message fetch fails `fail` times with a 500, and which lists inbox messages."""

    def __init__(self, fail=0, listing=None):
        super().__init__()
        self.fail = fail
        self.listing = listing or []

    def __call__(self, request):
        path = request.url.path
        if request.method == "GET" and path.endswith(f"/messages/{MESSAGE_ID}") and self.fail > 0:
            self.requests.append(request)
            self.fail -= 1
            return httpx.Response(500, json={"error": {"code": "InternalServerError"}})
        if request.method == "GET" and path.endswith("/mailFolders/inbox/messages"):
            self.requests.append(request)
            page = int(parse_qs(urlparse(str(request.url)).query).get("page", ["0"])[0])
            body = {"value": self.listing[page]}
            if page + 1 < len(self.listing):
                body["@odata.nextLink"] = f"https://graph.microsoft.com/v1.0/users/x/mailFolders/inbox/messages?page={page + 1}"
            return httpx.Response(200, json=body)
        return super().__call__(request)


def flaky_app(tmp_path, mock, answers=1, **extra):
    env = live_env(tmp_path, **GRAPH_ENV, **extra)
    fake = FakeProvider(script={"fake-model": [EXTRACTION] * answers})
    cs = graph_connectors(env, mock)
    cs.graph._sleep = lambda _s: None
    return create_app(environ=env, provider=fake, llm_settings=FAKE, connectors=cs), env, fake, cs


def test_failed_graph_fetch_is_kept_as_a_job_and_retried_until_stored(tmp_path):
    mock = FlakyGraph(fail=1)
    app, _, _, _ = flaky_app(tmp_path, mock)
    client = TestClient(app, base_url="https://testserver")
    assert client.post("/webhooks/microsoft-graph", json=NOTIFICATION).status_code == 202
    assert rows(tmp_path, "SELECT count(*) FROM requests") == [(0,)]
    assert rows(tmp_path, "SELECT state, attempts FROM inbound_jobs") == [("pending", 1)]
    # Graph redelivers: still not stored, so it is not skipped as "seen", and no second job is made
    assert client.post("/webhooks/microsoft-graph", json=NOTIFICATION).status_code == 202
    assert rows(tmp_path, "SELECT count(*) FROM inbound_jobs") == [(1,)]
    jobs = app.state.inbound_jobs
    jobs._now = lambda: utcnow() + timedelta(hours=2)  # the backoff has passed
    assert jobs.run_due() == 1
    assert rows(tmp_path, "SELECT source, external_id FROM requests") == [("microsoft_graph", MESSAGE_ID)]
    assert rows(tmp_path, "SELECT state, request_id FROM inbound_jobs") == [("done", "R00001")]


def test_jobs_back_off_and_give_up_after_the_maximum_attempts(tmp_path):
    mock = FlakyGraph(fail=100)
    app, _, _, _ = flaky_app(tmp_path, mock)
    client = TestClient(app, base_url="https://testserver")
    client.post("/webhooks/microsoft-graph", json=NOTIFICATION)
    jobs = app.state.inbound_jobs
    first = rows(tmp_path, "SELECT next_attempt_at FROM inbound_jobs")[0][0]
    offset = timedelta()
    for _ in range(jobs.max_attempts):
        offset += timedelta(hours=2)
        jobs._now = lambda o=offset: utcnow() + o
        jobs.run_due()
    state, attempts, error = rows(tmp_path, "SELECT state, attempts, last_error FROM inbound_jobs")[0]
    assert state == "failed" and attempts == jobs.max_attempts and "500" in error
    assert first is not None
    live_login(client)
    assert client.get("/api/status").json()["inbound_jobs"]["counts"] == {"failed": 1}


def test_unfinished_job_is_resumed_at_start_up(tmp_path):
    mock = FlakyGraph(fail=1)
    app, env, fake, cs = flaky_app(tmp_path, mock)
    TestClient(app, base_url="https://testserver").post("/webhooks/microsoft-graph", json=NOTIFICATION)
    # the process died while it held the job: running, lease expired
    from sqlalchemy import update
    from quote_desk.app.db import InboundJob
    with app.state.sessions() as s:
        s.execute(update(InboundJob).values(state="running", lease_until=utcnow() - timedelta(minutes=1)))
        s.commit()
    app2 = create_app(environ=env, provider=fake, llm_settings=FAKE, connectors=cs)
    with TestClient(app2, base_url="https://testserver"):  # lifespan: jobs resume
        deadline = time.time() + 5
        while rows(tmp_path, "SELECT count(*) FROM requests") == [(0,)] and time.time() < deadline:
            time.sleep(0.05)
    assert rows(tmp_path, "SELECT external_id FROM requests") == [(MESSAGE_ID,)]
    assert rows(tmp_path, "SELECT state FROM inbound_jobs") == [("done",)]


def test_catch_up_lists_recent_inbox_messages_and_queues_only_new_ones(tmp_path):
    listing = [[{"id": MESSAGE_ID, "receivedDateTime": "2026-09-07T07:42:00Z"}],
               [{"id": MESSAGE_ID, "receivedDateTime": "2026-09-07T07:42:00Z"}]]  # page 2 repeats it
    mock = FlakyGraph(listing=listing)
    app, _, _, cs = flaky_app(tmp_path, mock, answers=1)
    jobs = app.state.inbound_jobs
    since = datetime(2026, 9, 7, tzinfo=timezone.utc)
    assert jobs.catch_up(cs.readers["microsoft_graph"], since) == 1
    calls = [r for r in mock.requests if r.url.path.endswith("/mailFolders/inbox/messages")]
    assert len(calls) == 2  # followed @odata.nextLink
    q = parse_qs(urlparse(str(calls[0].url)).query)
    assert calls[0].url.path == f"/v1.0/users/{GRAPH_ENV['GRAPH_MAILBOX']}/mailFolders/inbox/messages"
    assert q["$filter"] == ["receivedDateTime ge 2026-09-07T00:00:00Z"]
    assert q["$orderby"] == ["receivedDateTime asc"] and q["$top"] == ["100"] and q["$select"] == ["id,receivedDateTime"]
    assert jobs.run_due() == 1
    # a second catch-up finds it stored: nothing is queued again
    assert jobs.catch_up(cs.readers["microsoft_graph"], since) == 0
    assert rows(tmp_path, "SELECT count(*) FROM requests") == [(1,)]


def test_catch_up_runs_after_each_subscription_renewal(tmp_path):
    mock = FlakyGraph(listing=[[{"id": MESSAGE_ID}]])
    app, _, _, _ = flaky_app(tmp_path, mock, QUOTE_DESK_PUBLIC_URL="https://desk.example.test")
    assert app.state.graph_keeper.run_once(force=True)["ok"]
    assert any(r.url.path.endswith("/mailFolders/inbox/messages") for r in mock.requests)
    assert rows(tmp_path, "SELECT external_id FROM requests") == [(MESSAGE_ID,)]


def test_web_form_submission_is_stored_as_a_job_before_it_is_processed(tmp_path, monkeypatch):
    secret = "form-secret-0123456789"
    env = live_env(tmp_path, WEBFORM_WEBHOOK_SECRET=secret)
    fake = FakeProvider(script={"fake-model": [EXTRACTION]})
    app = create_app(environ=env, provider=fake, llm_settings=FAKE)
    client = TestClient(app, base_url="https://testserver")
    pipeline = app.state.pipeline
    real = pipeline.process_request
    calls = {"n": 0}

    def fail_once(*a, **k):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("database briefly unavailable")
        return real(*a, **k)
    monkeypatch.setattr(pipeline, "process_request", fail_once)
    body = json.dumps({"id": "form-9", "name": "Pat", "email": "pat@customer.test", "message": MESSAGE["body"]}).encode()
    r = client.post("/webhooks/web-form", content=body, headers=signed_headers(secret, body))
    assert r.status_code == 202
    assert rows(tmp_path, "SELECT state, attempts FROM inbound_jobs") == [("pending", 1)]
    # the same submission again is a duplicate of the queued job
    r = client.post("/webhooks/web-form", content=body, headers=signed_headers(secret, body))
    assert r.status_code == 200 and r.json()["status"] == "duplicate"
    app.state.inbound_jobs._now = lambda: utcnow() + timedelta(hours=1)
    assert app.state.inbound_jobs.run_due() == 1
    assert rows(tmp_path, "SELECT source, external_id FROM requests") == [("web_form", "form-9")]


# --- implicit demo mode never swallows a real configuration ---------------------------------------

@pytest.mark.parametrize("variable", ["GRAPH_TENANT_ID", "SMTP_HOST", "TMS_WEBHOOK_URL", "QUOTE_DESK_ADMIN_PASSWORD"])
def test_implicit_demo_mode_refuses_real_settings_without_a_provider(tmp_path, variable):
    with pytest.raises(auth.StartupRefused) as e:
        create_app(environ=env_for(tmp_path, **{variable: "x"}))
    assert variable in str(e.value) and "QUOTE_DESK_DEMO=1" in str(e.value)
    assert "QUOTE_DESK_LLM_PROVIDER" in str(e.value)


def test_explicit_demo_mode_with_real_settings_still_starts(tmp_path, seeded_db):
    client = demo_client(tmp_path, seeded_db)  # QUOTE_DESK_DEMO=1
    assert client.get("/healthz").json() == {"status": "ok"}


def test_demo_banner_on_every_page(tmp_path, seeded_db):
    client = demo_client(tmp_path, seeded_db)
    assert "Demo mode." in client.get("/login").text
    login(client)
    for path in ("/admin/branding", "/admin/rate-sheets"):
        assert "Demo mode." in client.get(path).text
    assert "Demo · synthetic data" in client.get("/").text  # the desk header tag, on every desk view
    token = csrf(client)
    rid = first_in_bucket(client, "ready", "groupage")["email"]["email_id"]
    act(client, rid, token, action="approved")
    url = act(client, rid, token, action="quote_sent").json()["quote"]["accept_url"]
    assert "Demo mode." in TestClient(client.app).get(urlparse(url).path).text


def test_no_demo_banner_outside_demo_mode(tmp_path):
    client = live_client(tmp_path, [])
    assert "Demo mode." not in client.get("/admin/branding").text


# --- expired quotes and expired rate rows --------------------------------------------------------

def test_stale_reasons_cover_validity_and_expired_rate_rows():
    draft = {"status": "priced", "valid_until": "2026-09-21",
             "cost_lines": [{"sheet": "road.csv", "row": 4, "valid_to": "2026-09-30"},
                            {"sheet": "fees.csv", "row": 2, "valid_to": "2026-12-31"}]}
    assert workflow.stale_reasons(draft, date(2026, 9, 20)) == []
    assert workflow.stale_reasons(draft, date(2026, 9, 25)) == ["the quote was valid until 2026-09-21"]
    later = workflow.stale_reasons({**draft, "valid_until": "2026-12-31"}, date(2026, 10, 2))
    assert later == ["priced from rate rows that have expired: road.csv row 4 (valid to 2026-09-30)"]


def test_expired_quote_cannot_be_approved_or_sent_and_can_be_repriced(tmp_path, monkeypatch):
    sender = RecordingSender()
    client = live_client(tmp_path, [EXTRACTION], sender=sender)
    token = csrf(client)
    rid = intake(client, token)["id"]
    assert act(client, rid, token, action="approved").status_code == 200  # 8 Sep: valid until 21 Sep
    monkeypatch.setattr(workflow, "today", lambda: date(2026, 9, 25))
    r = act(client, rid, token, action="quote_sent")
    assert r.status_code == 409 and "valid until 2026-09-21" in r.json()["detail"] and sender.sent == []
    rec = client.get(f"/api/requests/{rid}").json()
    assert rec["stale"] == ["the quote was valid until 2026-09-21"]
    assert act(client, rid, token, action="approved").status_code == 409
    r = client.post(f"/api/requests/{rid}/reprice", headers={"X-CSRF-Token": token})
    assert r.status_code == 200, r.text
    # 25 Sep + 14 days = 9 Oct, but road validity is capped at the rate rows' end (30 Sep)
    assert r.json()["assessment"]["draft"]["valid_until"] == "2026-09-30" and r.json()["stale"] == []
    # the old approval was given on the old price: it is void
    r = act(client, rid, token, action="quote_sent")
    assert r.status_code == 409 and "approve the quote first" in r.json()["detail"]
    assert act(client, rid, token, action="approved").status_code == 200
    assert act(client, rid, token, action="quote_sent").status_code == 200 and len(sender.sent) == 1
    actions = [d["action"] for d in client.get(f"/api/requests/{rid}").json()["decisions"]]
    assert actions == ["approved", "repriced", "approved", "quote_sent"]


def test_demo_mode_skips_the_validity_check(tmp_path, seeded_db, monkeypatch):
    monkeypatch.setattr(workflow, "today", lambda: date(2030, 1, 1))
    client = demo_client(tmp_path, seeded_db)
    login(client)
    token = csrf(client)
    rid = first_in_bucket(client, "ready", "groupage")["email"]["email_id"]
    assert act(client, rid, token, action="approved").status_code == 200
    assert act(client, rid, token, action="quote_sent").status_code == 200
    assert client.post(f"/api/requests/{rid}/reprice", headers={"X-CSRF-Token": token}).status_code == 409


# --- numeric values must be derivable from their quote ---------------------------------------------

def _check(field: str, value, quote: str) -> dict:
    email = {"email_id": "x", "subject": "", "body": quote}
    return citations.check({field: {"value": value, "source": "body", "quote": quote}}, email, [])[field]


def test_numeric_value_must_be_derivable_from_its_quote():
    assert _check("gross_weight_kg", 86000, "Gross weight: 8.6 t") == {
        "status": "unconfirmed", "matched_source": "body", "reason": citations.VALUE_NOT_IN_QUOTE}
    assert _check("gross_weight_kg", 8600, "Gross weight: 8.6 t")["status"] == "confirmed"
    assert _check("gross_weight_kg", 20138, "Bruttogewicht 20.138 kg")["status"] == "confirmed"
    assert _check("gross_weight_kg", 8000, "peso lordo 8,0 t")["status"] == "confirmed"
    assert _check("volume_cbm", 2.4, "Volumen: 2,4 cbm")["status"] == "confirmed"
    assert _check("pieces", 12, "Pallets: 4")["status"] == "unconfirmed"
    assert _check("pieces", 1, "one pallet")["status"] == "confirmed"  # a count of 1 needs no digit
    dims = [{"count": 2, "length_cm": 120, "width_cm": 80, "height_cm": 150}]
    assert _check("dimensions", dims, "2 pallets 1.2 x 0.8 x 1.5 m")["status"] == "confirmed"
    assert _check("dimensions", dims, "2 pallets 1.2 x 0.8 x 1.6 m")["status"] == "unconfirmed"
    assert _check("dimensions", [{**dims[0], "count": 6}], "E5=120, F5=80, G5=150")["status"] == "unconfirmed"
    assert _check("containers", [{"type": "40HC", "count": 2}], "2 x 40' HC")["status"] == "confirmed"


def test_inconsistent_weight_keeps_a_request_out_of_ready(tmp_path):
    wrong = {**EXTRACTION, "gross_weight_kg": {"value": 86000.0, "source": "body", "quote": "Gross weight: 8.6 t"}}
    client = live_client(tmp_path, [wrong])
    rec = client.get(f"/api/requests/{intake(client, csrf(client))['id']}").json()
    assert rec["checks"]["gross_weight_kg"]["status"] == "unconfirmed"
    assert rec["assessment"]["draft"] is None or "86000" not in json.dumps(rec["assessment"]["draft"])


# --- senior approval is audited with the margin and the floor -------------------------------------

def test_senior_approval_audit_records_margin_and_floor(tmp_path, seeded_db):
    client = demo_client(tmp_path, seeded_db)
    login(client)
    token = csrf(client)
    rid = first_in_bucket(client, "ready", "groupage")["email"]["email_id"]
    assert act(client, rid, token, action="escalated", margin_pct="0").status_code == 200
    assert act(client, rid, token, action="senior_approved", margin_pct="0").status_code == 400  # needs a note
    assert act(client, rid, token, action="senior_approved", margin_pct="0", note="loss leader").status_code == 200
    entry = next(e for e in client.get("/api/audit", params={"request_id": rid}).json()["entries"]
                 if e["action"] == "decision:senior_approved")
    assert entry["actor"] == "admin"
    assert entry["detail"]["margin"] == "0" and entry["detail"]["floor"] == "0.08"
    assert entry["detail"]["below_floor"] is True and "price_eur" in entry["detail"]


# --- smaller fixes ---------------------------------------------------------------------------------------

def test_csv_export_neutralises_formulas(tmp_path):
    quote = {"quote_id": "Q-1", "request_id": "r1", "customer": {"name": "=HYPERLINK(\"http://x\")", "email": "@x"},
             "origin": "+Hamburg", "destination": "-Milan", "cost_eur": "1", "price_eur": "2",
             "cost_lines": [{"label": "=1+1", "amount_eur": "2"}]}
    FileExportRecorder(tmp_path).record_quote(quote)
    head = _csv_rows(tmp_path / "quote_headers.csv")[0]
    assert head["customer_name"].startswith("'=") and head["customer_email"] == "'@x"
    assert head["origin"] == "'+Hamburg" and head["destination"] == "'-Milan" and head["price_eur"] == "2"
    assert _csv_rows(tmp_path / "quote_cost_lines.csv")[0]["label"] == "'=1+1"


def test_changing_the_password_ends_existing_sessions(tmp_path):
    env = live_env(tmp_path)
    client = TestClient(create_app(environ=env), base_url="https://testserver")
    login(client, "admin", LIVE_PASSWORD)
    assert client.get("/api/status").status_code == 200
    other = TestClient(create_app(environ={**env, "QUOTE_DESK_ADMIN_PASSWORD": "another-long-password"}),
                       base_url="https://testserver")
    other.cookies = client.cookies  # the same signed cookie, same secret key
    assert other.get("/api/status").status_code == 401


def test_short_secret_key_and_default_database_password_are_refused(tmp_path):
    with pytest.raises(auth.StartupRefused, match="at least 32 characters"):
        create_app(environ={**live_env(tmp_path), "QUOTE_DESK_SECRET_KEY": "short"})
    env = {**live_env(tmp_path), "QUOTE_DESK_DATABASE_URL": "postgresql+psycopg://quote_desk:quote_desk@db/quote_desk"}
    with pytest.raises(auth.StartupRefused, match="default database password"):
        create_app(environ=env)
    assert len(LIVE_SECRET) >= 32


def test_smtp_implicit_tls_on_port_465():
    made = []

    class FakeSSL:
        def __init__(self, host, port, timeout=None, context=None):
            self.calls = []
            made.append((host, port, context is not None, self))

        def ehlo(self): self.calls.append("ehlo")
        def starttls(self, context=None): self.calls.append("starttls")
        def login(self, u, p): self.calls.append("login")
        def send_message(self, msg): self.calls.append("send")
        def quit(self): raise OSError("connection reset after the message was accepted")
        def close(self): self.calls.append("close")

    sender = SmtpEmailSender("smtp.example.test", 465, "u", "p", "q@desk.test", smtp_factory=FakeSSL)
    assert sender.security == "ssl"
    res = sender.send("c@customer.test", "s", "b")
    host, port, has_context, conn = made[0]
    assert res.ok and (host, port, has_context) == ("smtp.example.test", 465, True)
    assert conn.calls == ["ehlo", "login", "send", "close"]  # no STARTTLS; a failing QUIT is not a failed send
    assert SmtpEmailSender("h", 587, "", "", "q@desk.test").security == "starttls"


def test_server_page_hides_offline_only_views(tmp_path, seeded_db):
    client = demo_client(tmp_path, seeded_db)
    login(client)
    html = client.get("/").text
    assert json.loads(data_block(html))["metrics"] is None
    for word in ("held-out", "held out", "Luna"):
        assert word not in html
