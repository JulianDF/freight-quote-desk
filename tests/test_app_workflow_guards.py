"""Server decision rules under pressure: races between decisions and sends, recipients, accept tokens,
confirmed-only customer data, senior approvals below the floor, the missing-information round trip and
rate sheet changes while a quote is pending. Demo-mode tests work on a copy of the seeded database;
live-mode tests run the app outside demo mode with the fake provider and a copy of the demo rate sheets.
"""
from __future__ import annotations

import csv
from datetime import date
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select, text

from quote_desk.app import quote_email, workflow
from quote_desk.app.db import Decision, PipelineResult, Quote, Request, create_tables, hash_token, make_sessionmaker
from quote_desk.app.main import create_app
from quote_desk.app.ports import RecordResult, SendResult
from quote_desk.app.workflow import ActionRefused, Desk, recipient_problem
from quote_desk.providers.fake import FakeProvider
from tests.test_app_integrations import FAKE
from tests.test_app_support import (
    EXTRACTION,
    LIVE_PASSWORD,
    MESSAGE,
    RecordingSender,
    RecordingTms,
    act,
    csrf,
    demo_client,  # noqa: F401
    first_in_bucket,
    live_env,
    login,
    restore_data_dir,
    seeded_db,  # noqa: F401
)


def _demo(tmp_path, seeded_db, sender=None, tms=None):
    sender, tms = sender or RecordingSender(), tms or RecordingTms()
    client = demo_client(tmp_path, seeded_db, email_sender=sender, tms_recorder=tms)
    login(client)
    return client, csrf(client), sender, tms


def _rows(tmp_path, sql, name="demo"):
    engine = create_engine(f"sqlite:///{tmp_path / (name + '.sqlite3')}")
    with engine.connect() as c:
        return [tuple(r) for r in c.execute(text(sql))]


def _live(tmp_path, sender=None, answers=(EXTRACTION,)):
    app = create_app(environ=live_env(tmp_path), provider=FakeProvider(script={"fake-model": list(answers)}),
                     llm_settings=FAKE, email_sender=sender or RecordingSender(), tms_recorder=RecordingTms())
    client = TestClient(app, base_url="https://testserver")
    assert login(client, "admin", LIVE_PASSWORD).status_code == 303
    token = csrf(client)
    r = client.post("/api/requests", json={**MESSAGE, "received_at": "2026-09-07T07:42:00"},
                    headers={"X-CSRF-Token": token})
    assert r.status_code == 201, r.text
    return client, token, r.json()["id"]


class InFlight:
    """A sender that, while its first email is on the wire, lets `during()` act in another session."""
    simulated = True

    def __init__(self):
        self.sent, self.during, self.outcome = [], None, None

    def send(self, to, subject, body, *, reply_to_external_id=None, html=None):
        self.sent.append(body)
        if self.during and self.outcome is None:
            try:
                self.outcome = self.during()
            except ActionRefused as e:
                self.outcome = e
        return SendResult(ok=True, reference=f"msg-{len(self.sent)}")


class Tms:
    def record_quote(self, payload):
        return RecordResult(ok=True, reference="tms-1")


# --- races --------------------------------------------------------------------------------------------

def test_no_second_quote_while_a_send_is_in_flight(tmp_path, seeded_db):
    """Tab A sends on its approval; while the email is on the wire, tab B approves at 9% and sends. Before,
    B's send was keyed on its own approval and went out: two quotes with different prices."""
    client, token, _, _ = _demo(tmp_path, seeded_db)
    rid = first_in_bucket(client, "ready", "groupage")["email"]["email_id"]
    sessions = make_sessionmaker(client.app.state.engine)
    sender = InFlight()
    desk = Desk(sender, Tms(), "http://localhost:8000", True)

    def other_tab():
        with sessions() as s2:
            return desk.apply(s2, rid, {"action": "approved", "margin_pct": "9"}, "admin")

    sender.during = other_tab
    with sessions() as s:
        desk.apply(s, rid, {"action": "approved"}, "admin")
        desk.apply(s, rid, {"action": "quote_sent"}, "admin")
    assert isinstance(sender.outcome, ActionRefused) and "being sent" in sender.outcome.message
    assert len(sender.sent) == 1
    with sessions() as s:
        assert len(list(s.scalars(select(Quote).where(Quote.request_id == rid)))) == 1
        with pytest.raises(ActionRefused):
            desk.apply(s, rid, {"action": "quote_sent"}, "admin")


