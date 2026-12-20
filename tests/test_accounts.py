"""User accounts: the admin from the environment plus stored users (senior, rep), role enforcement on the
server, separation of duties on senior approval, session invalidation, lockout and the audit log."""
from __future__ import annotations

import shutil

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text

from quote_desk.app import accounts, auth
from quote_desk.app.db import Base, User, create_tables
from quote_desk.app.main import create_app
from tests.test_app_support import (
    DEMO_ENV,
    LIVE_PASSWORD,
    MESSAGE,
    RecordingSender,
    RecordingTms,
    act,
    csrf,
    demo_client,
    first_in_bucket,
    live_env,
    login,
    restore_data_dir,  # noqa: F401  (autouse fixture)
    seeded_db,  # noqa: F401  (fixture)
)

PW = "correct-horse-battery"


def headers(client) -> dict:
    return {"X-CSRF-Token": csrf(client)}


def add_user(admin_client, name="rita", role="rep", password=PW):
    r = admin_client.post("/api/users", json={"username": name, "password": password, "role": role},
                          headers=headers(admin_client))
    assert r.status_code == 201, r.text
    return r.json()


def session_for(admin_client, name, password=PW) -> TestClient:
    other = TestClient(admin_client.app)
    r = login(other, name, password)
    assert r.status_code == 303, r.text
    return other


@pytest.fixture
def desk(tmp_path, seeded_db):  # noqa: F811
    client = demo_client(tmp_path, seeded_db, email_sender=RecordingSender(), tms_recorder=RecordingTms())
    assert login(client).status_code == 303
    return client


def audit(client, **filters):
    return [e for e in client.get("/api/audit", params={"limit": 2000}).json()["entries"]
            if all(e.get(k) == v for k, v in filters.items())]


def ready_request(client) -> str:
    return first_in_bucket(client, "ready")["email"]["email_id"]


def ready_requests(client, n: int, skip: tuple = ()) -> list[str]:
    rows = client.get("/api/requests", params={"bucket": "ready"}).json()["requests"]
    ids = [r["id"] for r in rows if "@" in r["from_email"] and r["id"] not in skip]
    assert len(ids) >= n
    return ids[:n]


# --- user management ---------------------------------------------------------------------------------

def test_admin_adds_lists_changes_resets_deactivates_and_deletes_users(desk):
    u = add_user(desk, "Rita.Rep", "rep")
    assert u["username"] == "Rita.Rep" and u["role"] == "rep" and u["active"] is True
    assert "password" not in str(u) and "scrypt" not in str(u)
    listing = desk.get("/api/users").json()
    assert [x["username"] for x in listing["users"]] == ["Rita.Rep"] and listing["admin"] == "admin"
    assert "scrypt" not in desk.get("/api/users").text
    h = headers(desk)
    assert desk.patch(f"/api/users/{u['id']}", json={"role": "senior"}, headers=h).json()["role"] == "senior"
    assert desk.post(f"/api/users/{u['id']}/password", json={"password": "another-long-password"},
                     headers=h).status_code == 200
    assert desk.post(f"/api/users/{u['id']}/active", json={"active": False}, headers=h).json()["active"] is False
    assert desk.post(f"/api/users/{u['id']}/active", json={"active": True}, headers=h).json()["active"] is True
    assert desk.delete(f"/api/users/{u['id']}", headers=h).json() == {"ok": True}
    assert desk.get("/api/users").json()["users"] == []
    actions = [e["action"] for e in audit(desk, actor="admin") if e["action"].startswith("user_")]
    assert sorted(actions) == sorted(["user_created", "user_role_changed", "user_password_reset",
                                      "user_deactivated", "user_reactivated", "user_deleted"])
    assert desk.get("/admin/users").status_code == 200
    assert "Users" in desk.get("/admin/users").text


