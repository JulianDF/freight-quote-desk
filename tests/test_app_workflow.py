"""Server application: approval rules enforced on the server, sending, TMS records, accept links."""
from __future__ import annotations

from decimal import Decimal

from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text

from quote_desk import config
from quote_desk.pricing import price_for_margin
from tests.test_app_support import (
    RecordingSender,
    RecordingTms,
    act,
    csrf,
    demo_client,
    first_in_bucket,
    login,  # noqa: F401  (fixtures)
    restore_data_dir,
    seeded_db,
)


def _setup(tmp_path, seeded_db):
    sender, tms = RecordingSender(), RecordingTms()
    client = demo_client(tmp_path, seeded_db, email_sender=sender, tms_recorder=tms)
    login(client)
    return client, csrf(client), sender, tms


def _rows(tmp_path, sql):
    engine = create_engine(f"sqlite:///{tmp_path / 'demo.sqlite3'}")
    with engine.connect() as c:
        return [tuple(r) for r in c.execute(text(sql))]


def test_approve_then_send_records_email_tms_and_audit(tmp_path, seeded_db):
    client, token, sender, tms = _setup(tmp_path, seeded_db)
    rec = first_in_bucket(client, "ready")
    rid, draft = rec["email"]["email_id"], rec["assessment"]["draft"]
    r = act(client, rid, token, action="approved", margin_pct=str(Decimal(draft["margin"]) * 100), price=1)
    assert r.status_code == 200
    assert r.json()["entry"]["price"] == draft["price_eur"]  # the server's price, not the browser's
    r = act(client, rid, token, action="quote_sent")
    assert r.status_code == 200, r.text
    body = r.json()
    accept_url = body["quote"]["accept_url"]
    assert accept_url.startswith("http://localhost:8000/accept/")
    assert len(sender.sent) == 1 and accept_url in sender.sent[0]["body"]
    assert sender.sent[0]["to"] == rec["email"]["from_email"]
    assert len(tms.quotes) == 1 and tms.quotes[0]["price_eur"] == draft["price_eur"]
    assert tms.quotes[0]["quote_id"] == f"Q-{rid}" and tms.quotes[0]["approved_by"] == "admin"
    assert body["tms"]["ok"] and body["tms"]["reference"] == f"tms-Q-{rid}"
    assert _rows(tmp_path, f"SELECT kind, state FROM outbound_emails WHERE request_id='{rid}'") == [("quote", "sent")]
    assert _rows(tmp_path, f"SELECT ok FROM tms_records WHERE request_id='{rid}'") == [(1,)]
    actions = [a for (a,) in _rows(tmp_path, f"SELECT action FROM audit_log WHERE request_id='{rid}' ORDER BY id")]
    assert actions[-4:] == ["decision:approved", "email_sent", "tms_recorded", "decision:quote_sent"]
    assert [d["action"] for d in body["decisions"]] == ["approved", "quote_sent"]
    assert act(client, rid, token, action="quote_sent").status_code == 409  # sent once
    assert len(sender.sent) == 1


def test_nothing_is_sent_without_an_approval(tmp_path, seeded_db):
    client, token, sender, tms = _setup(tmp_path, seeded_db)
    rid = first_in_bucket(client, "ready")["email"]["email_id"]
    r = act(client, rid, token, action="quote_sent")
    assert r.status_code == 409 and "approve" in r.json()["detail"]
    assert sender.sent == [] and tms.quotes == []
    assert _rows(tmp_path, "SELECT count(*) FROM outbound_emails WHERE kind='quote'") == [(0,)]