class Interleaved(Desk):
    """Reads the log, then lets another tab commit a decision before this one is stored (the gap a
    request without locks leaves on SQLite)."""

    def __init__(self, *a, other=None, **kw):
        super().__init__(*a, **kw)
        self.other = other

    def log(self, s, request_id):
        result = Desk.log(s, request_id)
        if self.other is not None:
            other, self.other = self.other, None
            other()
        return result


def test_rejection_and_send_at_the_same_moment_cannot_both_happen(tmp_path, seeded_db):
    client, token, _, _ = _demo(tmp_path, seeded_db)
    rid = first_in_bucket(client, "ready", "groupage")["email"]["email_id"]
    assert act(client, rid, token, action="approved").status_code == 200
    sessions = make_sessionmaker(client.app.state.engine)
    sender = InFlight()

    def reject_in_other_tab():
        with sessions() as s2:
            Desk(sender, Tms(), "http://localhost:8000", True).apply(s2, rid, {"action": "rejected"}, "admin")

    desk = Interleaved(sender, Tms(), "http://localhost:8000", True, other=reject_in_other_tab)
    with sessions() as s:
        with pytest.raises(ActionRefused) as refused:
            desk.apply(s, rid, {"action": "quote_sent"}, "admin")
    assert refused.value.status == 409 and "same moment" in refused.value.message
    assert sender.sent == []  # nothing went out: the rejection won
    assert [d["action"] for d in client.get(f"/api/requests/{rid}").json()["decisions"]] == ["approved", "rejected"]


def test_two_approvals_on_the_same_log_cannot_both_be_stored(tmp_path, seeded_db):
    client, token, _, _ = _demo(tmp_path, seeded_db)
    rid = first_in_bucket(client, "ready", "groupage")["email"]["email_id"]
    sessions = make_sessionmaker(client.app.state.engine)

    def approve_in_other_tab():
        with sessions() as s2:
            Desk(RecordingSender(), Tms(), "http://x", True).apply(s2, rid, {"action": "approved", "margin_pct": "20"},
                                                                   "admin")

    desk = Interleaved(RecordingSender(), Tms(), "http://x", True, other=approve_in_other_tab)
    with sessions() as s:
        with pytest.raises(ActionRefused):
            desk.apply(s, rid, {"action": "approved", "margin_pct": "9"}, "admin")
    log = client.get(f"/api/requests/{rid}").json()["decisions"]
    assert [(d["action"], d["margin"]) for d in log] == [("approved", "0.2")]


def test_quote_is_not_sent_on_an_approval_of_a_replaced_draft(tmp_path, seeded_db):
    """Re-processing (or re-pricing) after the approval replaces the draft: the old approval's price was
    for other cost lines, so it cannot be sent on."""
    client, token, sender, _ = _demo(tmp_path, seeded_db)
    rid = first_in_bucket(client, "ready", "groupage")["email"]["email_id"]
    assert act(client, rid, token, action="approved").status_code == 200
    with make_sessionmaker(client.app.state.engine)() as s:
        res = s.get(PipelineResult, rid)
        record = dict(res.record)
        old = record["assessment"]["draft"]
        draft = dict(old, cost_eur=str(Decimal(old["cost_eur"]) + 1))
        record["assessment"] = dict(record["assessment"], draft=draft)
        res.record = record
        s.commit()
    r = act(client, rid, token, action="quote_sent")
    assert r.status_code == 409 and "changed since it was approved" in r.json()["detail"] and sender.sent == []
    assert act(client, rid, token, action="approved").status_code == 200
    assert act(client, rid, token, action="quote_sent").status_code == 200


def test_repriced_entry_takes_its_place_in_the_log_and_voids_the_approval(tmp_path, seeded_db):
    client, token, _, _ = _demo(tmp_path, seeded_db)
    rid = first_in_bucket(client, "ready", "groupage")["email"]["email_id"]
    assert act(client, rid, token, action="approved").status_code == 200
    desk = client.app.state.desk
    with make_sessionmaker(client.app.state.engine)() as s:
        draft = s.get(PipelineResult, rid).record["assessment"]["draft"]
        entry = desk.record_repriced(s, rid, draft, "admin", date(2026, 9, 8))
        assert entry.seq == 2
        assert workflow.status_of("ready", desk.log(s, rid)).approval is None
    assert act(client, rid, token, action="quote_sent").status_code == 409


