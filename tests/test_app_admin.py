"""Admin screens through the endpoints: Branding (fields, logos, reset, logo route) and Rate sheets
(check, import, prices of new requests, citations). Offline: SQLite, fake provider, workbooks built here."""
from __future__ import annotations

import json
from datetime import date

from fastapi.testclient import TestClient

from quote_desk import brand, config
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
    payload_of,
    restore_data_dir,  # noqa: F401
    seeded_db,
)
from tests.test_brand_upload import png
from tests.test_rate_sheet_import import neutral_workbook, to_bytes

FAKE = config.LLMSettings("fake", "fake-model", None, None)
HOSTILE_SVG = (b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 10 10" onload="alert(1)">'
               b'<script>alert(document.cookie)</script><foreignObject><p>x</p></foreignObject>'
               b'<a href="javascript:alert(1)"><rect width="10" height="10" fill="#123456"/></a>'
               b'<rect width="5" height="5" fill="#abcdef" onclick="alert(2)"/></svg>')
FIELDS = {"company_name": "Example Logistics", "short_name": "Example", "product_name": "Quote Desk",
          "business_description": "a road and sea forwarder", "about_note": "Our own desk.",
          "signoff": {"en": "Example Logistics · Sales"}, "colors": {"light": {"accent": "#123456"}}}


def live_client(tmp_path, answers=0):
    fake = FakeProvider(script={"fake-model": [EXTRACTION] * answers})
    app = create_app(environ=live_env(tmp_path), provider=fake, llm_settings=FAKE)
    client = TestClient(app, base_url="https://testserver")
    login(client, "admin", LIVE_PASSWORD)
    return client


def save(client, token, fields=FIELDS, **files):
    data = {"fields": json.dumps(fields)}
    upload = {}
    for slot, content in files.items():
        if slot.startswith("remove_"):
            data[slot] = "1"
        else:
            upload[f"logo_{slot}"] = (f"{slot}.bin", content, "application/octet-stream")
    return client.post("/api/brand", data=data, files=upload or None, headers={"X-CSRF-Token": token})


# --- branding ------------------------------------------------------------------------------------

def test_branding_needs_login_and_csrf(tmp_path, seeded_db):
    client = demo_client(tmp_path, seeded_db)
    assert client.get("/admin/branding", follow_redirects=False).headers["location"] == "/login"
    assert client.get("/api/brand").status_code == 401
    assert client.post("/api/brand", data={"fields": "{}"}).status_code == 401
    assert client.post("/api/brand/reset").status_code == 401
    assert client.get("/admin/rate-sheets", follow_redirects=False).status_code == 303
    assert client.post("/api/rate-sheets/check").status_code == 401
    login(client)
    assert client.post("/api/brand", data={"fields": "{}"}).status_code == 403  # no CSRF header
    page = client.get("/admin/branding")
    assert page.status_code == 200 and "Branding" in page.text and "__BRAND_" not in page.text
    desk = client.get("/").text
    assert 'href="/admin/branding"' in desk and 'href="/admin/rate-sheets"' in desk


def test_default_kit_shows_no_logo(tmp_path, seeded_db):
    client = demo_client(tmp_path, seeded_db)
    assert "<img" not in client.get("/login").text
    login(client)
    assert 'class="brand-logo' not in client.get("/").text
    assert client.get("/brand/logo/light").status_code == 404
    assert client.get("/api/brand").json()["logos"] == {"light": False, "dark": False}


