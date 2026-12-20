"""The desk page (templates/desk.html) against the server: the quote email preview is the email the server
sends, the list payload is slim, and the page's script follows the CSP and escaping rules.

The preview test runs the page's own functions in Node when it is installed (skipped otherwise); the
string comparison runs everywhere."""
from __future__ import annotations

import base64
import copy
import io
import json
import re
import shutil
import subprocess

import openpyxl
import pytest

from quote_desk import config
from quote_desk.app import quote_email

from tests.test_app_support import csrf, demo_client, login, restore_data_dir, seeded_db  # noqa: F401  (fixtures)

DESK = (config.APP_DIR / "templates" / "desk.html").read_text(encoding="utf-8")
SCRIPT = DESK[DESK.index('<script>\n"use strict";'):DESK.rindex("</script>")].removeprefix("<script>")


def js_quote_text() -> dict[str, dict[str, str]]:
    """QUOTE_TEXT as written in the page's script: {lang: {key: string}} (string literals only)."""
    block = SCRIPT[SCRIPT.index("const QUOTE_TEXT = {"):]
    block = block[:block.index("\n};\n")]
    out = {}
    for lang, body in re.findall(r"\n  (\w\w): \{(.*?)\}(?=,\n  \w\w: \{|,?$)", block + "\n", re.S):
        out[lang] = {k: json.loads(f'"{v}"') for k, v in re.findall(r'(\w+): "((?:[^"\\]|\\.)*)"', body)}
    return out


def test_preview_wording_is_the_wording_of_the_email_sent():
    js = js_quote_text()
    assert set(js) == set(quote_email.QUOTE_TEXT) == {"en", "de", "it"}
    for lang, strings in js.items():
        py = quote_email.QUOTE_TEXT[lang]
        assert {"subj", "hi", "intro", "valid", "link", "bye", "svc", "rt", "date", "cargo", "incl", "excl",
                "excl_text"} <= set(strings), lang
        for key, value in strings.items():
            assert value == py[key], (lang, key)
    assert "all-in" not in DESK.lower() and "Gesamtpreis" not in DESK and "complessivo" not in DESK


# --- the page's own preview functions, run in Node, against quote_email.build_quote_email ----------------

def _js_functions(names: set[str]) -> str:
    """The top-level declarations of the page's script with these names (each starts at column 0)."""
    chunks, cur = [], []
    for line in SCRIPT.splitlines():
        if line and not line[0].isspace() and line[0] not in "})]":
            if cur:
                chunks.append(cur)
            cur = [line]
        elif cur:
            cur.append(line)
    chunks.append(cur)
    picked = []
    for chunk in chunks:
        m = re.match(r"(?:async\s+)?(?:function\s+(\w+)|const\s+(\w+)\s*=)", chunk[0])
        if m and (m.group(1) or m.group(2)) in names:
            picked.append("\n".join(chunk))
    return "\n".join(picked)


PREVIEW = {"fill", "MONTHS", "fmtDate", "eur0", "serviceLabel", "svcOf", "usable", "customerRoute", "quoteFacts",
           "signoffFor", "quoteEmail", "QUOTE_TEXT"}


def _node_preview(meta: dict, cases: list[dict]) -> list[dict]:
    code = (f"const META = {json.dumps(meta)};\n" + _js_functions(PREVIEW) + "\n"
            "const cases = JSON.parse(require('fs').readFileSync(0, 'utf8'));\n"
            "console.log(JSON.stringify(cases.map(c => { const T = QUOTE_TEXT[c.r.extraction.language] || QUOTE_TEXT.en;"
            " const m = quoteEmail(c.r, T, c.price, c.url); return {subject: m.subject, body: m.lines.join('\\n')}; })));")
    out = subprocess.run(["node", "-e", code], input=json.dumps(cases), capture_output=True, text=True, timeout=60,
                         check=True)
    return json.loads(out.stdout)


@pytest.mark.skipif(shutil.which("node") is None, reason="Node is not installed")
def test_preview_is_the_email_the_server_sends(tmp_path, seeded_db):
    client = demo_client(tmp_path, seeded_db)
    login(client)
    data = client.get("/api/desk").json()
    meta = {"brand": data["meta"]["brand"], "round_to_eur": data["meta"]["round_to_eur"]}
    picked: dict[str, dict] = {}
    for r in data["records"]:
        draft = r["assessment"]["draft"]
        lang = r["extraction"]["language"]
        if draft and draft["status"] == "priced" and lang not in picked:
            picked[lang] = r
        if r["assessment"]["draft"] and draft["status"] == "priced" and draft.get("fx") and "sea" not in picked:
            picked["sea"] = r
    assert {"en", "de", "it", "sea"} <= set(picked)
    # one with every cargo value unconfirmed: neither the email nor the preview may show them
    hidden = copy.deepcopy(picked["en"])
    for name in ("pieces", "gross_weight_kg", "commodity", "origin_city", "pickup_date"):
        hidden["checks"][name] = {**(hidden["checks"].get(name) or {}), "status": "unconfirmed"}
    cases = [{"r": r, "price": r["assessment"]["draft"]["price_eur"], "url": "https://desk.test/accept/TOKEN"}
             for r in [*picked.values(), hidden]]
    got = _node_preview(meta, cases)
    for case, js in zip(cases, got):
        py = quote_email.build_quote_email(case["r"], case["price"], case["url"])
        assert js == {"subject": py["subject"], "body": py["body"]}, case["r"]["email"]["email_id"]
    assert "? →" in got[-1]["subject"] and "pcs" not in got[-1]["body"]


