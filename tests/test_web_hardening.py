"""Server hardening: implicit demo mode, demo and live data kept apart, login limiter, start-up checks on
the password and public address, body limit, CSP nonce, health check, audit of failed logins, the desk
page's placeholder filling, keyboard access and highlight contrast."""
from __future__ import annotations

import logging
import re
import shutil
import threading

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text

from quote_desk import brand, config, render
from quote_desk.app import auth, main
from quote_desk.app.main import create_app
from quote_desk.providers.fake import FakeProvider
from tests.test_app_support import (  # noqa: F401
    DEMO_ENV,
    EXTRACTION,
    LIVE_PASSWORD,
    MESSAGE,
    csrf,
    demo_client,
    live_env,
    login,
    restore_data_dir,
    seeded_db,
)

FAKE = config.LLMSettings("fake", "fake-model", None, None)


def live_app(env, answers=1):
    return create_app(environ=env, provider=FakeProvider(script={"fake-model": [EXTRACTION] * answers}),
                      llm_settings=FAKE)


def sql(path, query):
    engine = create_engine(f"sqlite:///{path}")
    try:
        with engine.connect() as c:
            return c.execute(text(query)).all()
    finally:
        engine.dispose()


# --- implicit demo mode refuses any real setting ---------------------------------------------------

@pytest.mark.parametrize("variable", ["ANTHROPIC_API_KEY", "OPENAI_API_KEY", "QUOTE_DESK_SECRET_KEY",
                                      "QUOTE_DESK_PUBLIC_URL", "QUOTE_DESK_ADMIN_USER", "SMTP_USER", "SMTP_PASSWORD",
                                      "SMTP_PORT", "GOFREIGHT_BASE_URL", "QUOTE_DESK_LLM_MODEL",
                                      "WEBFORM_REPLAY_WINDOW_SECONDS"])
def test_implicit_demo_refuses_every_app_setting(variable):
    env = {"QUOTE_DESK_DATABASE_URL": main.COMPOSE_DATABASE_URL.format(password="quote_desk"), variable: "x"}
    with pytest.raises(auth.StartupRefused, match="QUOTE_DESK_DEMO=1") as e:
        main.check_implicit_demo(env, config.app_settings(env))
    assert variable in str(e.value) and "QUOTE_DESK_DATABASE_URL" not in str(e.value)


def test_implicit_demo_refuses_a_database_of_your_own():
    env = {"QUOTE_DESK_DATABASE_URL": "postgresql+psycopg://desk:s3cret@prod-db:5432/quotes"}
    with pytest.raises(auth.StartupRefused, match="QUOTE_DESK_DATABASE_URL"):
        main.check_implicit_demo(env, config.app_settings(env))


@pytest.mark.parametrize("password", [None, "another-pg-password"])
def test_implicit_demo_allows_what_docker_compose_sets_by_default(password):
    env = {"QUOTE_DESK_DATABASE_URL": main.COMPOSE_DATABASE_URL.format(password=password or "quote_desk"),
           "QUOTE_DESK_DATA_DIR": "/app/data", "QUOTE_DESK_PORT": "8001", "FORWARDED_ALLOW_IPS": "127.0.0.1",
           "QUOTE_DESK_SECRET_KEY": "", "PATH": "/usr/bin", "HOME": "/home/desk"}
    if password:
        env["POSTGRES_PASSWORD"] = password
    settings = config.app_settings(env)
    assert settings.demo
    main.check_implicit_demo(env, settings)  # does not raise
    main.check_implicit_demo({"QUOTE_DESK_DEMO": "1", "ANTHROPIC_API_KEY": "x"},
                             config.app_settings({"QUOTE_DESK_DEMO": "1"}))  # explicit demo: allowed


# --- demo data and live data never mix ----------------------------------------------------------------

def test_demo_mode_refuses_a_live_database(tmp_path):
    env = live_env(tmp_path)
    client = TestClient(live_app(env), base_url="https://testserver")
    login(client, "admin", LIVE_PASSWORD)
    assert client.post("/api/requests", json=MESSAGE, headers={"X-CSRF-Token": csrf(client)}).status_code == 201
    client.app.state.engine.dispose()
    with pytest.raises(auth.StartupRefused, match="real request"):
        create_app(environ={"QUOTE_DESK_DATABASE_URL": env["QUOTE_DESK_DATABASE_URL"], **DEMO_ENV})


def test_demo_restarts_on_its_own_database_after_a_manual_request(tmp_path, seeded_db):
    client = demo_client(tmp_path, seeded_db)
    login(client)
    assert client.post("/api/requests", json=MESSAGE, headers={"X-CSRF-Token": csrf(client)}).status_code == 201
    client.app.state.engine.dispose()
    again = create_app(environ={"QUOTE_DESK_DATABASE_URL": f"sqlite:///{tmp_path / 'demo.sqlite3'}", **DEMO_ENV})
    assert again.state.seeded == 0