def test_save_fields_and_logos_changes_every_page_without_a_restart(tmp_path):
    client = live_client(tmp_path)
    token = csrf(client)
    r = save(client, token, light=png(40, 20), dark=HOSTILE_SVG)
    assert r.status_code == 200, r.text
    assert r.json()["logos"] == {"light": True, "dark": True} and r.json()["saved_kit"] is True
    kit = tmp_path / "data" / "brand"  # the writable folder, never brand/default
    names = sorted(p.name for p in kit.iterdir())
    assert "brand.json" in names and len(names) == 3
    assert json.loads((config.REPO_DIR / "brand" / "default" / "brand.json").read_text())["company_name"] != "Example Logistics"
    desk = client.get("/").text
    assert "Example Logistics" in desk and "--accent: #123456;" in desk
    assert '<img class="brand-logo logo-light" src="/brand/logo/light?v=' in desk
    assert '<img class="brand-logo logo-dark" src="/brand/logo/dark?v=' in desk
    assert payload_of(desk)["meta"]["brand"]["signoff"]["en"] == "Example Logistics · Sales"
    anonymous = TestClient(client.app, base_url="https://testserver")
    login_page = anonymous.get("/login").text
    assert "Example Logistics" in login_page and 'src="/brand/logo/light' in login_page
    # the logo route: public, slot names only, stored type, nosniff, restrictive policy
    light = anonymous.get("/brand/logo/light")
    assert light.status_code == 200 and light.content == png(40, 20)
    assert light.headers["content-type"] == "image/png"
    assert light.headers["x-content-type-options"] == "nosniff"
    assert light.headers["content-security-policy"] == "default-src 'none'; style-src 'unsafe-inline'; sandbox"
    dark = anonymous.get("/brand/logo/dark")
    assert dark.headers["content-type"] == "image/svg+xml"
    for bad in (b"<script", b"onload", b"onclick", b"javascript:", b"foreignObject", b"alert"):
        assert bad not in dark.content
    assert b"#abcdef" in dark.content  # the drawing survives
    for path in ("/brand/logo/other", "/brand/logo/brand.json", "/brand/logo/..%2Fbrand.json"):
        assert anonymous.get(path).status_code == 404
    # a later save without files keeps the logos; removing one drops it
    assert save(client, token).json()["logos"] == {"light": True, "dark": True}
    assert save(client, token, remove_dark=True).json()["logos"] == {"light": True, "dark": False}
    assert anonymous.get("/brand/logo/dark").status_code == 404


def test_rejected_uploads_change_nothing(tmp_path):
    client = live_client(tmp_path)
    token = csrf(client)
    assert save(client, token, light=png()).status_code == 200
    before = brand.get()["logo"]
    too_big = png() + b"\0" * (600 * 1024)  # over the 512 KB logo limit, under the request limit
    r = save(client, token, light=too_big)
    assert r.status_code == 400 and r.json()["code"] in ("file_too_large", "invalid_image")
    huge = b"\0" * (2 * 1024 * 1024)  # over the request limit: refused before the form is parsed
    r = client.post("/api/brand", data={"fields": "{}"}, files={"logo_light": ("x.png", huge, "image/png")},
                    headers={"X-CSRF-Token": token})
    assert r.status_code == 413
    r = save(client, token, light=b"<html><script>alert(1)</script></html>")
    assert r.status_code == 400 and r.json()["code"] == "unsupported_type"
    r = save(client, token, fields={**FIELDS, "colors": {"light": {"accent": "red; background:url(x)"}}})
    assert r.status_code == 400 and r.json()["code"] == "invalid_colour"
    r = save(client, token, fields={**FIELDS, "company_name": "<b>x</b>"})
    assert r.status_code == 400
    assert brand.get()["logo"] == before


def test_reset_returns_to_the_default_kit(tmp_path):
    client = live_client(tmp_path)
    token = csrf(client)
    save(client, token, light=png())
    r = client.post("/api/brand/reset", headers={"X-CSRF-Token": token})
    assert r.status_code == 200 and r.json()["logos"] == {"light": False, "dark": False}
    default = json.loads((config.REPO_DIR / "brand" / "default" / "brand.json").read_text())
    assert brand.get()["company_name"] == default["company_name"]
    assert client.get("/brand/logo/light").status_code == 404
    assert 'class="brand-logo' not in client.get("/").text
    actions = [e["action"] for e in client.get("/api/audit").json()["entries"]]
    assert "brand_reset" in actions and "brand_saved" in actions


# --- rate sheets ----------------------------------------------------------------------------------

D1, D2 = date(2026, 9, 1), date(2026, 9, 30)


def workbook_with_lane(rate=1000):
    """The neutral workbook plus a Frankfurt to Rotterdam FTL lane (the test request's lane)."""
    return neutral_workbook(ftl=[["L9", "Frankfurt", "DE", "Rotterdam", "NL", "Carrier Nine", 450, rate, 1, D1, D2]])


def upload(client, path, content, token):
    return client.post(path, files={"workbook": ("my rates.xlsx", content, "application/octet-stream")},
                       headers={"X-CSRF-Token": token})


def snapshot(folder):
    return {p.name: p.read_bytes() for p in folder.iterdir() if p.is_file()}


