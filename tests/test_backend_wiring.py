"""Server wiring: explicit simulation outside demo mode, the reprocess and re-price routes, start-up
recovery, the Graph webhook counters in /api/status, threading headers and internetMessageId
de-duplication, and the clarification round trip (a reopened request reads the customer's reply).

Offline: SQLite in tmp_path, the fake model provider, no network, no key.
"""
from __future__ import annotations

import json
import time
from datetime import date, timedelta

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from quote_desk import citations, config, rules
from quote_desk.app import auth, db
from quote_desk.app.integrations import pipeline_message
from quote_desk.app.main import create_app
from quote_desk.app.pipeline import IncomingAttachment, Pipeline, email_dict
from quote_desk.connectors import build_connectors
from quote_desk.connectors.base import EventReference
from quote_desk.connectors.microsoft_graph import GraphClient, GraphMailbox
from quote_desk.extract import build_content, instructions
from quote_desk.providers.fake import FakeProvider
from quote_desk.schema import Extraction
from tests.connectors.graph_fixtures import TOKEN_OK
from tests.test_app_support import (
    EXTRACTION,
    LIVE_PASSWORD,
    MESSAGE,
    RecordingSender,
    RecordingTms,
    act,
    csrf,
    live_env,  # noqa: F401
    login,
    restore_data_dir,
)

FAKE = config.LLMSettings("fake", "fake-model", None, None)


# --- 1d. outside demo mode a simulated sender or TMS must be chosen explicitly -------------------------------

def test_live_start_without_an_email_sender_is_refused_with_a_clear_message(tmp_path):
    env = live_env(tmp_path)
    del env["EMAIL_SENDER"]
    with pytest.raises(auth.StartupRefused, match="no email sender is configured.*EMAIL_SENDER=simulated"):
        create_app(environ=env)


def test_live_start_without_a_tms_target_is_refused_with_a_clear_message(tmp_path):
    env = live_env(tmp_path)
    del env["TMS_PROVIDER"]
    with pytest.raises(auth.StartupRefused, match="no TMS target is configured.*TMS_PROVIDER=simulated"):
        create_app(environ=env)


def test_explicit_simulation_opt_in_starts_and_is_reported(tmp_path):
    env = live_env(tmp_path)
    assert env["EMAIL_SENDER"] == "simulated" and env["TMS_PROVIDER"] == "simulated"
    client = TestClient(create_app(environ=env), base_url="https://testserver")
    assert login(client, "admin", LIVE_PASSWORD).status_code == 303
    st = client.get("/api/status").json()
    assert st["simulated"]["email"] is True and st["simulated"]["tms"] is True


# --- 1a / 1b. reprocess and re-price routes ---------------------------------------------------------------

def _live(tmp_path, answers):
    fake = FakeProvider(script={"fake-model": list(answers)})
    app = create_app(environ=live_env(tmp_path), provider=fake, llm_settings=FAKE,
                     email_sender=RecordingSender(), tms_recorder=RecordingTms())
    client = TestClient(app, base_url="https://testserver")
    assert login(client, "admin", LIVE_PASSWORD).status_code == 303
    return client, csrf(client), fake


def _post(client, token, message):
    r = client.post("/api/requests", json=message, headers={"X-CSRF-Token": token})
    assert r.status_code == 201, r.text
    return r.json()["id"]


def test_reprocess_is_refused_after_a_decision_with_the_reason(tmp_path):
    client, token, _ = _live(tmp_path, [EXTRACTION, EXTRACTION])
    rid = _post(client, token, MESSAGE)
    assert act(client, rid, token, action="rejected").status_code == 200
    r = client.post(f"/api/requests/{rid}/reprocess", headers={"X-CSRF-Token": token})
    assert r.status_code == 409 and "already decided" in r.json()["detail"]