def test_live_mode_refuses_the_demo_database_unless_told_to_purge_it(tmp_path, seeded_db):
    db = tmp_path / "live.sqlite3"
    shutil.copy(seeded_db, db)
    env = live_env(tmp_path)
    assert env["QUOTE_DESK_DATABASE_URL"].endswith("live.sqlite3")
    with pytest.raises(auth.StartupRefused, match="QUOTE_DESK_PURGE_DEMO_DATA=1"):
        live_app(env)
    app = live_app({**env, "QUOTE_DESK_PURGE_DEMO_DATA": "1"})
    assert app.state.demo_purged == 300
    app.state.engine.dispose()
    assert sql(db, "SELECT count(*) FROM requests") == [(0,)]
    assert sql(db, "SELECT count(*) FROM pipeline_results") == [(0,)]
    assert sql(db, "SELECT count(*) FROM audit_log WHERE action = 'demo_seeded'") == [(0,)]
    assert sql(db, "SELECT count(*) FROM audit_log WHERE action = 'demo_purged'") == [(1,)]
    live_app(env).state.engine.dispose()  # a clean database: starts without the flag


def test_demo_brand_kit_is_kept_apart_from_the_live_one(tmp_path):
    data = tmp_path / "data"
    demo_state = config.app_state_dir({"QUOTE_DESK_DEMO": "1", "QUOTE_DESK_DATA_DIR": str(data)})
    live_state = config.app_state_dir({"QUOTE_DESK_DEMO": "0", "QUOTE_DESK_DATA_DIR": str(data)})
    assert live_state == data.resolve() and demo_state == data.resolve() / config.DEMO_STATE_SUBDIR
    assert config.app_state_dir({"QUOTE_DESK_DEMO": "1"}) == (config.REPO_DIR / "var" / "demo-state").resolve()
    assert config.app_state_dir({"QUOTE_DESK_DEMO": "1", "QUOTE_DESK_DATA_DIR": str(config.DEMO_DIR)}) \
        == (config.REPO_DIR / "var" / "demo-state").resolve()


# --- login limiter -------------------------------------------------------------------------------------