def test_account_rules(desk):
    h = headers(desk)
    add_user(desk, "rita", "rep")

    def create(**kw):
        body = {"username": "newuser", "password": PW, "role": "rep", **kw}
        return desk.post("/api/users", json=body, headers=h)

    assert create(username="RITA").status_code == 409  # names are case-insensitive
    assert create(username="Admin").status_code == 409  # the environment admin's name
    assert create(username="system").status_code == 409  # a name the logs use for the system
    assert create(username="customer").status_code == 409
    assert create(username="a b").status_code == 422 and create(username="ab").status_code == 422
    assert create(username="x" * 65).status_code == 422 and create(username="-bad").status_code == 422
    assert create(password="short-pw-1").status_code == 422  # under 12 characters
    assert create(password=" " * 14).status_code == 422
    assert create(role="admin").status_code == 422  # the admin only comes from the environment
    assert create(role="boss").status_code == 422
    assert create(username=5).status_code == 400
    assert desk.post("/api/users", content=b"[1]", headers={**h, "Content-Type": "application/json"}).status_code == 400
    assert desk.patch("/api/users/999", json={"role": "rep"}, headers=h).status_code == 404
    assert desk.delete("/api/users/999", headers=h).status_code == 404
    uid = desk.get("/api/users").json()["users"][0]["id"]
    assert desk.patch(f"/api/users/{uid}", json={"role": "admin"}, headers=h).status_code == 422
    assert desk.post(f"/api/users/{uid}/active", json={"active": "no"}, headers=h).status_code == 422
    assert create().status_code == 201


def test_user_management_needs_csrf(desk):
    r = desk.post("/api/users", json={"username": "newuser", "password": PW, "role": "rep"})
    assert r.status_code == 403


ADMIN_ENDPOINTS = [
    ("GET", "/admin/branding"), ("GET", "/admin/rate-sheets"), ("GET", "/admin/users"),
    ("GET", "/api/brand"), ("POST", "/api/brand"), ("POST", "/api/brand/reset"),
    ("GET", "/api/rate-sheets"), ("POST", "/api/rate-sheets/check"), ("POST", "/api/rate-sheets/import"),
    ("GET", "/api/users"), ("POST", "/api/users"), ("PATCH", "/api/users/1"), ("POST", "/api/users/1/password"),
    ("POST", "/api/users/1/active"), ("DELETE", "/api/users/1"),
]


@pytest.mark.parametrize("role", ["rep", "senior"])
def test_every_admin_endpoint_refuses_rep_and_senior(desk, role):
    add_user(desk, "someone", role)
    other = session_for(desk, "someone")
    h = headers(other)
    for method, path in ADMIN_ENDPOINTS:
        r = other.request(method, path, headers=h, json={} if method != "GET" else None)
        assert r.status_code == 403, (method, path, r.status_code)
        assert r.json()["detail"] == "this needs the admin account"
    # and nothing changed: the admin still sees one user, with the default kit
    assert len(desk.get("/api/users").json()["users"]) == 1
    # the logo route stays public, the desk works
    assert other.get("/").status_code == 200 and other.get("/api/status").status_code == 200


def test_admin_endpoints_need_a_login(desk):
    anon = TestClient(desk.app)
    for method, path in ADMIN_ENDPOINTS:
        r = anon.request(method, path, follow_redirects=False)
        assert r.status_code in (303, 401), (method, path)


def test_the_desk_page_tells_the_page_the_role(desk):
    add_user(desk, "rita", "rep")
    rep = session_for(desk, "rita")
    assert rep.get("/api/desk").json()["meta"]["server"]["role"] == "rep"
    assert desk.get("/api/desk").json()["meta"]["server"]["role"] == "admin"


# --- login and sessions ------------------------------------------------------------------------------

def test_stored_user_logs_in_and_acts_under_their_own_name(desk):
    add_user(desk, "Rita", "rep")
    rep = session_for(desk, "rita")  # any case
    assert rep.get("/api/desk").json()["meta"]["server"]["user"] == "Rita"
    rid = ready_request(rep)
    r = act(rep, rid, csrf(rep), action="approved")
    assert r.status_code == 200 and r.json()["entry"]["by"] == "Rita"
    entries = audit(desk, action="decision:approved", request_id=rid)
    assert [e["actor"] for e in entries] == ["Rita"]
    assert [e["actor"] for e in audit(desk, action="login")][:1] == ["Rita"]
    assert rep.post("/logout", headers=headers(rep)).status_code == 200