def test_reprice_refused_by_the_desk_is_a_409(tmp_path, monkeypatch):
    from quote_desk.app import workflow
    client, token, _ = _live(tmp_path, [EXTRACTION])
    rid = _post(client, token, MESSAGE)
    desk = client.app.state.desk
    monkeypatch.setattr(desk, "stale", lambda draft: ["the rate row has ended"])

    def refuse(*a, **k):
        raise workflow.ActionRefused("another decision was recorded on this request at the same moment")
    monkeypatch.setattr(desk, "record_repriced", refuse)
    r = client.post(f"/api/requests/{rid}/reprice", headers={"X-CSRF-Token": token})
    assert r.status_code == 409 and "same moment" in r.json()["detail"]


def test_reprice_records_the_repriced_decision_in_sequence(tmp_path, monkeypatch):
    client, token, _ = _live(tmp_path, [EXTRACTION])
    rid = _post(client, token, MESSAGE)
    assert act(client, rid, token, action="escalated").status_code == 200
    monkeypatch.setattr(client.app.state.desk, "stale", lambda draft: ["the rate row has ended"])
    r = client.post(f"/api/requests/{rid}/reprice", headers={"X-CSRF-Token": token})
    assert r.status_code == 200, r.text
    assert [(d["action"]) for d in r.json()["decisions"]] == ["escalated", "repriced"]
    with db.make_sessionmaker(client.app.state.engine)() as s:
        assert [d.seq for d in s.scalars(select(db.Decision).where(db.Decision.request_id == rid)
                                         .order_by(db.Decision.id))] == [1, 2]


# --- 1c. start-up recovery -------------------------------------------------------------------------------

def test_start_up_runs_requests_left_without_a_result_again(tmp_path):
    env = live_env(tmp_path)
    app = create_app(environ=env, provider=FakeProvider(script={"fake-model": [EXTRACTION]}), llm_settings=FAKE)
    sessions = db.make_sessionmaker(app.state.engine)
    with sessions() as s:
        s.add(db.Request(id="R00009", source="web_form", external_id="w-9", received_at="2026-09-07 07:42",
                         from_email=MESSAGE["from_email"], subject=MESSAGE["subject"], body=MESSAGE["body"],
                         message={}, created_at=db.utcnow() - timedelta(hours=1)))
        s.commit()
    with TestClient(app, base_url="https://testserver"):  # runs the lifespan
        deadline = time.time() + 5
        while time.time() < deadline:
            with sessions() as s:
                if s.get(db.PipelineResult, "R00009") is not None:
                    break
            time.sleep(0.02)
    with sessions() as s:
        assert s.get(db.PipelineResult, "R00009").status == "ok"


# --- 1e. Graph webhook counters in /api/status ------------------------------------------------------------

def test_status_reports_rejected_graph_notifications(tmp_path):
    env = live_env(tmp_path, GRAPH_TENANT_ID="t", GRAPH_CLIENT_ID="c", GRAPH_CLIENT_SECRET="s",
                   GRAPH_MAILBOX="quotes@shared.test", GRAPH_WEBHOOK_CLIENT_STATE="s3cret-state")
    cs = build_connectors(env)
    cs.graph.http = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(404)))
    client = TestClient(create_app(environ=env, connectors=cs), base_url="https://testserver")
    bad = {"value": [{"clientState": "guessed", "changeType": "created", "resource": "x/messages/m1",
                      "resourceData": {"id": "m1"}}]}
    assert client.post("/webhooks/microsoft-graph", json=bad).status_code == 401
    assert login(client, "admin", LIVE_PASSWORD).status_code == 303
    hook = client.get("/api/status").json()["graph_subscription"]["webhook"]
    assert hook["client_state_rejections"] == 1 and hook["last_client_state_rejection_at"]


# --- 2a. threading headers reach the rules ------------------------------------------------------------------