def test_parallel_accepts_never_raise(tmp_path, seeded_db):
    """Two acceptances that both pass the checks: the second hits the unique constraint and is a no-op."""
    client, token, _, _ = _demo(tmp_path, seeded_db)
    rid = first_in_bucket(client, "ready", "groupage")["email"]["email_id"]
    act(client, rid, token, action="approved")
    url = act(client, rid, token, action="quote_sent").json()["quote"]["accept_url"]
    plain = url.rsplit("/", 1)[1]
    sessions = make_sessionmaker(client.app.state.engine)
    desk = client.app.state.desk
    with sessions() as s1, sessions() as s2:
        q1, q2 = desk.find_quote(s1, plain), desk.find_quote(s2, plain)
        assert q1.acceptance is None and q2.acceptance is None
        stale_log = Desk.log(s2, rid)
        assert desk.accept(s1, q1, "1.2.3.4", "ua") is True
        slow = Desk(desk.email_sender, desk.tms, desk.public_url, True)
        slow.log = lambda s, request_id: stale_log  # what s2 read before s1 committed
        assert slow.accept(s2, q2, "1.2.3.4", "ua") is False
    assert _rows(tmp_path, "SELECT count(*) FROM acceptances") == [(1,)]


# --- recipients -------------------------------------------------------------------------------------------

@pytest.mark.parametrize("address", ["a@x.test, evil@y.test", "a@x.test;evil@y.test", "Pat <a@x.test>",
                                     "a@x.test\r\nBcc: evil@y.test", " a@x.test", "a b@x.test",
                                     "silvia.mancini-trading.example", "a@x", "", None, "a..b@x.test"])
def test_only_one_plain_address_is_a_valid_recipient(address):
    assert recipient_problem(address) is not None


def test_plain_addresses_are_valid_recipients():
    for address in ("buyer@example.com", "first.last+quotes@sub.example.co.uk", "o'neil@x-y.test"):
        assert recipient_problem(address) is None, address


def test_send_to_a_list_is_refused(tmp_path, seeded_db):
    client, token, sender, _ = _demo(tmp_path, seeded_db)
    rid = first_in_bucket(client, "ready", "groupage")["email"]["email_id"]
    assert act(client, rid, token, action="approved").status_code == 200
    r = act(client, rid, token, action="quote_sent", to="a@x.test, evil@y.test")
    assert r.status_code == 400 and "one plain email address" in r.json()["detail"] and sender.sent == []


MALFORMED_SENDER = "silvia.mancini-trading.example"  # no @: the demo senders are all valid


def _with_sender(client, rid, address):
    """Replace one stored request's sender, as a source system with a bad From value would deliver it."""
    with make_sessionmaker(client.app.state.engine)() as s:
        s.get(Request, rid).from_email = address
        result = s.scalars(select(PipelineResult).where(PipelineResult.request_id == rid)).one()
        result.record = {**result.record, "email": {**result.record["email"], "from_email": address}}
        s.commit()


def test_rep_can_send_to_a_typed_address_when_the_sender_address_is_invalid(tmp_path, seeded_db):
    client, token, sender, _ = _demo(tmp_path, seeded_db)
    rid = first_in_bucket(client, "ready", "groupage")["email"]["email_id"]
    _with_sender(client, rid, MALFORMED_SENDER)
    rec = next(r for r in client.get("/api/desk").json()["records"] if r["email"]["email_id"] == rid)
    assert rec["recipient"]["valid"] is False and "not a valid email address" in rec["recipient"]["problem"]
    assert act(client, rid, token, action="approved").status_code == 200
    r = act(client, rid, token, action="quote_sent")
    assert r.status_code == 400 and "To field" in r.json()["detail"] and sender.sent == []
    assert act(client, rid, token, action="quote_sent", to="bad, worse@x.test").status_code == 400
    r = act(client, rid, token, action="quote_sent", to="buyer@customer.test")
    assert r.status_code == 200 and sender.sent[0]["to"] == "buyer@customer.test"
    assert r.json()["decisions"][-1]["to"] == "buyer@customer.test"
    audit = next(e for e in client.get("/api/audit", params={"request_id": rid}).json()["entries"]
                 if e["action"] == "decision:quote_sent")
    assert audit["detail"]["recipient_override"] == {"from": rec["email"]["from_email"], "to": "buyer@customer.test"}