def test_bad_logins_for_stored_users_and_unknown_names(desk):
    add_user(desk, "rita")
    anon = TestClient(desk.app)
    assert login(anon, "rita", "wrong-password-here").status_code == 401
    assert login(anon, "nobody", "wrong-password-here").status_code == 401
    failed = audit(desk, action="login_failed")
    assert {e["actor"] for e in failed} >= {"rita"} and any(e["actor"].startswith("unknown user #") for e in failed)
    assert "nobody" not in str([e["actor"] for e in failed])


def test_unknown_names_cost_a_password_check(desk, monkeypatch):
    calls = []
    real = accounts.verify_password
    monkeypatch.setattr(accounts, "verify_password", lambda *a: (calls.append(1), real(*a))[1])
    anon = TestClient(desk.app)
    login(anon, "nobody", "whatever-password")
    assert len(calls) == 1  # the dummy hash is checked, as for a real account
    add_user(desk, "rita")
    calls.clear()
    login(anon, "rita", "wrong-password-here")
    assert len(calls) == 1


def from_address(desk, ip: str) -> TestClient:
    return TestClient(desk.app, client=(ip, 50000))


def test_a_wrong_password_limits_that_address_and_name_only(desk):
    add_user(desk, "rita")
    anon = from_address(desk, "10.0.0.1")
    codes = [login(anon, "rita", "wrong-password-here").status_code for _ in range(auth.MAX_FAILURES)]
    assert codes == [401] * auth.MAX_FAILURES
    locked = login(anon, "rita", PW)  # even the right password is refused from this address
    assert locked.status_code == 429 and int(locked.headers["Retry-After"]) > 0
    assert login(anon, "RITA ", PW).status_code == 429  # the name is compared case-folded
    # other names from the same address are not limited by the pair; other addresses are not limited at all
    assert login(anon, "someone-else", "x").status_code == 401
    assert login(from_address(desk, "10.0.0.2"), "rita", PW).status_code == 303


def test_unknown_names_cannot_tell_existing_from_absent_ones(desk):
    """Failed guesses with made-up names fill nothing that an existing or absent name shares."""
    add_user(desk, "alice")
    for i in range(auth.MAX_FAILURES):
        assert login(from_address(desk, "10.0.1.1"), f"made-up-{i}", "wrong-password-here").status_code == 401
    fresh = from_address(desk, "10.0.1.2")
    assert login(fresh, "alice", "wrong-password-here").status_code == 401
    assert login(fresh, "zed", "wrong-password-here").status_code == 401


def test_wrong_passwords_from_other_addresses_cannot_lock_out_a_name(desk):
    for i in range(auth.MAX_FAILURES + 3):
        assert login(from_address(desk, f"10.0.2.{i}"), "admin", "wrong-password-here").status_code == 401
    assert login(from_address(desk, "10.0.2.99"), "admin", "admin").status_code == 303


def test_login_limiter_keys_hold_no_global_name_key(desk):
    for name in ("admin", "nobody", "Nobody"):
        login(from_address(desk, "10.0.3.1"), name, "wrong-password-here")
    keys = {k for k in desk.app.state.login_limiter._fail if "10.0.3.1" in k}
    assert keys == {"ip:10.0.3.1", "pair:10.0.3.1|admin", "pair:10.0.3.1|nobody"}


def test_deactivated_user_cannot_log_in_and_loses_the_session(desk):
    u = add_user(desk, "rita")
    rep = session_for(desk, "rita")
    assert rep.get("/api/desk").status_code == 200
    h = headers(desk)
    assert desk.post(f"/api/users/{u['id']}/active", json={"active": False}, headers=h).status_code == 200
    assert rep.get("/api/desk").status_code == 401
    assert login(TestClient(desk.app), "rita", PW).status_code == 401
    assert any(e["detail"].get("reason") == "deactivated" for e in audit(desk, action="login_failed"))
    desk.post(f"/api/users/{u['id']}/active", json={"active": True}, headers=h)
    assert rep.get("/api/desk").status_code == 401  # the old session stays ended
    assert login(TestClient(desk.app), "rita", PW).status_code == 303  # a new login works