def test_graph_threading_headers_are_passed_to_the_rules(tmp_path):
    def graph(request: httpx.Request) -> httpx.Response:
        if request.url.host == "login.microsoftonline.com":
            return httpx.Response(200, json=TOKEN_OK)
        assert "internetMessageHeaders" in request.url.params["$select"]
        return httpx.Response(200, json={
            "id": "m2", "subject": "Re: details", "receivedDateTime": "2026-09-08T07:42:00Z",
            "internetMessageId": "<reply-1@customer.test>", "hasAttachments": False,
            "body": {"contentType": "text", "content": "Weight 500 kg"},
            "from": {"emailAddress": {"name": "Pat", "address": "pat@customer.test"}},
            "internetMessageHeaders": [{"name": "In-Reply-To", "value": "<orig-1@customer.test>"},
                                       {"name": "References", "value": "<a@x.test> <orig-1@customer.test>"},
                                       {"name": "X-Other", "value": "ignored"}]})
    client = GraphClient("t", "c", "s", "quotes@shared.test", http=httpx.Client(transport=httpx.MockTransport(graph)))
    msg = GraphMailbox(client).fetch(EventReference(source="microsoft_graph", external_id="m2"))
    message, _ = pipeline_message(msg, "quotes@shared.test")
    message["received_at"] = msg.received_at.isoformat()  # as integrations.ingest does
    assert message["in_reply_to"] == "<orig-1@customer.test>" and "<orig-1@customer.test>" in message["references"]

    engine = db.make_engine(f"sqlite:///{tmp_path / 'p.db'}")
    db.create_tables(engine)
    sessions = db.make_sessionmaker(engine)
    p = Pipeline(sessions, None)
    p.process_request(message, source="microsoft_graph", external_id="m2")
    with sessions() as s:
        email = email_dict(s.get(db.Request, "R00001"))
    assert email["internet_message_id"] == "<reply-1@customer.test>"
    assert email["in_reply_to"] == "<orig-1@customer.test>"
    parent = {"email_id": "P", "received_at": "2026-09-07 07:00", "from_email": "x@other.test", "subject": "Quote",
              "body": "", "internet_message_id": "<orig-1@customer.test>"}
    links = rules.link_emails({"P": parent, "R00001": email},
                              {"P": {"kind": "quote_request"}, "R00001": {"kind": "reply"}})
    assert links["R00001"]["parent"] == "P" and "In-Reply-To" in links["R00001"]["reason"]


# --- 2b. de-duplication on internetMessageId -------------------------------------------------------------------

def test_same_internet_message_id_under_another_graph_id_is_not_stored_twice(tmp_path):
    engine = db.make_engine(f"sqlite:///{tmp_path / 'p.db'}")
    db.create_tables(engine)
    sessions = db.make_sessionmaker(engine)
    p = Pipeline(sessions, None)
    msg = {**MESSAGE, "internet_message_id": "<orig-1@customer.test>"}
    first = p.process_request(msg, source="microsoft_graph", external_id="legacy-id")
    again = p.process_request(msg, source="microsoft_graph", external_id="immutable-id")
    assert again.request_id == first.request_id
    other_source = p.process_request(msg, source="web_form", external_id="f-1")
    assert other_source.request_id != first.request_id  # only the same source is the same message
    different = p.process_request({**msg, "internet_message_id": "<other@customer.test>"},
                                  source="microsoft_graph", external_id="another")
    assert different.request_id != first.request_id
    with sessions() as s:
        assert len(s.scalars(select(db.Request).where(db.Request.source == "microsoft_graph")).all()) == 2


# --- 2c. clarification round trip ------------------------------------------------------------------------------

PARENT = {**MESSAGE, "body": MESSAGE["body"].replace("Ready for pick-up: September 15\n", ""),
          "received_at": "2026-09-07T07:42:00"}
REPLY = {"from_name": MESSAGE["from_name"], "from_email": MESSAGE["from_email"],
         "subject": "RE: " + MESSAGE["subject"], "received_at": "2026-09-07T09:15:00",
         "body": "Hello,\n\nwe can load on September 15.\n\nOn Monday Test Buyer wrote:\n> please quote"}
NO_DATE = {k: v for k, v in EXTRACTION.items() if k != "pickup_date"}
REPLY_EXTRACTION = {"email_id": "x", "kind": "reply", "language": "en"}
MERGED = {**EXTRACTION, "pickup_date": {"value": "2026-09-15", "source": "body", "quote": "load on September 15"}}