# --- accept tokens ---------------------------------------------------------------------------------------

def test_accept_tokens_are_stored_hashed_and_not_in_the_stored_email(tmp_path, seeded_db):
    client, token, sender, _ = _demo(tmp_path, seeded_db)
    rid = first_in_bucket(client, "ready", "groupage")["email"]["email_id"]
    act(client, rid, token, action="approved")
    url = act(client, rid, token, action="quote_sent").json()["quote"]["accept_url"]
    plain = url.rsplit("/", 1)[1]
    assert url in sender.sent[0]["body"]  # the customer gets the link
    (stored,) = _rows(tmp_path, f"SELECT token FROM quotes WHERE request_id='{rid}'")
    assert stored[0] == hash_token(plain) and plain not in stored[0]
    (body,) = _rows(tmp_path, f"SELECT body FROM outbound_emails WHERE request_id='{rid}'")
    assert plain not in body[0] and workflow.LINK_REMOVED in body[0]
    assert client.get(f"/api/requests/{rid}").json()["quote"]["accept_url"] is None  # not shown again
    customer = TestClient(client.app)
    page = customer.get(f"/accept/{plain}")
    assert page.status_code == 200 and f'action="/accept/{plain}"' in page.text
    assert customer.get(f"/accept/{hash_token(plain)}").status_code == 404  # the stored value is no link
    assert customer.post(f"/accept/{plain}", follow_redirects=False).status_code == 303
    assert _rows(tmp_path, "SELECT count(*) FROM acceptances") == [(1,)]


def test_plain_tokens_of_an_older_database_are_hashed_at_start_up(tmp_path, seeded_db):
    client, token, _, _ = _demo(tmp_path, seeded_db)
    rid = first_in_bucket(client, "ready", "groupage")["email"]["email_id"]
    act(client, rid, token, action="approved")
    act(client, rid, token, action="quote_sent")
    engine = client.app.state.engine
    with engine.begin() as c:  # as an older version stored it
        c.execute(text("UPDATE quotes SET token = 'legacy-plain-token-0123456789' WHERE request_id = :r"), {"r": rid})
    create_tables(engine)
    create_tables(engine)  # idempotent
    with make_sessionmaker(engine)() as s:
        assert s.scalar(select(Quote.token_hash).where(Quote.request_id == rid)) == hash_token(
            "legacy-plain-token-0123456789")
        assert Desk.find_quote(s, "legacy-plain-token-0123456789").request_id == rid


def test_expiry_uses_the_desks_clock(monkeypatch):
    desk = Desk(RecordingSender(), Tms(), "http://x", demo=False)
    quote = Quote(valid_until="2026-09-21")
    monkeypatch.setattr(workflow, "today", lambda: date(2026, 9, 21))
    assert desk.expired(quote) is False
    monkeypatch.setattr(workflow, "today", lambda: date(2026, 9, 22))
    assert desk.expired(quote) is True


# --- customer data: confirmed values only, no "all-in" ---------------------------------------------------------

def _record(checks_status: str) -> dict:
    ex = {"language": "en", "service": "ftl",
          "origin_city": {"value": "Frankfurt"}, "destination_city": {"value": "Rotterdam"},
          "pickup_date": {"value": "2026-09-15"}, "gross_weight_kg": {"value": 99999},
          "containers": {"value": [{"type": "40HC", "count": 3}]}, "commodity": {"value": "Invented goods"}}
    checks = {name: {"status": checks_status} for name in ex if isinstance(ex[name], dict)}
    checks["origin_city"] = checks["destination_city"] = {"status": "confirmed"}
    return {"email": {"email_id": "E1", "from_name": "Pat", "from_email": "pat@x.test"}, "extraction": ex,
            "checks": checks, "assessment": {"service": "ftl", "draft": {
                "valid_until": "2026-09-29", "cost_lines": [{"label": "FTL freight Frankfurt → Rotterdam (Carrier)"},
                                                            {"label": "Fuel surcharge 16%"}]}}}