def test_password_reset_ends_sessions_and_changes_the_password(desk):
    u = add_user(desk, "rita")
    rep = session_for(desk, "rita")
    assert desk.post(f"/api/users/{u['id']}/password", json={"password": "a-brand-new-password"},
                     headers=headers(desk)).status_code == 200
    assert rep.get("/api/desk").status_code == 401
    assert login(TestClient(desk.app), "rita", PW).status_code == 401
    assert login(TestClient(desk.app), "rita", "a-brand-new-password").status_code == 303


def test_deleting_a_user_ends_the_session_and_a_role_change_applies_at_once(desk):
    u = add_user(desk, "rita", "senior")
    rep = session_for(desk, "rita")
    desk.patch(f"/api/users/{u['id']}", json={"role": "rep"}, headers=headers(desk))
    assert rep.get("/api/desk").json()["meta"]["server"]["role"] == "rep"  # no new login needed
    desk.delete(f"/api/users/{u['id']}", headers=headers(desk))
    assert rep.get("/api/desk").status_code == 401


def test_the_environment_admin_is_not_stored_and_keeps_working(desk):
    assert desk.get("/api/users").json()["users"] == []
    engine = desk.app.state.engine
    with engine.connect() as c:
        assert c.execute(text("SELECT count(*) FROM users")).scalar() == 0
    assert login(TestClient(desk.app), "admin", "wrong").status_code == 401


def test_a_stored_user_cannot_take_the_admin_name_later(tmp_path, seeded_db):
    """A stored account that matches the admin's name (the admin name changed after it was created) never
    gets in: the admin login takes the name, and an old stored session is refused."""
    client = demo_client(tmp_path, seeded_db)
    login(client)
    add_user(client, "rita")
    rita = session_for(client, "rita")
    client.app.state.accounts.admin_user = "x"
    with client.app.state.sessions() as s:
        row = s.query(User).one()
        row.username, row.username_key = "admin", "admin"
        s.commit()
    assert rita.get("/api/desk").status_code == 401


# --- roles on the desk -------------------------------------------------------------------------------

def senior_review_request(client) -> str:
    return next(r["email"]["email_id"] for r in client.get("/api/desk").json()["records"]
                if r["assessment"]["bucket"] == "senior_review" and (r["assessment"]["draft"] or {}).get("status") == "priced")


def test_rep_cannot_give_senior_approval_but_a_senior_and_the_admin_can(desk):
    add_user(desk, "rita", "rep")
    add_user(desk, "sam", "senior")
    rep, senior = session_for(desk, "rita"), session_for(desk, "sam")
    rid = senior_review_request(desk)
    r = act(rep, rid, csrf(rep), action="senior_approved")
    assert r.status_code == 403 and "senior or admin" in r.json()["detail"]
    assert act(rep, rid, csrf(rep), action="senior_approved", margin_pct="1").status_code == 403
    assert not audit(desk, action="decision:senior_approved", request_id=rid)
    ok = act(senior, rid, csrf(senior), action="senior_approved")
    assert ok.status_code == 200 and ok.json()["entry"]["by"] == "sam"
    admin_rid = next(r["email"]["email_id"] for r in desk.get("/api/desk").json()["records"]
                     if r["assessment"]["bucket"] == "senior_review" and r["email"]["email_id"] != rid
                     and (r["assessment"]["draft"] or {}).get("status") == "priced")
    assert act(desk, admin_rid, csrf(desk), action="senior_approved").status_code == 200


def test_rep_can_work_the_queue_and_escalate(desk):
    add_user(desk, "rita", "rep")
    rep = session_for(desk, "rita")
    rid = ready_request(rep)
    assert act(rep, rid, csrf(rep), action="escalated", margin_pct="7.5", note="margin below floor").status_code == 200
    # below the floor: a rep cannot approve it normally either
    assert act(rep, rid, csrf(rep), action="approved", margin_pct="7.5").status_code == 409
    assert rep.post("/api/requests", json=MESSAGE, headers=headers(rep)).status_code == 201