def test_concurrent_wrong_passwords_cannot_pass_the_limit():
    limiter = auth.RateLimiter()
    results, start = [], threading.Barrier(60)

    def attempt():
        start.wait()
        results.append(limiter.reserve("ip:1.2.3.4", "user:admin"))

    threads = [threading.Thread(target=attempt) for _ in range(60)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sum(1 for w in results if w == 0) == auth.MAX_FAILURES
    assert limiter.blocked("user:admin") > 0


def test_limiter_drops_expired_entries_and_caps_its_size():
    now = [0.0]
    limiter = auth.RateLimiter(max_failures=2, window=10, max_keys=3, clock=lambda: now[0])
    limiter.reserve("user:admin")
    for i in range(10):
        limiter.reserve(f"ip:10.0.0.{i}")
    assert len(limiter) == 3 and "user:admin" not in limiter._fail  # the least recently used entries go
    now[0] = 100
    assert limiter.blocked("user:admin", "ip:10.0.0.9") == 0 and len(limiter) == 2
    assert limiter.reserve("user:admin") == 0 and limiter.reserve("user:admin") == 0
    assert limiter.reserve("user:admin") > 0
    limiter.reset("user:admin")
    assert limiter.reserve("user:admin") == 0


def test_unknown_user_names_get_pair_keys_and_are_not_audited_verbatim(tmp_path, seeded_db):
    client = demo_client(tmp_path, seeded_db)
    for i in range(3):
        assert login(client, f"my secret password {i}", "x").status_code == 401
    keys = set(client.app.state.login_limiter._fail)
    assert "ip:testclient" in keys and len(keys) == 4 and all(k.startswith(("ip:", "pair:testclient|")) for k in keys)
    client.app.state.engine.dispose()
    actors = [a for (a,) in sql(tmp_path / "demo.sqlite3", "SELECT actor FROM audit_log WHERE action = 'login_failed'")]
    assert len(actors) == 3 and all(a.startswith("unknown user #") for a in actors)
    assert not any("secret" in a for a in actors)


# --- start-up checks outside demo mode -------------------------------------------------------------------

def test_short_admin_password_is_refused(tmp_path):
    with pytest.raises(auth.StartupRefused, match="at least 12 characters"):
        create_app(environ={**live_env(tmp_path), "QUOTE_DESK_ADMIN_PASSWORD": "short-pass1"})


@pytest.mark.parametrize("url, problem", [
    (None, "QUOTE_DESK_PUBLIC_URL is not set"),
    ("http://quotes.example.com", "must use https://"),
    ("ftp://quotes.example.com", "must be an https://"),
    ("https://", "must be an https://"),
])
def test_public_address_must_be_set_and_https(tmp_path, url, problem):
    env = live_env(tmp_path)
    env.pop("QUOTE_DESK_PUBLIC_URL")
    if url:
        env["QUOTE_DESK_PUBLIC_URL"] = url
    with pytest.raises(auth.StartupRefused, match=problem):
        create_app(environ=env)


@pytest.mark.parametrize("url", ["https://quotes.example.com", "http://localhost:8000", "http://127.0.0.1:8000",
                                 "http://[::1]:8000"])
def test_accepted_public_addresses(url):
    assert auth.public_url_problem(url) is None


def test_cookie_secure_off_outside_demo_mode_is_logged(tmp_path, caplog):
    with caplog.at_level(logging.WARNING, logger="quote_desk.app"):
        create_app(environ=live_env(tmp_path, QUOTE_DESK_COOKIE_SECURE="0")).state.engine.dispose()
    assert "QUOTE_DESK_COOKIE_SECURE=0" in caplog.text


# --- request body limit ---------------------------------------------------------------------------------

def test_chunked_and_announced_bodies_over_the_limit_are_refused(tmp_path, seeded_db, monkeypatch):
    monkeypatch.setattr(main, "MAX_INTAKE_BYTES", 2000)
    client = demo_client(tmp_path, seeded_db)
    login(client)
    token = csrf(client)

    def chunks():
        for _ in range(10):
            yield b"x" * 1000

    for path in ("/api/requests", "/api/requests/E0001/actions"):
        r = client.post(path, content=chunks(), headers={"X-CSRF-Token": token, "Content-Type": "application/json"})
        assert r.status_code == 413, path
        r = client.post(path, content=b"x" * 3000, headers={"X-CSRF-Token": token, "Content-Type": "application/json"})
        assert r.status_code == 413, path
    form = {"Content-Type": "application/x-www-form-urlencoded"}
    assert client.post("/login", content=chunks(), headers=form).status_code == 413  # public routes too
    assert client.post("/api/requests/E0001/actions", json={"action": "nothing"},
                       headers={"X-CSRF-Token": token}).status_code != 413


# --- headers, CSP nonce, health check --------------------------------------------------------------------

def _nonce(resp) -> str:
    csp = resp.headers["content-security-policy"]
    script_src = re.search(r"script-src ([^;]*)", csp).group(1)
    assert "'unsafe-inline'" not in script_src
    return re.search(r"'nonce-([^']+)'", script_src).group(1)


def test_every_inline_script_carries_the_response_nonce(tmp_path, seeded_db):
    client = demo_client(tmp_path, seeded_db)
    login(client)
    seen = set()
    for path in ("/", "/admin/branding", "/admin/rate-sheets", "/login"):
        resp = client.get(path)
        nonce = _nonce(resp)
        seen.add(nonce)
        for tag in re.findall(r"<script\b[^>]*>", resp.text):
            assert 'type="application/json"' in tag or f'nonce="{nonce}"' in tag, (path, tag)
    assert len(seen) == 4  # a new nonce for every response
    assert "strict-transport-security" not in client.get("/login").headers  # demo mode: no HSTS


def test_hsts_when_the_cookie_is_https_only(tmp_path):
    client = TestClient(create_app(environ=live_env(tmp_path)), base_url="https://testserver")
    assert client.get("/login").headers["strict-transport-security"].startswith("max-age=")


def test_offline_page_has_no_nonce_and_no_inline_handlers():
    html = render.render_html({"meta": {"brand": {}}, "records": []})
    assert "nonce=" not in html
    assert not re.search(r"<[a-z][^>]*\son[a-z]+=", html, re.I)  # no onclick=... attributes (CSP would block them)


def test_health_check_says_only_ok(tmp_path, seeded_db):
    client = demo_client(tmp_path, seeded_db)
    assert client.get("/healthz").json() == {"status": "ok"}


def test_status_reports_failed_inbound_jobs(tmp_path, seeded_db):
    client = demo_client(tmp_path, seeded_db)
    login(client)
    assert client.get("/api/status").json()["failed_inbound_jobs"] == 0


# --- desk page ---------------------------------------------------------------------------------------------

DESK = (config.APP_DIR / "templates" / "desk.html").read_text(encoding="utf-8")


def test_placeholders_are_filled_with_a_function_not_a_replacement_string():
    # String.replace("{x}", text) expands "$&", "$'" in text: the preview would differ from the email sent
    assert not re.search(r"""\.replace\(\s*["']\{\w+\}["']""", DESK)
    assert "const fill = " in DESK and "fill(T.hi, {name: r.email.from_name || \"\"})" in DESK


def test_ids_on_the_accuracy_page_are_escaped():
    assert "${d.email_id}" not in DESK and "${esc(d.email_id)}" in DESK


def test_clickable_rows_work_from_the_keyboard():
    assert 'tr data-id="${esc(id)}" tabindex="0" role="link"' in DESK
    assert 'tr class="f" data-field="${esc(n)}" tabindex="0" role="button"' in DESK
    assert DESK.count("rowKeys(tr,") == 2


def test_highlighted_text_meets_wcag_aa_contrast_in_both_themes():
    kit = brand.get()
    css = render.brand_css(kit)
    assert "--mark-active-ink:" in css and "var(--mark-active-ink" in DESK
    for theme in ("light", "dark"):
        palette = kit["colors"][theme]
        for name in ("mark", "mark-active"):
            ink = render.readable_ink(palette[name], palette.get("ink"))
            assert render.contrast(ink, palette[name]) >= 4.5, (theme, name)
    assert render.readable_ink("#a86b00", "#e5e9ef") == "#000000"  # the default dark kit's mark-active
    assert render.readable_ink("not a colour") is None