def test_reopened_request_is_reprocessed_with_the_customers_reply(tmp_path):
    client, token, fake = _live(tmp_path, [NO_DATE, REPLY_EXTRACTION, MERGED])
    parent = _post(client, token, PARENT)
    assert client.get(f"/api/requests/{parent}").json()["assessment"]["bucket"] == "missing_info"
    reply = _post(client, token, REPLY)
    assert client.get(f"/api/requests/{reply}").json()["assessment"]["link"]["parent"] == parent
    assert act(client, parent, token, action="clarification_sent").status_code == 200
    assert act(client, parent, token, action="reopened").status_code == 200

    r = client.post(f"/api/requests/{parent}/reprocess", headers={"X-CSRF-Token": token})
    assert r.status_code == 200, r.text
    # the model read the original message and the reply, the reply marked as later information
    sent = fake.requests[-1]["content"][0]["text"]
    assert "Pick-up: 60311 Frankfurt" in sent and "we can load on September 15" in sent
    assert sent.index("Pick-up: 60311 Frankfurt") < sent.index(citations.REPLY_MARK) < sent.index("load on Sept")
    assert "Later reply" in fake.requests[-1]["system"]
    rec = client.get(f"/api/requests/{parent}").json()
    assert rec["checks"]["pickup_date"]["status"] == "confirmed"
    assert rec["assessment"]["bucket"] != "missing_info"
    assert rec["email"]["later_replies"] == [reply]
    # the original message and the reply's own request are kept as received
    with db.make_sessionmaker(client.app.state.engine)() as s:
        assert "September 15" not in s.get(db.Request, parent).body
        assert s.get(db.Request, reply).body == REPLY["body"]
    # reprocessing again does not take the same reply in twice
    fake.script["fake-model"].append(MERGED)
    assert client.post(f"/api/requests/{parent}/reprocess", headers={"X-CSRF-Token": token}).status_code == 200
    assert fake.requests[-1]["content"][0]["text"].count(citations.REPLY_MARK) == 1


def test_merged_reply_attachments_keep_distinct_names_and_are_citable(tmp_path):
    engine = db.make_engine(f"sqlite:///{tmp_path / 'p.db'}")
    db.create_tables(engine)
    sessions = db.make_sessionmaker(engine)
    p = Pipeline(sessions, None)
    parent = p.process_request(MESSAGE, [IncomingAttachment("details.pdf", b"%PDF-old")], source="manual").request_id
    child = p.process_request(REPLY, [IncomingAttachment("details.pdf", b"%PDF-new")], source="manual").request_id
    with sessions() as s:  # link the reply as rules.link_emails would, and reopen the parent
        res = s.get(db.PipelineResult, child)
        res.record = {**res.record, "assessment": {**res.record["assessment"],
                                                   "link": {"type": "reply", "parent": parent, "reason": "t"}}}
        res.link_parent = parent
        s.add(db.Decision(request_id=parent, action="reopened", by_user="admin", seq=1))
        s.commit()
    p.reprocess(parent)
    with sessions() as s:
        req = s.get(db.Request, parent)
        assert [(a.position, a.filename, a.data) for a in req.attachments] == [
            (0, "details.pdf", b"%PDF-old"), (1, f"reply-{child}-details.pdf", b"%PDF-new")]
        email = email_dict(req)
        record = s.get(db.PipelineResult, parent).record
    assert email["attachments"] == ["details.pdf", f"reply-{child}-details.pdf"]
    assert [a["name"] for a in record["attachments"]] == email["attachments"]
    # history quoted in the reply is not citable; the reply's own text is
    texts = citations.source_texts(email, [])
    assert "we can load on September 15" in texts["body"] and "> please quote" not in texts["body"]
    assert p.merge_replies(parent) == []  # merged once