def test_whoever_escalated_cannot_give_the_senior_approval_while_another_exists(desk):
    add_user(desk, "rita", "rep")
    add_user(desk, "sam", "senior")
    rep, senior = session_for(desk, "rita"), session_for(desk, "sam")
    rid = ready_request(desk)
    assert act(senior, rid, csrf(senior), action="escalated", margin_pct="7.5").status_code == 200
    own = act(senior, rid, csrf(senior), action="senior_approved", margin_pct="7.5", note="strategic customer")
    assert own.status_code == 403 and "another senior or the admin" in own.json()["detail"]
    assert act(rep, rid, csrf(rep), action="senior_approved", margin_pct="7.5", note="x").status_code == 403
    # the admin is another senior-capable account
    done = act(desk, rid, csrf(desk), action="senior_approved", margin_pct="7.5", note="strategic customer")
    assert done.status_code == 200
    detail = audit(desk, action="decision:senior_approved", request_id=rid)[0]
    assert detail["actor"] == "admin" and detail["detail"]["escalated_by"] == "sam"
    assert audit(desk, action="decision:escalated", request_id=rid)[0]["actor"] == "sam"
    assert "separation_waived" not in detail["detail"]


def test_a_rep_escalates_and_a_senior_approves(desk):
    add_user(desk, "rita", "rep")
    add_user(desk, "sam", "senior")
    rep, senior = session_for(desk, "rita"), session_for(desk, "sam")
    rid = ready_request(desk)
    assert act(rep, rid, csrf(rep), action="escalated", margin_pct="7.5").status_code == 200
    assert act(senior, rid, csrf(senior), action="senior_approved", margin_pct="7.5", note="strategic").status_code == 200
    d = audit(desk, action="decision:senior_approved", request_id=rid)[0]
    assert d["actor"] == "sam" and d["detail"]["escalated_by"] == "rita"


def test_admin_escalates_then_another_senior_must_approve(desk):
    add_user(desk, "sam", "senior")
    rid = ready_request(desk)
    assert act(desk, rid, csrf(desk), action="escalated", margin_pct="7.5").status_code == 200
    assert act(desk, rid, csrf(desk), action="senior_approved", margin_pct="7.5", note="x").status_code == 403
    senior = session_for(desk, "sam")
    assert act(senior, rid, csrf(senior), action="senior_approved", margin_pct="7.5", note="x").status_code == 200


def test_single_user_installation_can_escalate_and_approve(desk):
    """Admin alone, or admin plus reps and inactive seniors: no other senior-capable account exists."""
    rid = ready_request(desk)
    assert act(desk, rid, csrf(desk), action="escalated", margin_pct="7.5").status_code == 200
    r = act(desk, rid, csrf(desk), action="senior_approved", margin_pct="7.5", note="only one of us")
    assert r.status_code == 200
    d = audit(desk, action="decision:senior_approved", request_id=rid)[0]["detail"]
    assert d["escalated_by"] == "admin" and d["separation_waived"]
    # reps do not count as senior-capable; an inactive senior does not either
    add_user(desk, "rita", "rep")
    s = add_user(desk, "sam", "senior")
    desk.post(f"/api/users/{s['id']}/active", json={"active": False}, headers=headers(desk))
    other = ready_requests(desk, 1, skip=(rid,))[0]
    assert act(desk, other, csrf(desk), action="escalated", margin_pct="7.5").status_code == 200
    assert act(desk, other, csrf(desk), action="senior_approved", margin_pct="7.5", note="x").status_code == 200
    # reactivating the senior brings the rule back
    desk.post(f"/api/users/{s['id']}/active", json={"active": True}, headers=headers(desk))
    third = ready_requests(desk, 1, skip=(rid, other))[0]
    assert act(desk, third, csrf(desk), action="escalated", margin_pct="7.5").status_code == 200
    assert act(desk, third, csrf(desk), action="senior_approved", margin_pct="7.5", note="x").status_code == 403


