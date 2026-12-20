"""Server application: start-up rules, demo mode, login, CSRF, access control and intake."""
from __future__ import annotations

import builtins
import io
from collections import Counter

import pytest
from fastapi.testclient import TestClient

from quote_desk import config, render
from quote_desk.app import auth
from quote_desk.app.main import create_app
from quote_desk.providers.fake import FakeProvider
from tests.test_app_support import (
    EXTRACTION,
    LIVE_PASSWORD,
    MESSAGE,
    csrf,
    demo_client,
    live_env,
    login,
    payload_of,  # noqa: F401  (fixtures)
    restore_data_dir,
    seeded_db,
)

FAKE = config.LLMSettings("fake", "fake-model", None, None)


# --- configuration and start-up ---------------------------------------------------------------

def test_demo_mode_follows_the_flag_then_the_provider():
    assert config.is_demo({"QUOTE_DESK_DEMO": "1", "QUOTE_DESK_LLM_PROVIDER": "anthropic"})
    assert not config.is_demo({"QUOTE_DESK_DEMO": "0"})
    assert config.is_demo({})
    assert not config.is_demo({"QUOTE_DESK_LLM_PROVIDER": "anthropic"})


@pytest.mark.parametrize("drop, set_, message", [
    ("QUOTE_DESK_SECRET_KEY", {}, "QUOTE_DESK_SECRET_KEY is not set"),
    ("QUOTE_DESK_ADMIN_PASSWORD", {}, "QUOTE_DESK_ADMIN_PASSWORD is not set"),
    (None, {"QUOTE_DESK_ADMIN_PASSWORD": "admin"}, 'must not be "admin"'),
    (None, {"QUOTE_DESK_DATA_DIR": str(config.DEMO_DIR)}, "inside demo/"),
])
def test_refuses_to_start_outside_demo_mode_with_unsafe_settings(tmp_path, drop, set_, message):
    env = live_env(tmp_path)
    env.pop(drop, None) if drop else None
    env.update(set_)
    with pytest.raises(auth.StartupRefused, match=message):
        create_app(environ=env)


def test_starts_outside_demo_mode_with_safe_settings(tmp_path):
    client = TestClient(create_app(environ=live_env(tmp_path)), base_url="https://testserver")
    assert client.get("/healthz").json() == {"status": "ok"}  # no mode, no detail on the public route
    assert "admin</b> with password" not in client.get("/login").text  # the demo hint is not shown


def test_demo_seeds_every_recorded_request_with_the_same_buckets(tmp_path, seeded_db):
    client = demo_client(tmp_path, seeded_db)
    login(client)
    expected = Counter(r["assessment"]["bucket"] for r in render.build_from_run(render.latest_run())["records"])
    status = client.get("/api/status").json()
    assert status["demo"] and sum(status["buckets"].values()) == 300
    assert Counter(status["buckets"]) == expected
    data = client.get("/api/desk").json()
    assert len(data["records"]) == 300 and data["decisions"] == {}
    by_id = {r["email"]["email_id"]: r for r in data["records"]}
    assert [f["email_id"] for f in by_id["E0015"]["followups"]] == ["E0048"]  # links kept


def test_demo_seeding_runs_once(tmp_path, seeded_db):
    client = demo_client(tmp_path, seeded_db)
    assert client.app.state.seeded == 0
    login(client)
    assert sum(client.get("/api/status").json()["buckets"].values()) == 300