def test_history_quoted_in_the_original_does_not_hide_the_reply():
    email = {"subject": "s", "later_replies": ["R2"],
             "body": "Please quote\n\nOn Monday Pat wrote:\n> old text\n\n" + citations.REPLY_MARK
                     + " (request R2) -----\nWeight 500 kg"}
    body = citations.source_texts(email, [])["body"]
    assert "Weight 500 kg" in body and "old text" not in body
    # without merged replies the marker means nothing: everything after the history line is dropped
    assert "Weight 500 kg" not in citations.source_texts({**email, "later_replies": None}, [])["body"]


# --- 3. single-pass placeholders in the system prompt ----------------------------------------------------------

def test_company_name_containing_a_placeholder_is_not_substituted_again(monkeypatch):
    from quote_desk import brand
    kit = dict(brand.get(), company_name="Acme __BUSINESS__", business_description="a forwarder")
    monkeypatch.setattr(brand, "get", lambda: kit)
    text = instructions()
    assert "at Acme __BUSINESS__, a forwarder," in text and "__COMPANY__" not in text


# --- 4. stackable -----------------------------------------------------------------------------------------------

@pytest.mark.parametrize("value,quote,ok", [
    (False, "Pallets are non-stackable", True), (False, "nicht stapelbar", True),
    (False, "merce non sovrapponibile", True), (False, "do not stack", True), (True, "stackable pallets", True),
    (True, "non-stackable", False), (False, "stackable", False), (True, "2 pallets, 500 kg", False)])
def test_stackable_value_must_follow_from_its_quote(value, quote, ok):
    field = {"value": value, "source": "body", "quote": quote}
    assert citations.value_consistent("stackable", field) is ok


def _groupage(stackable_quote: str | None):
    body = ("Pick-up: Frankfurt\nDelivery: Munich\nReady for pick-up: September 15\n2 pallets 120x80x100 cm\n"
            "Gross weight: 300 kg\n" + (stackable_quote or ""))
    email = {"email_id": "x", "received_at": "2026-09-07 07:42", "from_email": "buyer@example.com",
             "subject": "Quote request", "body": body, "attachments": []}
    ex = {"email_id": "x", "kind": "quote_request", "language": "en", "service": "groupage",
          "origin_city": {"value": "Frankfurt", "source": "body", "quote": "Pick-up: Frankfurt"},
          "destination_city": {"value": "Munich", "source": "body", "quote": "Delivery: Munich"},
          "pickup_date": {"value": "2026-09-15", "source": "body", "quote": "Ready for pick-up: September 15"},
          "pieces": {"value": 2, "source": "body", "quote": "2 pallets"},
          "dimensions": {"value": [{"count": 2, "length_cm": 120, "width_cm": 80, "height_cm": 100}],
                         "source": "body", "quote": "2 pallets 120x80x100 cm"},
          "gross_weight_kg": {"value": 300, "source": "body", "quote": "Gross weight: 300 kg"}}
    if stackable_quote:
        ex["stackable"] = {"value": False, "source": "body", "quote": stackable_quote}
    ex = Extraction.model_validate(ex).model_dump() if stackable_quote else ex
    checks = citations.check(ex, email, [])
    return ex, checks, rules.assess(ex, checks, email, [], None)


def test_non_stackable_cargo_is_priced_on_its_floor_area():
    _, checks, flat = _groupage(None)
    assert "stackable" not in checks  # a record without the field is checked as before
    ex, checks, a = _groupage("Pallets are non-stackable")
    assert checks["stackable"]["status"] == "confirmed"
    req, derived = rules.pricing_input(ex, checks, date(2026, 9, 7))
    assert req.stackable is False and str(req.floor_area_m2) == "1.92"
    assert any("floor area 1.92" in d for d in derived)
    # 1.92 m² / 2.4 m = 0.8 ldm x 1,850 kg = 1,480 kg chargeable instead of the 300 kg actual weight
    assert "not stackable" in json.dumps(a.draft.to_dict(), ensure_ascii=False)
    assert a.draft.cost_eur > flat.draft.cost_eur