def test_a_senior_alone_with_the_admin_cannot_approve_their_own_escalation(desk):
    """The admin always counts as another senior-capable account for a stored senior."""
    add_user(desk, "sam", "senior")
    senior = session_for(desk, "sam")
    rid = ready_request(desk)
    act(senior, rid, csrf(senior), action="escalated", margin_pct="7.5")
    assert act(senior, rid, csrf(senior), action="senior_approved", margin_pct="7.5", note="x").status_code == 403


def test_rep_actions_are_logged_under_the_rep(desk):
    add_user(desk, "rita", "rep")
    rep = session_for(desk, "rita")
    rid = ready_request(rep)
    assert rep.post(f"/api/requests/{rid}/reprocess", headers=headers(rep)).status_code in (200, 409)
    assert act(rep, rid, csrf(rep), action="rejected", note="no").status_code == 200
    assert [e["actor"] for e in audit(desk, request_id=rid, action="decision:rejected")] == ["rita"]


# --- schema ------------------------------------------------------------------------------------------

def test_an_existing_database_gains_the_users_table_without_losing_data(tmp_path):
    url = f"sqlite:///{tmp_path / 'old.sqlite3'}"
    engine = create_engine(url)
    old_tables = [t for t in Base.metadata.sorted_tables if t.name != "users"]
    Base.metadata.create_all(engine, tables=old_tables)  # the schema before accounts existed
    with engine.begin() as c:
        c.execute(text("INSERT INTO audit_log (at, actor, action, detail) VALUES ('2026-01-01T00:00:00Z', "
                       "'admin', 'login', '{}')"))
    assert "users" not in {r[0] for r in engine.connect().execute(text("SELECT name FROM sqlite_master"))}
    create_tables(engine)
    create_tables(engine)  # idempotent
    with engine.connect() as c:
        assert c.execute(text("SELECT count(*) FROM audit_log")).scalar() == 1
        assert c.execute(text("SELECT count(*) FROM users")).scalar() == 0
        cols = {r[1] for r in c.execute(text("PRAGMA table_info(users)"))}
    assert {"username", "username_key", "password_hash", "role", "active", "token_version",
            "created_at", "updated_at"} <= cols


def test_demo_purge_removes_accounts_made_in_demo_mode(tmp_path, seeded_db):
    db = tmp_path / "live.sqlite3"
    shutil.copy(seeded_db, db)
    env = live_env(tmp_path)
    engine = create_engine(f"sqlite:///{db}")
    create_tables(engine)
    with engine.begin() as c:
        c.execute(text("INSERT INTO users (username, username_key, password_hash, role, active, token_version, "
                       "created_at, updated_at) VALUES ('rita','rita','x','rep',1,1,'t','t')"))
    engine.dispose()
    with pytest.raises(auth.StartupRefused):
        create_app(environ=env)
    app = create_app(environ={**env, "QUOTE_DESK_PURGE_DEMO_DATA": "1"})
    with app.state.engine.connect() as c:
        assert c.execute(text("SELECT count(*) FROM users")).scalar() == 0
    app.state.engine.dispose()


def test_live_mode_the_admin_password_still_comes_only_from_the_environment(tmp_path):
    app = create_app(environ=live_env(tmp_path), email_sender=RecordingSender(), tms_recorder=RecordingTms())
    client = TestClient(app, base_url="https://testserver")
    assert login(client, "admin", LIVE_PASSWORD).status_code == 303
    add_user(client, "rita", "rep")
    assert login(TestClient(app, base_url="https://testserver"), "admin", "admin").status_code == 401
    assert login(TestClient(app, base_url="https://testserver"), "rita", PW).status_code == 303
    assert DEMO_ENV  # the demo env is unchanged


def test_a_deleted_accounts_cookie_does_not_fit_a_new_account_of_the_same_name():
    """Where the database reuses a deleted row's id, the starting token version still differs."""
    from quote_desk.app import accounts as acc
    from quote_desk.app.db import create_tables, make_engine, make_sessionmaker

    engine = make_engine("sqlite://")
    create_tables(engine)
    book = acc.Accounts(make_sessionmaker(engine), "admin")
    versions = set()
    for _ in range(5):
        row = book.create("admin", "dana", "a-long-password-1", "rep")
        with book.sessions() as s:
            versions.add(s.get(acc.User, row["id"]).token_version)
        book.delete("admin", row["id"])
    assert len(versions) == 5