def test_no_demo_data_is_loaded_outside_demo_mode(tmp_path, monkeypatch):
    opened = []
    real_open = io.open

    def spy(file, *args, **kwargs):
        opened.append(str(file))
        return real_open(file, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", spy)
    monkeypatch.setattr(io, "open", spy)
    env = live_env(tmp_path)
    app = create_app(environ=env, provider=FakeProvider(script={"fake-model": [EXTRACTION]}), llm_settings=FAKE)
    client = TestClient(app, base_url="https://testserver")
    assert login(client, "admin", LIVE_PASSWORD).status_code == 303
    assert client.get("/api/requests").json()["requests"] == []
    res = client.post("/api/requests", json=MESSAGE, headers={"X-CSRF-Token": csrf(client)}).json()
    assert res["bucket"] == "ready"
    assert config.RATE_SHEETS_DIR == tmp_path / "data" / "rate_sheets"
    demo = str(config.DEMO_DIR)
    assert not [p for p in opened if p.startswith(demo)]
    record = client.get(f"/api/requests/{res['id']}").json()
    assert all(line["sheet"] for line in record["assessment"]["draft"]["cost_lines"])


# --- login, logout, CSRF, access control -----------------------------------------------------

def test_login_page_shows_the_demo_default(tmp_path, seeded_db):
    client = demo_client(tmp_path, seeded_db)
    page = client.get("/login")
    assert page.status_code == 200 and "<b>admin</b> with password <b>admin</b>" in page.text


def test_login_and_logout(tmp_path, seeded_db):
    client = demo_client(tmp_path, seeded_db)
    assert login(client, "admin", "wrong").status_code == 401
    r = login(client)
    assert r.status_code == 303 and r.headers["location"] == "/"
    cookie = r.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=lax" in cookie
    page = client.get("/")
    assert page.status_code == 200
    data = payload_of(page.text)
    assert data["meta"]["server"]["user"] == "admin" and len(data["records"]) == 300
    assert client.post("/logout", headers={"X-CSRF-Token": data["meta"]["server"]["csrf"]}).status_code == 200
    assert client.get("/api/desk").status_code == 401
    audit_actions = [e["action"] for e in _audit(tmp_path, seeded_db)]
    assert "login_failed" in audit_actions and "login" in audit_actions and "logout" in audit_actions


def _audit(tmp_path, seeded_db):
    from sqlalchemy import create_engine, text
    engine = create_engine(f"sqlite:///{tmp_path / 'demo.sqlite3'}")
    with engine.connect() as c:
        return [{"action": a} for (a,) in c.execute(text("SELECT action FROM audit_log"))]


def test_login_needs_the_form_token(tmp_path, seeded_db):
    client = demo_client(tmp_path, seeded_db)
    client.get("/login")
    r = client.post("/login", data={"username": "admin", "password": "admin", "csrf": "forged"})
    assert r.status_code == 403
    assert client.get("/api/desk").status_code == 401


def test_failed_logins_are_rate_limited(tmp_path, seeded_db):
    client = demo_client(tmp_path, seeded_db)
    for _ in range(auth.MAX_FAILURES):
        assert login(client, "admin", "nope").status_code == 401
    r = login(client)  # right password, but blocked for now
    assert r.status_code == 429 and int(r.headers["retry-after"]) > 0


def test_state_changes_need_the_csrf_token(tmp_path, seeded_db):
    client = demo_client(tmp_path, seeded_db)
    login(client)
    for headers in ({}, {"X-CSRF-Token": "wrong"}):
        r = client.post("/api/requests/E0004/actions", json={"action": "rejected"}, headers=headers)
        assert r.status_code == 403
        assert client.post("/api/requests", json=MESSAGE, headers=headers).status_code == 403
    assert client.get("/api/requests/E0004").json()["decisions"] == []


def test_everything_but_the_public_routes_needs_login(tmp_path, seeded_db):
    client = demo_client(tmp_path, seeded_db)
    assert client.get("/", follow_redirects=False).headers["location"] == "/login"
    # public by design: the webhooks check their own secrets, the logo route serves only the kit's logos
    public = {"/login", "/healthz", "/accept/{token}", "/webhooks/microsoft-graph", "/webhooks/web-form",
              "/brand/logo/{slot}"}
    checked = 0
    for route in client.app.routes:
        path = getattr(route, "path", "")
        if path in public or not getattr(route, "methods", None):
            continue
        url = (path.replace("{request_id}", "E0004").replace("{position}", "0").replace("{page}", "1"))
        for method in route.methods - {"HEAD"}:
            r = client.request(method, url, follow_redirects=False)
            assert r.status_code in (401, 303), (method, path, r.status_code)
            checked += 1
    assert checked >= 10
    assert client.get("/healthz").status_code == 200


# --- intake -------------------------------------------------------------------------------

def test_intake_runs_the_pipeline_with_the_fake_provider(tmp_path, seeded_db):
    fake = FakeProvider(script={"fake-model": [EXTRACTION]})
    client = demo_client(tmp_path, seeded_db, provider=fake, llm_settings=FAKE)
    login(client)
    r = client.post("/api/requests", json=MESSAGE, headers={"X-CSRF-Token": csrf(client)})
    assert r.status_code == 201
    res = r.json()
    assert res["id"] == "R00001" and res["status"] == "ok" and res["bucket"] == "ready"
    assert fake.calls == ["fake-model"]
    rec = client.get(f"/api/requests/{res['id']}").json()
    assert rec["checks"]["origin_city"]["status"] == "confirmed"
    draft = rec["assessment"]["draft"]
    assert draft["service"] == "ftl" and draft["status"] == "priced" and draft["cost_lines"][0]["sheet"]
    assert rec["ai"]["final_model"] == "fake-model" and rec["pipeline"]["source"] == "manual"


def test_intake_without_a_provider_is_stored_and_flagged(tmp_path, seeded_db):
    client = demo_client(tmp_path, seeded_db)  # demo mode, no provider configured
    login(client)
    res = client.post("/api/requests", json=MESSAGE, headers={"X-CSRF-Token": csrf(client)}).json()
    assert res["status"] == "extraction_failed" and "QUOTE_DESK_LLM_PROVIDER" in res["error"]
    assert res["bucket"] == "unreadable"
    rec = client.get(f"/api/requests/{res['id']}").json()
    assert rec["assessment"]["clarification"] is None
    assert any("QUOTE_DESK_LLM_PROVIDER" in w for w in rec["assessment"]["warnings"])
    assert rec["email"]["body"] == MESSAGE["body"]


def test_intake_survives_a_provider_error(tmp_path, seeded_db):
    fake = FakeProvider(script={"fake-model": [RuntimeError("network down"), RuntimeError("network down")]})
    client = demo_client(tmp_path, seeded_db, provider=fake, llm_settings=FAKE)
    login(client)
    res = client.post("/api/requests", json=MESSAGE, headers={"X-CSRF-Token": csrf(client)}).json()
    assert res["status"] == "extraction_failed" and "network down" in res["error"]
    assert res["bucket"] == "unreadable"


def test_intake_stores_attachments_for_parsing_again(tmp_path, seeded_db):
    import base64
    fake = FakeProvider(script={"fake-model": [EXTRACTION, EXTRACTION]})
    client = demo_client(tmp_path, seeded_db, provider=fake, llm_settings=FAKE)
    login(client)
    token = csrf(client)
    # a fixed readable workbook: directory order differs between machines, and some demo files are damaged on purpose
    xlsx = config.DEMO_DIR / "inbox" / "attachments" / "E0258_packing_list.xlsx"
    body = {**MESSAGE, "attachments": [{"filename": "../../list.xlsx",
                                        "content_base64": base64.b64encode(xlsx.read_bytes()).decode()}]}
    res = client.post("/api/requests", json=body, headers={"X-CSRF-Token": token}).json()
    rec = client.get(f"/api/requests/{res['id']}").json()
    assert rec["attachments"][0]["name"] == "list.xlsx" and rec["attachments"][0]["status"] == "ok"
    assert client.get(f"/api/requests/{res['id']}/attachments/0").content == xlsx.read_bytes()
    again = client.post(f"/api/requests/{res['id']}/reprocess", headers={"X-CSRF-Token": token}).json()
    assert again["status"] == "ok" and fake.calls == ["fake-model", "fake-model"]


def test_desk_page_is_served_with_the_brand_kit_and_server_mode(tmp_path, seeded_db):
    client = demo_client(tmp_path, seeded_db)
    login(client)
    html = client.get("/").text
    assert "__BRAND_" not in html and "__DESK_DATA__" not in html and "--accent:" in html
    data = payload_of(html)
    assert data["meta"]["server"]["demo"] is True and data["meta"]["server"]["simulated"]["email"] is True
    page = next(p for r in data["records"] for a in r["attachments"] for p in a["pages"])
    assert page["image"].startswith("/api/requests/")
    assert client.get(page["image"]).headers["content-type"] == "image/png"
    assert client.get("/").headers["content-security-policy"].startswith("default-src 'self'")