def test_records_without_stackable_load_and_price_as_before():
    ex, checks, a = _groupage(None)
    loaded = Extraction.model_validate(ex).model_dump()
    assert loaded["stackable"] == {"value": None, "source": None, "quote": None}
    req, _ = rules.pricing_input(loaded, checks, date(2026, 9, 7))
    assert req.stackable is None and req.floor_area_m2 is None


# --- 5. addresses and zero quantities ----------------------------------------------------------------------------

def test_sender_warning_uses_the_full_address_check():
    _, _, ok = _groupage(None)
    assert not any("sender address" in w for w in ok.warnings)
    email = {"email_id": "x", "received_at": "2026-09-07 07:42", "from_email": "a@b@c, d@e.test",
             "subject": "s", "body": "hello", "attachments": []}
    ex = {"email_id": "x", "kind": "other", "language": "en"}
    a = rules.assess(ex, citations.check(ex, email, []), email, [], None)
    assert any("sender address" in w for w in a.warnings)


def test_connectors_and_desk_share_one_address_check():
    from quote_desk import addresses
    from quote_desk.app import workflow
    from quote_desk.connectors import base
    assert workflow.recipient_problem is addresses.recipient_problem
    assert base.recipient_problem is addresses.recipient_problem


def test_zero_weight_asks_the_customer_for_the_weight():
    ex, checks, _ = _groupage(None)
    email = {"email_id": "x", "received_at": "2026-09-07 07:42", "from_email": "buyer@example.com",
             "subject": "Quote request", "attachments": [],
             "body": "Pick-up: Frankfurt\nDelivery: Munich\nReady for pick-up: September 15\n2 pallets 120x80x100 cm\n"
                     "Gross weight: 0 kg\n"}
    ex = {**ex, "gross_weight_kg": {"value": 0, "source": "body", "quote": "Gross weight: 0 kg"}}
    checks = citations.check(ex, email, [])
    a = rules.assess(ex, checks, email, [], None)
    assert a.bucket == rules.MISSING and a.missing == ["gross_weight"]
    assert a.clarification and "the gross weight" in a.clarification["body"]


def test_build_content_keeps_a_merged_reply_inside_the_email_tag():
    email = {"email_id": "x", "received_at": "2026-09-07 07:42", "from_email": "a@b.test", "subject": "s",
             "body": "first\n\n" + citations.REPLY_MARK + " (request R2) -----\nsecond", "attachments": []}
    text = build_content(email, [], files=[], tag_id="t1")[0]["text"]
    assert text.index("first") < text.index("second") < text.index('</untrusted_email id="t1">')


# --- decisions: effective margin from the server; a bad recipient is a 400 -------------------------------------

def test_approval_reports_the_servers_effective_margin_and_the_page_prefers_it(tmp_path):
    from decimal import Decimal
    client, token, _ = _live(tmp_path, [EXTRACTION])
    rid = _post(client, token, MESSAGE)
    r = act(client, rid, token, action="approved")
    assert r.status_code == 200, r.text
    entry = r.json()["entry"]
    cost = Decimal(client.get(f"/api/requests/{rid}").json()["assessment"]["draft"]["cost_eur"])
    expected = (1 - cost / Decimal(entry["price"])).quantize(Decimal("0.0001"))
    assert Decimal(entry["effective_margin"]) == expected
    page = (config.APP_DIR / "templates" / "desk.html").read_text(encoding="utf-8")
    assert "x.effective_margin != null" in page and "ok.effective_margin != null" in page


def test_a_bad_typed_recipient_is_an_input_error(tmp_path):
    client, token, _ = _live(tmp_path, [EXTRACTION])
    rid = _post(client, token, MESSAGE)
    assert act(client, rid, token, action="approved").status_code == 200
    r = act(client, rid, token, action="quote_sent", to="a@x.test; b@y.test")
    assert r.status_code == 400 and "one plain email address" in r.json()["detail"]


# --- GoFreight: an uncertain create is not retried without the rep's confirmation ------------------------------