def test_unconfirmed_values_never_reach_the_customer_or_the_tms():
    mail = quote_email.build_quote_email(_record("unconfirmed"), "1320", "http://x/accept/t")
    for word in ("99,999", "99999", "40HC", "Invented goods", "15 Sep"):
        assert word not in mail["body"], word
    assert "Frankfurt → Rotterdam" in mail["subject"]
    confirmed = quote_email.build_quote_email(_record("confirmed"), "1320", "http://x/accept/t")
    assert "99,999 kg" in confirmed["body"] and "3 × 40HC" in confirmed["body"] and "15 Sep 2026" in confirmed["body"]
    req = Request(id="E1", from_name="Pat", from_email="pat@x.test")
    payload = Desk(RecordingSender(), Tms(), "http://x", True).tms_payload(
        req, {**_record("unconfirmed"), "assessment": {"draft": {"service": "ftl", "cost_lines": []}}},
        Quote(quote_ref="Q-E1"), None)
    assert payload["pickup_date"] is None and payload["shipment"]["weight_kg"] is None
    assert payload["shipment"]["containers"] == [] and payload["origin"] == "Frankfurt"


def test_quote_email_states_what_is_included_and_not_all_in():
    for lang in ("en", "de", "it"):
        rec = _record("confirmed")
        rec["extraction"]["language"] = lang
        body = quote_email.build_quote_email(rec, "1320", "http://x/accept/t")["body"]
        T = quote_email.text_for(lang)
        assert "all-in" not in body and "Gesamtpreis" not in body and "complessivo" not in body
        assert f"{T['incl']}: FTL freight Frankfurt → Rotterdam; Fuel surcharge 16%" in body
        assert f"{T['excl']}: {T['excl_text']}" in body


# --- senior approval ---------------------------------------------------------------------------------------

def test_senior_approval_below_floor_needs_a_note_and_is_never_below_cost(tmp_path, seeded_db):
    client, token, _, _ = _demo(tmp_path, seeded_db)
    rec = first_in_bucket(client, "ready", "groupage")
    rid, cost = rec["email"]["email_id"], Decimal(rec["assessment"]["draft"]["cost_eur"])
    assert act(client, rid, token, action="escalated", margin_pct="0").status_code == 200
    r = act(client, rid, token, action="senior_approved", margin_pct="0", note="   ")
    assert r.status_code == 400 and "needs a note" in r.json()["detail"]
    r = act(client, rid, token, action="senior_approved", margin_pct="0", note="win back the account")
    assert r.status_code == 200 and Decimal(r.json()["entry"]["price"]) >= cost
    audit = next(e for e in client.get("/api/audit", params={"request_id": rid}).json()["entries"]
                 if e["action"] == "decision:senior_approved")
    assert audit["detail"]["note"] == "win back the account" and audit["detail"]["below_floor_override"] is True
    assert Decimal(audit["detail"]["effective_margin"]) >= 0


# --- missing information round trip ---------------------------------------------------------------------------

def _link_reply(client, parent: str) -> str:
    """Make another request a linked reply to `parent` (as rules.link_emails would)."""
    with make_sessionmaker(client.app.state.engine)() as s:
        child = s.scalar(select(PipelineResult).where(PipelineResult.bucket == "not_request",
                                                      PipelineResult.request_id != parent))
        record = dict(child.record)
        record["assessment"] = dict(record["assessment"], link={"type": "reply", "parent": parent, "reason": "test"})
        child.record, child.link_parent = record, parent
        s.commit()
        return child.request_id