def test_workbook_with_errors_is_reported_and_writes_nothing(tmp_path):
    client = live_client(tmp_path)
    token = csrf(client)
    sheets = tmp_path / "data" / "rate_sheets"
    before = snapshot(sheets)
    bad = neutral_workbook(ftl=[["L1", "Northtown", "DE", "Eastvale", "DE", "C", 100, "x", 1, D1, D2]])
    r = upload(client, "/api/rate-sheets/check", to_bytes(bad), token)
    assert r.status_code == 200
    report = r.json()["report"]
    assert report["ok"] is False and not report["written"]
    err = report["errors"][0]
    assert err["sheet"] == "FTL" and err["row"] == 2 and err["column"]
    r = upload(client, "/api/rate-sheets/import", to_bytes(bad), token)
    assert r.status_code == 422 and r.json()["report"]["written"] is False
    assert snapshot(sheets) == before and not (sheets / "superseded").exists()
    r = upload(client, "/api/rate-sheets/import", b"not a workbook", token)
    assert r.status_code == 400 and r.json()["rejected"] is True
    assert snapshot(sheets) == before


def test_clean_import_changes_the_price_of_a_new_request_and_cites_the_workbook(tmp_path):
    client = live_client(tmp_path, answers=2)
    token = csrf(client)
    first = client.post("/api/requests", json=MESSAGE, headers={"X-CSRF-Token": token}).json()
    old = client.get(f"/api/requests/{first['id']}").json()["assessment"]["draft"]
    assert old["status"] == "priced"
    check = upload(client, "/api/rate-sheets/check", to_bytes(workbook_with_lane()), token).json()
    assert check["report"]["ok"] and not check["report"]["written"]
    r = upload(client, "/api/rate-sheets/import", to_bytes(workbook_with_lane()), token)
    assert r.status_code == 200 and r.json()["report"]["written"]
    status = r.json()["status"]
    assert status["ok"] and status["files"]["ftl"] == "road_ftl_rates.csv"
    assert r.json()["last_import"]["source_workbook"] == "my rates.xlsx"
    sheets = tmp_path / "data" / "rate_sheets"
    assert not (sheets / "road_ftl_rates_2026Q3.csv").exists()  # the old file was moved aside
    assert any((sheets / "superseded").rglob("road_ftl_rates_2026Q3.csv"))
    second = client.post("/api/requests", json={**MESSAGE, "external_id": "again"},
                         headers={"X-CSRF-Token": token}).json()
    new = client.get(f"/api/requests/{second['id']}").json()["assessment"]["draft"]
    assert new["status"] == "priced" and new["cost_eur"] != old["cost_eur"]
    assert new["cost_eur"] == "1100.00"  # EUR 1,000 freight + 10% fuel, from the workbook
    freight, fuel = new["cost_lines"][:2]
    assert (freight["sheet"], freight["row"]) == ("FTL (my rates.xlsx)", 2)
    assert (fuel["sheet"], fuel["row"]) == ("Surcharges (my rates.xlsx)", 2)
    # the request priced before the import keeps the price the rep saw
    assert client.get(f"/api/requests/{first['id']}").json()["assessment"]["draft"]["cost_eur"] == old["cost_eur"]
    assert "rate_sheets_imported" in [e["action"] for e in client.get("/api/audit").json()["entries"]]


def test_rate_sheet_import_is_off_in_demo_mode_but_checking_works(tmp_path, seeded_db):
    client = demo_client(tmp_path, seeded_db)
    login(client)
    token = csrf(client)
    state = client.get("/api/rate-sheets").json()
    assert state["import_allowed"] is False and "demo mode" in state["import_refused"]
    assert state["status"]["ok"] is True
    demo_files = snapshot(config.DEMO_DIR / "rate_sheets")
    r = upload(client, "/api/rate-sheets/check", to_bytes(workbook_with_lane()), token)
    assert r.status_code == 200 and r.json()["report"]["ok"] is True
    assert upload(client, "/api/rate-sheets/import", to_bytes(workbook_with_lane()), token).status_code == 409
    assert snapshot(config.DEMO_DIR / "rate_sheets") == demo_files
    huge = b"\0" * (10 * 1024 * 1024 + 100 * 1024)
    assert upload(client, "/api/rate-sheets/check", huge, token).status_code == 413


def test_missing_rate_sheets_start_the_app_and_say_so(tmp_path):
    env = live_env(tmp_path)
    sheets = tmp_path / "data" / "rate_sheets"
    for p in sheets.glob("surcharges_and_fees*.csv"):
        p.unlink()
    client = TestClient(create_app(environ=env), base_url="https://testserver")
    login(client, "admin", LIVE_PASSWORD)
    st = client.get("/api/status").json()["rate_sheets"]
    assert st["ok"] is False and "surcharges_and_fees" in st["problems"][0]
    assert payload_of(client.get("/").text)["meta"]["server"]["rate_sheets"]["ok"] is False