def test_margin_floor_is_enforced_on_the_server(tmp_path, seeded_db):
    client, token, sender, _ = _setup(tmp_path, seeded_db)
    rec = first_in_bucket(client, "ready", service="groupage")
    rid, draft = rec["email"]["email_id"], rec["assessment"]["draft"]
    floor_pct = config.MARGIN_FLOOR["groupage"] * 100  # 8
    below = act(client, rid, token, action="approved", margin_pct=str(floor_pct - Decimal("0.5")))
    assert below.status_code == 409 and "below the 8% floor" in below.json()["detail"]
    at_floor = act(client, rid, token, action="approved", margin_pct=str(floor_pct))  # exactly the floor: allowed
    assert at_floor.status_code == 200
    expected = price_for_margin(Decimal(draft["cost_eur"]), Decimal("0.08"), Decimal("0.08"))
    assert Decimal(at_floor.json()["entry"]["price"]) == expected
    assert 1 - Decimal(draft["cost_eur"]) / expected >= Decimal("0.08")  # the floor holds after rounding
    # below the floor goes through the escalation flow, then only a senior approval works
    assert act(client, rid, token, action="escalated", margin_pct="7.5", note="margin below floor").status_code == 200
    assert act(client, rid, token, action="quote_sent").status_code == 409  # the earlier approval no longer counts
    assert act(client, rid, token, action="approved", margin_pct="7.5").status_code == 409
    no_note = act(client, rid, token, action="senior_approved", margin_pct="7.5")
    assert no_note.status_code == 400 and "needs a note" in no_note.json()["detail"]
    senior = act(client, rid, token, action="senior_approved", margin_pct="7.5", note="strategic customer")
    assert senior.status_code == 200
    assert Decimal(senior.json()["entry"]["price"]) == price_for_margin(Decimal(draft["cost_eur"]), Decimal("0.075"),
                                                                        Decimal("0.08"))
    assert act(client, rid, token, action="quote_sent").status_code == 200
    assert len(sender.sent) == 1


def test_quote_above_the_threshold_needs_senior_approval(tmp_path, seeded_db):
    client, token, _, _ = _setup(tmp_path, seeded_db)
    rid = first_in_bucket(client, "ready")["email"]["email_id"]
    r = act(client, rid, token, action="approved", margin_pct="99")
    assert r.status_code == 409 and "above EUR 10,000" in r.json()["detail"]
    assert act(client, rid, token, action="approved", margin_pct="100").status_code == 400
    assert act(client, rid, token, action="approved", margin_pct="abc").status_code == 400


def test_senior_review_requests_cannot_be_approved_normally(tmp_path, seeded_db):
    client, token, _, _ = _setup(tmp_path, seeded_db)
    rec = next(r for r in client.get("/api/desk").json()["records"]
               if r["assessment"]["bucket"] == "senior_review" and (r["assessment"]["draft"] or {}).get("status") == "priced")
    rid = rec["email"]["email_id"]
    assert act(client, rid, token, action="approved").status_code == 409
    assert act(client, rid, token, action="escalated").status_code == 409  # already senior
    assert act(client, rid, token, action="senior_approved").status_code == 200
    # a normal request cannot take the senior shortcut
    ready = first_in_bucket(client, "ready")["email"]["email_id"]
    assert act(client, ready, token, action="senior_approved").status_code == 409


def test_reject_closes_the_request(tmp_path, seeded_db):
    client, token, sender, _ = _setup(tmp_path, seeded_db)
    rid = first_in_bucket(client, "ready")["email"]["email_id"]
    r = act(client, rid, token, action="rejected", note="customer is on credit hold")
    assert r.status_code == 200 and r.json()["decisions"][-1]["note"] == "customer is on credit hold"
    assert act(client, rid, token, action="approved").status_code == 409
    assert act(client, rid, token, action="quote_sent").status_code == 409
    assert sender.sent == []


