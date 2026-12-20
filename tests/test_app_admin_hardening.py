"""Admin routes: strict brand form, partial updates, placeholders, import busy, unmapped columns reported."""
from __future__ import annotations

import fcntl
import re

from quote_desk import brand
from quote_desk import rate_sheet_import as rsi
from tests.test_app_admin import FIELDS, live_client, save, upload, workbook_with_lane  # noqa: F401
from tests.test_app_support import csrf, restore_data_dir  # noqa: F401
from tests.test_brand_upload import png
from tests.test_rate_sheet_import import neutral_workbook, to_bytes


def post_form(client, token, data=None, files=None):
    return client.post("/api/brand", data=data, files=files, headers={"X-CSRF-Token": token})


def test_missing_or_ill_typed_fields_part_is_a_400_and_changes_nothing(tmp_path):
    client = live_client(tmp_path)
    token = csrf(client)
    assert save(client, token).status_code == 200
    before = (brand.get()["company_name"], brand.get()["signoff"], brand.get()["colors"])
    cases = [
        post_form(client, token, data={}, files={"logo_light": ("a.png", png(), "image/png")}),   # no fields at all
        post_form(client, token, files={"fields": ("f.json", b"{}", "application/json")}),         # a file, not text
        post_form(client, token, data={"fields": "[1, 2]"}),                                       # not an object
        post_form(client, token, data={"fields": "not json"}),
        post_form(client, token, data={"fields": ""}),
        post_form(client, token, data={"fields": "null"}),
    ]
    for r in cases:
        assert r.status_code == 400 and r.json()["code"] == "invalid_fields", r.text
    r = post_form(client, token, data={"fields": "{}", "logo_light": "oops"})                     # a logo sent as text
    assert r.status_code == 400 and r.json()["code"] == "invalid_logo"
    assert before[0] == "Example Logistics"
    assert brand.get()["company_name"] == "Example Logistics" and brand.get()["colors"] == before[2]


def test_a_partial_update_keeps_the_current_kit(tmp_path):
    client = live_client(tmp_path)
    token = csrf(client)
    assert save(client, token).status_code == 200
    r = save(client, token, fields={"product_name": "Quotes Plus"})
    assert r.status_code == 200
    kit = brand.get()
    assert kit["company_name"] == "Example Logistics" and kit["product_name"] == "Quotes Plus"
    assert kit["about_note"] == "Our own desk." and kit["signoff"]["en"] == "Example Logistics · Sales"
    assert kit["colors"]["light"]["accent"] == "#123456"
    assert save(client, token, fields={}).status_code == 200      # an empty object changes nothing
    assert brand.get()["company_name"] == "Example Logistics"


def test_placeholder_in_a_brand_name_is_a_400(tmp_path):
    client = live_client(tmp_path)
    token = csrf(client)
    r = save(client, token, fields={**FIELDS, "company_name": "Acme __BUSINESS__"})
    assert r.status_code == 400 and r.json()["code"] == "placeholder_not_allowed"


def test_brand_save_while_locked_is_a_409_not_a_500(tmp_path, monkeypatch):
    from quote_desk import brand_upload
    client = live_client(tmp_path)
    token = csrf(client)
    monkeypatch.setattr(brand_upload, "LOCK_WAIT_SECONDS", 0.2)
    with open(tmp_path / "data" / ".brand.lock", "a+") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        r = save(client, token)
        assert r.status_code == 409 and r.json()["code"] == "save_busy"
        assert client.post("/api/brand/reset", headers={"X-CSRF-Token": token}).status_code == 409


def test_rate_sheet_import_while_another_runs_is_a_409(tmp_path, monkeypatch):
    client = live_client(tmp_path)
    token = csrf(client)
    sheets = tmp_path / "data" / "rate_sheets"
    monkeypatch.setattr(rsi, "LOCK_WAIT_SECONDS", 0.2)
    with open(sheets / rsi.LOCK_NAME, "a+") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        r = upload(client, "/api/rate-sheets/import", to_bytes(workbook_with_lane()), token)
    assert r.status_code == 409 and r.json()["busy"] is True
    assert upload(client, "/api/rate-sheets/import", to_bytes(workbook_with_lane()), token).status_code == 200


def test_check_report_lists_ignored_columns_and_zero_rates(tmp_path):
    client = live_client(tmp_path)
    token = csrf(client)
    wb = neutral_workbook()
    wb["FTL"]["L1"] = "Tarif in PLN"
    r = upload(client, "/api/rate-sheets/check", to_bytes(wb), token).json()["report"]
    ftl = [s for s in r["sheets"] if s["name"] == "FTL"][0]
    assert ftl["unmapped"] == ["Tarif in PLN"]
    assert any("Tarif in PLN" in w["message"] for w in r["warnings"])
    zero = neutral_workbook(ftl=[["L1", "Northtown", "DE", "Eastvale", "DE", "C", 100, 0, 1,
                                  rsi.date(2026, 9, 1), rsi.date(2026, 9, 30)]])
    r = upload(client, "/api/rate-sheets/check", to_bytes(zero), token).json()["report"]
    assert r["ok"] is False and any("0 is not a valid value" in e["message"] for e in r["errors"])


def test_admin_templates_have_no_inline_handlers_and_the_file_input_has_a_label(tmp_path):
    from quote_desk.app.admin import TEMPLATES
    for name in ("admin_branding.html", "admin_rate_sheets.html"):
        text = (TEMPLATES / name).read_text(encoding="utf-8")
        assert not re.search(r"\son[a-z]+\s*=\s*[\"']", text), name       # onclick="..." and friends
        assert not re.search(r"\.on(click|change|submit|input)\s*=", text), name
    sheets = (TEMPLATES / "admin_rate_sheets.html").read_text(encoding="utf-8")
    assert 'for="workbook"' in sheets and 'id="workbook"' in sheets
    client = live_client(tmp_path)
    page = client.get("/admin/rate-sheets").text
    assert "__CSRF_JSON__" not in page and "__BRAND_" not in page