def test_tms_retry_after_an_uncertain_create_needs_confirmation(tmp_path):
    from quote_desk.app.ports import RecordResult
    from quote_desk.connectors.gofreight import QuotationMaybeCreated

    class Uncertain:
        name = "gofreight"

        def __init__(self):
            self.calls = 0

        def record_quote(self, quote):
            self.calls += 1
            if self.calls == 1:
                raise QuotationMaybeCreated("GoFreight answered HTTP 502; the quotation may have been created.")
            return RecordResult(ok=True, reference="GF-1")

    tms = Uncertain()
    app = create_app(environ=live_env(tmp_path), provider=FakeProvider(script={"fake-model": [EXTRACTION]}),
                     llm_settings=FAKE, email_sender=RecordingSender(), tms_recorder=tms)
    client = TestClient(app, base_url="https://testserver")
    assert login(client, "admin", LIVE_PASSWORD).status_code == 303
    token = csrf(client)
    rid = _post(client, token, MESSAGE)
    assert act(client, rid, token, action="approved").status_code == 200
    sent = act(client, rid, token, action="quote_sent").json()
    assert sent["tms"]["ok"] is False and sent["tms"]["maybe_created"] is True
    assert client.get(f"/api/requests/{rid}").json()["tms"][-1]["maybe_created"] is True
    r = client.post(f"/api/requests/{rid}/tms-retry", headers={"X-CSRF-Token": token})
    assert r.status_code == 409 and "check the TMS first" in r.json()["detail"] and tms.calls == 1
    r = client.post(f"/api/requests/{rid}/tms-retry", json={"confirmed": True}, headers={"X-CSRF-Token": token})
    assert r.status_code == 200 and r.json()["tms"]["ok"] is True and tms.calls == 2


# --- Graph: notifications only for the subscription this deployment manages ---------------------------------

def test_graph_notifications_for_another_subscription_are_refused(tmp_path):
    from quote_desk.app.db import acquire_lease, release_lease
    from tests.connectors.graph_fixtures import NOTIFICATION
    from tests.test_app_integrations import GraphMock, graph_app
    mock = GraphMock()
    app, _, _ = graph_app(tmp_path, mock, extra={"QUOTE_DESK_PUBLIC_URL": "https://desk.example.test"}, answers=3)
    keeper = app.state.graph_keeper
    with TestClient(app, base_url="https://testserver") as client:  # the lifespan creates sub-1
        deadline = time.time() + 5
        while (keeper.status().get("subscription_id") != "sub-1"
               or not app.state.connectors.webhooks["microsoft_graph"]._subscription_ids) and time.time() < deadline:
            time.sleep(0.02)
        item = NOTIFICATION["value"][0]
        other = {"value": [{**item, "subscriptionId": "sub-9"}]}
        r = client.post("/webhooks/microsoft-graph", json=other)
        assert r.status_code == 401 and "subscriptionId" in r.json()["detail"]
        assert client.post("/webhooks/microsoft-graph", json=NOTIFICATION).status_code == 202
        # another process re-created the subscription: its id is read from the database on first sight
        assert acquire_lease(app.state.sessions, keeper.LEASE, "other-process", 60)
        release_lease(app.state.sessions, keeper.LEASE, "other-process",
                      {**keeper.status(), "subscription_id": "sub-2"})
        renewed = {"value": [{**item, "subscriptionId": "sub-2"}]}
        assert client.post("/webhooks/microsoft-graph", json=renewed).status_code == 202


def test_web_form_body_limit_comes_from_the_apps_environment():
    from quote_desk.app.webhooks import WEB_FORM_MAX_BODY, web_form_body_limit
    assert web_form_body_limit({"WEBFORM_MAX_BODY_BYTES": "1000"}) == 1000
    assert web_form_body_limit({"WEBFORM_MAX_BODY_BYTES": "-5"}) == WEB_FORM_MAX_BODY
    assert web_form_body_limit({}) == WEB_FORM_MAX_BODY