# --- the list payload is slim; the request view's record is full ------------------------------------------

def test_list_payload_is_slim_and_the_request_route_has_the_attachments(tmp_path, seeded_db):
    client = demo_client(tmp_path, seeded_db)
    login(client)
    data = client.get("/api/desk").json()
    records = data["records"]
    assert records and all(r["slim"] is True for r in records)
    for r in records:
        assert set(r["recipient"]) == {"to", "valid", "problem"}
        for a in r["attachments"]:
            assert "sheets" not in a and "text" not in a
            assert {"name", "kind", "status"} <= set(a)
            assert all("text" not in p and p["image"].startswith("/api/requests/") for p in a["pages"])
    with_xlsx = next(r for r in records if any(a["kind"] == "xlsx" for a in r["attachments"]))
    full = client.get(f"/api/requests/{with_xlsx['email']['email_id']}").json()
    assert full["slim"] is False and any(a.get("sheets") for a in full["attachments"])
    assert all("text" in a for a in full["attachments"]) and "decisions" in full
    # what the list keeps is what the queue and the quote preview need
    for key in ("email", "extraction", "checks", "assessment", "quote", "outbound", "tms", "pipeline", "followups"):
        assert key in with_xlsx

    # a large packing list does not grow the list payload: its cells are only in the request's own record
    before = len(json.dumps(data, ensure_ascii=False))
    wb = openpyxl.Workbook()
    for row in range(1, 1501):
        wb.active.append([f"Carton {row}", 120, 80, 95, f"{row * 3.5} kg", "spare parts for presses"])
    buf = io.BytesIO()
    wb.save(buf)
    att = {"filename": "packing.xlsx", "content_base64": base64.b64encode(buf.getvalue()).decode()}
    body = {"from_name": "Test Buyer", "from_email": "buyer@example.com", "subject": "Quote request",
            "body": "Please quote, packing list attached.", "received_at": "2026-09-07T07:42:00", "attachments": [att]}
    made = client.post("/api/requests", json=body, headers={"X-CSRF-Token": csrf(client)})
    assert made.status_code == 201, made.text
    rid = made.json()["id"]
    after = len(json.dumps(client.get("/api/desk").json(), ensure_ascii=False))
    record = len(json.dumps(client.get(f"/api/requests/{rid}").json(), ensure_ascii=False))
    assert record > 100_000 and after - before < 20_000, (record, after - before)


def test_offline_page_keeps_full_records():
    from quote_desk import render
    assert "slim" not in render.build_record.__code__.co_names  # render embeds what build_record returns
    assert "if (SERVER && r.slim)" in DESK  # only the server page fetches the full record


# --- the page's script: CSP, escaping, and the server's rules mirrored --------------------------------------

def test_no_inline_event_handlers_or_javascript_urls():
    assert not re.search(r"<[a-z][^>]*\son[a-z]+\s*=", DESK, re.I)
    assert "javascript:" not in DESK.lower()
    assert "alert(" not in SCRIPT  # refusals are shown as notices on the page


def test_status_ignores_entries_before_the_last_reopen_as_the_server_does():
    assert 'function currentLog(id) { return sinceLast(decisionsFor(id), "reopened"); }' in DESK
    status_js = SCRIPT[SCRIPT.index("function statusOf(id)"):SCRIPT.index("function waitingNow")]
    assert "currentLog(id)" in status_js and "decisionsFor(id)" not in status_js
    assert 'saveDecision(id, {action: "reopened"})' in DESK


def test_accept_link_is_only_shown_when_the_server_returned_it():
    assert "r.quote && r.quote.accept_url ?" in DESK
    assert "will not be shown again" in DESK
    assert 'href="${esc(r.quote.accept_url)}"' in DESK and 'href="${esc(url)}"' in DESK


def test_send_forms_post_the_typed_recipient_and_senior_note():
    assert DESK.count("to: typedTo(id)") == 2  # quote and clarification
    assert '<label class="tofield" for="toAddr">To <input type="email" id="toAddr"' in DESK
    assert 'note: needsNote ? note : undefined' in DESK and 'id="seniorNote" required' in DESK


def test_every_pricing_flag_code_has_a_label():
    source = (config.APP_DIR / "pricing.py").read_text(encoding="utf-8")
    codes = set(re.findall(r'(?:Refusal\(\s*"\w+",\s*|_flag\(|flag\(|Flag\()"([A-Z][A-Z_]+)"', source))
    assert {"BAD_RATE", "AMBIGUOUS_RATE", "INCOTERM", "OVERWEIGHT", "NON_STACKABLE"} <= codes
    labels = SCRIPT[SCRIPT.index("const FLAG_LABEL = {"):SCRIPT.index("};", SCRIPT.index("const FLAG_LABEL = {"))]
    for code in codes:
        assert f"{code}:" in labels, code