def test_request_waiting_for_details_is_reopened_when_the_customer_replies(tmp_path, seeded_db):
    client, token, sender, _ = _demo(tmp_path, seeded_db)
    mid = first_in_bucket(client, "missing_info")["email"]["email_id"]
    assert act(client, mid, token, action="clarification_sent").status_code == 200
    r = act(client, mid, token, action="reopened")
    assert r.status_code == 409 and "no reply" in r.json()["detail"]
    reply = _link_reply(client, mid)
    r = act(client, mid, token, action="reopened", note="customer sent the weight")
    assert r.status_code == 200
    with make_sessionmaker(client.app.state.engine)() as s:
        desk = client.app.state.desk
        assert workflow.status_of("missing_info", desk.log(s, mid)).processed is False
        assert desk.reprocess_refusal(s, mid) is None  # the pipeline may run again on it
    audit = next(e for e in client.get("/api/audit", params={"request_id": mid}).json()["entries"]
                 if e["action"] == "decision:reopened")
    assert audit["detail"]["reply"] == reply
    # a second clarification can be sent after reopening (its own send claim)
    assert act(client, mid, token, action="clarification_sent").status_code == 200 and len(sender.sent) == 2
    assert act(client, mid, token, action="reopened").status_code == 200  # reopened again after the next reply


def test_only_waiting_requests_can_be_reopened(tmp_path, seeded_db):
    client, token, _, _ = _demo(tmp_path, seeded_db)
    rid = first_in_bucket(client, "ready")["email"]["email_id"]
    _link_reply(client, rid)
    assert act(client, rid, token, action="reopened").status_code == 409
    act(client, rid, token, action="rejected")
    assert act(client, rid, token, action="reopened").status_code == 409


# --- live mode (outside demo mode) ------------------------------------------------------------------------

def test_live_approve_and_send_with_hashed_token(tmp_path):
    sender = RecordingSender()
    client, token, rid = _live(tmp_path, sender)
    rec = client.get(f"/api/requests/{rid}").json()
    assert rec["assessment"]["bucket"] == "ready" and rec["stale"] == [] and rec["recipient"]["valid"] is True
    assert rec["assessment"]["draft"]["rates_fingerprint"]
    assert act(client, rid, token, action="approved").status_code == 200
    r = act(client, rid, token, action="quote_sent")
    assert r.status_code == 200, r.text
    plain = r.json()["quote"]["accept_url"].rsplit("/", 1)[1]
    assert _rows(tmp_path, "SELECT token FROM quotes", "live") == [(hash_token(plain),)]
    assert sender.sent[0]["to"] == MESSAGE["from_email"] and "all-in" not in sender.sent[0]["body"]