# --- the audit log is for the admin, except desk work ------------------------------------------------------

ACCOUNT_ACTIONS = {"user_created", "user_role_changed", "user_password_reset", "user_deactivated",
                   "user_reactivated", "user_deleted", "login", "login_failed", "logout"}


@pytest.mark.parametrize("role", ["rep", "senior"])
def test_non_admins_see_desk_work_in_the_audit_log_but_not_account_or_login_entries(desk, role):
    u = add_user(desk, "rita", role)
    login(TestClient(desk.app), "rita", "wrong-password-here")  # a failed login, with an address
    rid = ready_request(desk)
    assert act(desk, rid, csrf(desk), action="approved").status_code == 200
    desk.post(f"/api/users/{u['id']}/active", json={"active": False}, headers=headers(desk))
    desk.post(f"/api/users/{u['id']}/active", json={"active": True}, headers=headers(desk))
    everything = {e["action"] for e in desk.get("/api/audit", params={"limit": 2000}).json()["entries"]}
    assert {"user_created", "user_deactivated", "login", "login_failed"} <= everything  # the admin sees all
    user = session_for(desk, "rita")
    seen = user.get("/api/audit", params={"limit": 2000}).json()["entries"]
    actions = {e["action"] for e in seen}
    assert "decision:approved" in actions and not actions & ACCOUNT_ACTIONS
    assert not {a for a in actions if a.startswith(("user_", "brand_", "rate_sheets", "demo_"))}
    assert "ip" not in str(seen) and "deactivated" not in str(seen)
    # with a request filter, and with the limit applied after the filter
    assert user.get("/api/audit", params={"request_id": rid}).json()["entries"]
    assert len(user.get("/api/audit", params={"limit": 1}).json()["entries"]) == 1


def test_an_audit_action_nobody_listed_is_admin_only(desk):
    from quote_desk.app.db import AuditEntry
    with desk.app.state.sessions() as s:
        s.add(AuditEntry(actor="admin", action="something_new", detail={"x": 1}))
        s.commit()
    add_user(desk, "rita")
    assert "something_new" in {e["action"] for e in audit(desk)}
    rep = session_for(desk, "rita")
    assert "something_new" not in {e["action"] for e in rep.get("/api/audit", params={"limit": 2000}).json()["entries"]}


# --- two creates of the same name at the same moment ---------------------------------------------------------

def test_a_create_that_loses_the_race_for_a_name_is_a_409_not_a_500(desk, monkeypatch):
    add_user(desk, "first")
    real = accounts.find_by_name
    calls = []

    def blind_once(s, name):  # the check says "free" although the other request has just committed
        calls.append(name)
        return None if len(calls) == 1 else real(s, name)

    monkeypatch.setattr(accounts, "find_by_name", blind_once)
    r = desk.post("/api/users", json={"username": "first", "password": PW, "role": "rep"}, headers=headers(desk))
    assert r.status_code == 409 and r.json()["detail"] == "That user name is already taken."
    assert len(desk.get("/api/users").json()["users"]) == 1
    assert [e["action"] for e in audit(desk)].count("user_created") == 1  # nothing was audited for the loser


def test_successful_logins_do_not_use_up_the_address_budget():
    from quote_desk.app.auth import RateLimiter, login_keys

    limiter = RateLimiter(limits={"ip:": 3})
    for i in range(10):  # ten people behind one address sign in correctly
        keys = login_keys("10.0.0.1", f"user{i}")
        assert limiter.reserve(*keys) == 0
        limiter.reset(keys[1])
        limiter.forgive(keys[0])
    assert limiter.blocked("ip:10.0.0.1") == 0
    for i in range(3):  # failures still count
        assert limiter.reserve(*login_keys("10.0.0.1", f"guess{i}")) == 0
    assert limiter.reserve(*login_keys("10.0.0.1", "guess9")) > 0