def test_edited_margin_and_edited_clarification_are_what_is_sent(tmp_path, seeded_db):
    client, token, sender, tms = _setup(tmp_path, seeded_db)
    rec = first_in_bucket(client, "ready", service="groupage")
    rid, draft = rec["email"]["email_id"], rec["assessment"]["draft"]
    assert act(client, rid, token, action="approved", margin_pct="15").status_code == 200
    second = act(client, rid, token, action="approved", margin_pct="16.5")
    assert second.status_code == 200
    price = price_for_margin(Decimal(draft["cost_eur"]), Decimal("0.165"), Decimal("0.08"))
    assert act(client, rid, token, action="quote_sent").status_code == 200
    assert Decimal(tms.quotes[0]["price_eur"]) == price and tms.quotes[0]["margin"] == "0.165"
    assert f"€{price.quantize(Decimal(1)):,}" in sender.sent[0]["body"]
    engine_margin = _rows(tmp_path, f"SELECT margin, engine_margin FROM decisions WHERE request_id='{rid}' ORDER BY id")
    assert engine_margin[:2] == [("0.15", draft["margin"]), ("0.165", draft["margin"])]

    missing = first_in_bucket(client, "missing_info")
    mid, clar = missing["email"]["email_id"], missing["assessment"]["clarification"]
    edited = clar["body"] + "\n\nP.S. edited by the rep"
    r = act(client, mid, token, action="clarification_sent", note=edited)
    assert r.status_code == 200 and r.json()["outbound"]["body"] == edited
    assert sender.sent[-1] == {"to": clar["to"], "subject": clar["subject"], "body": edited}


def test_accept_link_works_once_and_is_unguessable(tmp_path, seeded_db):
    client, token, sender, _ = _setup(tmp_path, seeded_db)
    ids = [r["id"] for r in client.get("/api/requests", params={"bucket": "ready"}).json()["requests"]
           if "@" in r["from_email"]][:2]
    urls = []
    for rid in ids:
        assert act(client, rid, token, action="approved").status_code == 200
        urls.append(act(client, rid, token, action="quote_sent").json()["quote"]["accept_url"])
    tokens = [u.rsplit("/", 1)[1] for u in urls]
    assert tokens[0] != tokens[1] and all(len(t) >= 43 for t in tokens)  # 32 random bytes each
    assert not any(rid in t for rid, t in zip(ids, tokens))

    customer = TestClient(client.app)  # no session: the accept page is public
    path = urls[0].replace("http://localhost:8000", "")
    page = customer.get(path)
    assert page.status_code == 200 and "Accept" in page.text and page.headers["referrer-policy"] == "no-referrer"
    assert customer.post(path, follow_redirects=False).status_code == 303
    assert customer.post(path, follow_redirects=False).status_code == 303  # second click changes nothing
    assert _rows(tmp_path, "SELECT count(*) FROM acceptances") == [(1,)]
    log = client.get(f"/api/requests/{ids[0]}").json()["decisions"]
    assert [d["action"] for d in log].count("accepted") == 1 and log[-1]["by"] == "customer"
    assert "disabled" in customer.get(path).text
    assert customer.get("/accept/" + "x" * 43).status_code == 404
    near = tokens[1][:-1] + ("A" if not tokens[1].endswith("A") else "B")
    assert customer.post("/accept/" + near, follow_redirects=False).status_code == 404
    assert act(client, ids[0], token, action="rejected").status_code == 409  # processed


def test_failed_send_is_recorded_and_not_marked_sent(tmp_path, seeded_db):
    class Broken:
        name = "broken"

        def send(self, to, subject, body_text, **kw):
            raise ConnectionError("smtp down")

    client = demo_client(tmp_path, seeded_db, email_sender=Broken(), tms_recorder=RecordingTms())
    login(client)
    token = csrf(client)
    rid = first_in_bucket(client, "ready")["email"]["email_id"]
    assert act(client, rid, token, action="approved").status_code == 200
    r = act(client, rid, token, action="quote_sent")
    assert r.status_code == 502 and "smtp down" in r.json()["detail"]
    assert [d["action"] for d in client.get(f"/api/requests/{rid}").json()["decisions"]] == ["approved"]
    assert _rows(tmp_path, f"SELECT state FROM outbound_emails WHERE request_id='{rid}'") == [("failed",)]
    assert _rows(tmp_path, "SELECT count(*) FROM quotes") == [(0,)]