def test_live_rate_sheet_change_while_pending_blocks_the_send_until_repriced(tmp_path):
    """The FTL row the draft was priced from is changed by an import after approval: sending on the old
    price is refused, re-pricing is offered, and the new price can be approved and sent."""
    sender = RecordingSender()
    client, token, rid = _live(tmp_path, sender)
    draft = client.get(f"/api/requests/{rid}").json()["assessment"]["draft"]
    assert act(client, rid, token, action="approved").status_code == 200
    path = next((tmp_path / "data" / "rate_sheets").glob("road_ftl_rates*.csv"))
    with path.open(newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        fields, rows = reader.fieldnames, list(reader)
    freight = draft["cost_lines"][0]
    row = rows[freight["row"] - 2]
    row["rate_eur_excl_fuel"] = str(Decimal(row["rate_eur_excl_fuel"]) + Decimal("123.45"))
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        w.writerows(rows)
    r = act(client, rid, token, action="quote_sent")
    assert r.status_code == 409 and "changed or been removed" in r.json()["detail"] and sender.sent == []
    rec = client.get(f"/api/requests/{rid}").json()
    assert any("changed" in reason for reason in rec["stale"])
    r = client.post(f"/api/requests/{rid}/reprice", headers={"X-CSRF-Token": token})
    assert r.status_code == 200, r.text
    new = r.json()["assessment"]["draft"]
    assert Decimal(new["cost_eur"]) > Decimal(draft["cost_eur"]) and r.json()["stale"] == []
    assert act(client, rid, token, action="approved").status_code == 200
    assert act(client, rid, token, action="quote_sent").status_code == 200 and len(sender.sent) == 1


def test_live_quote_past_its_validity_cannot_be_accepted(tmp_path, monkeypatch):
    client, token, rid = _live(tmp_path)
    act(client, rid, token, action="approved")
    plain = act(client, rid, token, action="quote_sent").json()["quote"]["accept_url"].rsplit("/", 1)[1]
    valid_until = client.get(f"/api/requests/{rid}").json()["assessment"]["draft"]["valid_until"]
    monkeypatch.setattr(workflow, "today", lambda: date.fromisoformat(valid_until).replace(day=30))
    customer = TestClient(client.app, base_url="https://testserver")
    assert customer.post(f"/accept/{plain}", follow_redirects=False).status_code == 303
    assert _rows(tmp_path, "SELECT count(*) FROM acceptances", "live") == [(0,)]


def test_live_send_to_an_invalid_customer_address_needs_a_typed_one(tmp_path):
    sender = RecordingSender()
    app = create_app(environ=live_env(tmp_path), provider=FakeProvider(script={"fake-model": [EXTRACTION]}),
                     llm_settings=FAKE, email_sender=sender, tms_recorder=RecordingTms())
    client = TestClient(app, base_url="https://testserver")
    login(client, "admin", LIVE_PASSWORD)
    token = csrf(client)
    rid = client.post("/api/requests", json={**MESSAGE, "from_email": "a@x.test, evil@y.test"},
                      headers={"X-CSRF-Token": token}).json()["id"]
    assert act(client, rid, token, action="approved").status_code == 200
    assert act(client, rid, token, action="quote_sent").status_code == 400 and sender.sent == []
    assert act(client, rid, token, action="quote_sent", to="a@x.test").status_code == 200
    assert [m["to"] for m in sender.sent] == ["a@x.test"]
    with make_sessionmaker(app.state.engine)() as s:
        assert s.scalar(select(Decision.recipient).where(Decision.action == "quote_sent")) == "a@x.test"


def test_a_decision_taken_while_reprocess_runs_wins_and_the_record_is_not_replaced(tmp_path, seeded_db, monkeypatch):
    """The model call runs outside any lock. A decision that lands meanwhile wins: the re-run is refused
    with a 409 when it comes to store its result, and the decided record stays as it was."""
    from quote_desk.app import pipeline as pipeline_module
    client, token, _, _ = _demo(tmp_path, seeded_db)
    rid = first_in_bucket(client, "ready", "groupage")["email"]["email_id"]
    before = client.get(f"/api/requests/{rid}").json()["assessment"]
    real, fired = pipeline_module.citations.check, []

    def check_then_decide_first(*a, **kw):
        if not fired:
            fired.append(1)
            assert act(client, rid, token, action="approved").status_code == 200  # lands during the re-run
        return real(*a, **kw)

    monkeypatch.setattr(pipeline_module.citations, "check", check_then_decide_first)
    r = client.post(f"/api/requests/{rid}/reprocess", headers={"X-CSRF-Token": token})
    assert r.status_code == 409 and "already decided" in r.json()["detail"]
    rec = client.get(f"/api/requests/{rid}").json()
    assert [d["action"] for d in rec["decisions"]] == ["approved"] and rec["assessment"] == before


def test_reprocess_that_stores_first_means_the_decision_sees_the_new_record(tmp_path, seeded_db):
    client, token, _, _ = _demo(tmp_path, seeded_db)
    rid = first_in_bucket(client, "ready", "groupage")["email"]["email_id"]
    assert client.post(f"/api/requests/{rid}/reprocess", headers={"X-CSRF-Token": token}).status_code == 200
    assert act(client, rid, token, action="rejected").status_code in (200, 409)
    assert client.post(f"/api/requests/{rid}/reprocess", headers={"X-CSRF-Token": token}).status_code in (200, 409)


def test_a_decision_is_refused_when_a_rerun_replaced_the_record_it_read(tmp_path, seeded_db):
    client, token, _, _ = _demo(tmp_path, seeded_db)
    rid = first_in_bucket(client, "ready", "groupage")["email"]["email_id"]
    app = client.app

    def rerun_stores_meanwhile():
        app.state.pipeline.reprocess(rid, guard=lambda s2: app.state.desk.lock_for_reprocess(s2, rid))

    desk = Interleaved(RecordingSender(), Tms(), "http://x", True, other=rerun_stores_meanwhile)
    with app.state.sessions() as s:
        with pytest.raises(ActionRefused) as e:
            desk.apply(s, rid, {"action": "approved", "margin_pct": "9"}, "admin")
    assert e.value.status == 409 and "processed again" in e.value.message
    assert client.get(f"/api/requests/{rid}").json()["decisions"] == []
