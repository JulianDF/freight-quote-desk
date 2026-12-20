"""Build the standalone Quote Desk page: out/quote-desk.html, with all data embedded.

It is built from hand-written fixtures (tests/fixtures/extractions.json), or from a recorded extraction run. The page needs no server, login or API key, and this module never reads the key.
The same template is served by the server application (quote_desk.app), with data from the database;
there `meta.server` is set and the page persists decisions through the API instead of localStorage.
"""
from __future__ import annotations

import argparse
import base64
import contextvars
import html as html_lib
import json
import re
from datetime import datetime
from pathlib import Path

from quote_desk import brand
from quote_desk import citations
from quote_desk import config
from quote_desk import rules
from quote_desk.parse import attachment_path, parse_attachment, render_page_png
from quote_desk.schema import FIELDS, Extraction

TEMPLATE = config.APP_DIR / "templates" / "desk.html"
FIXTURES = config.REPO_DIR / "tests" / "fixtures" / "extractions.json"
PAGE_IMAGE_WIDTH = 820

BUCKET_LABELS = {
    rules.READY: "Ready to approve", rules.MISSING: "Missing information", rules.SENIOR: "Senior review",
    rules.UNREADABLE: "Unreadable", rules.NOT_REQUEST: "Not a request",
}


def load_emails() -> dict[str, dict]:
    with config.EMAILS_FILE.open(encoding="utf-8") as f:
        return {e["email_id"]: e for e in map(json.loads, f)}


def _attachment_view(ref: str) -> tuple[object, dict]:
    path = attachment_path(ref)
    att = parse_attachment(path)
    view = att.to_dict()
    for page in view["pages"]:
        png = render_page_png(path, page["number"], PAGE_IMAGE_WIDTH)
        page["image"] = "data:image/png;base64," + base64.b64encode(png).decode("ascii")
    return att, view


def build_record(ex_raw: dict, email: dict, as_of: datetime, link: dict | None = None,
                 ai: dict | None = None) -> dict:
    ex = Extraction.model_validate(ex_raw).model_dump()
    parsed = [_attachment_view(a) for a in email["attachments"]]
    atts = [p[0] for p in parsed]
    checks = citations.check(ex, email, atts)  # re-checked here, never trusted from the run file
    assessment = rules.assess(ex, checks, email, atts, link)
    received = datetime.fromisoformat(email["received_at"])
    return {
        "email": email,
        "attachments": [p[1] for p in parsed],
        "extraction": ex,
        "checks": checks,
        "assessment": assessment.to_dict(),
        "waiting_hours": round((as_of - received).total_seconds() / 3600, 1),
        "ai": ai,
        "followups": [],
    }


def _ai_summary(result: dict) -> dict:
    return {"final_model": result["final_model"], "escalated": result["escalated"],
            "attempts": [{"model": a["model"], "ok": a["ok"], "error": a.get("error"),
                          "unconfirmed": a.get("unconfirmed", []), "cost_usd": a.get("cost_usd"),
                          "tokens": a.get("usage")} for a in result["attempts"]]}


def build_data(extractions: list[dict], mode: str, note: str, ai: dict[str, dict] | None = None) -> dict:
    emails = load_emails()
    as_of = max(datetime.fromisoformat(e["received_at"]) for e in emails.values())
    links = rules.link_emails(emails, {x["email_id"]: x for x in extractions})
    records = [build_record(x, emails[x["email_id"]], as_of, links.get(x["email_id"]),
                            (ai or {}).get(x["email_id"])) for x in extractions]
    by_id = {r["email"]["email_id"]: r for r in records}
    for child, link in sorted(links.items()):
        if link["parent"] in by_id:
            by_id[link["parent"]]["followups"].append(
                {"email_id": child, "type": link["type"], "received_at": emails[child]["received_at"]})
    return {
        "meta": {
            "mode": mode,
            "note": note,
            "generated_at": datetime.now().isoformat(timespec="seconds"),
            "as_of": as_of.isoformat(sep=" ", timespec="minutes"),
            "fields": FIELDS,
            "buckets": BUCKET_LABELS,
            "target_margin": {k: str(v) for k, v in config.TARGET_MARGIN.items()},
            "margin_floor": {k: str(v) for k, v in config.MARGIN_FLOOR.items()},
            "senior_above_eur": str(config.SENIOR_REVIEW_ABOVE_EUR),
            "round_to_eur": str(config.ROUND_TO_EUR),
            "brand": brand_meta(),
            "review_idle_seconds": config.REVIEW_IDLE_SECONDS,
        },
        "records": records,
        "metrics": None,  # build_from_run adds the accuracy aggregates when a metrics file exists
    }


def brand_meta() -> dict:
    kit = brand.get()
    return {"company_name": kit["company_name"], "signoff": kit["signoff"]}


# The Content-Security-Policy nonce of the response being built (set per request by the server, see
# quote_desk/app/main.py). Every <script> element written in a template gets it, so the server's policy
# can allow exactly those scripts instead of 'unsafe-inline'. None (the offline build): no attribute.
CSP_NONCE: contextvars.ContextVar[str | None] = contextvars.ContextVar("quote_desk_csp_nonce", default=None)
# data blocks (type="application/json") are never executed and keep their exact opening tag
_SCRIPT_TAG = re.compile(r'<script(?=[\s>])(?![^>]*type="application/json")', re.I)


def with_script_nonce(template: str, nonce: str | None = None) -> str:
    """Add nonce="..." to every <script> element of a template (before its tokens are filled in, so a
    value can never receive the nonce). Without a nonce (argument or CSP_NONCE) the template is unchanged."""
    nonce = nonce if nonce is not None else CSP_NONCE.get()
    if not nonce:
        return template
    return _SCRIPT_TAG.sub(f'<script nonce="{html_lib.escape(nonce)}"', template)


_SCRIPT_ESCAPES = {"<": "\\u003c", ">": "\\u003e", "&": "\\u0026", "\u2028": "\\u2028", "\u2029": "\\u2029"}
_SCRIPT_UNSAFE = re.compile("[<>&\u2028\u2029]")
_TOKEN = re.compile(r"__[A-Z][A-Z0-9_]*__")


def script_json(value) -> str:
    """JSON that is safe inside an HTML <script> element, whatever the strings contain: <, > and & are
    written as JSON unicode escapes (so no "</script", "<!--" or "<script" can appear) and so are the
    line separators U+2028 and U+2029. The result is still valid JSON and parses to the same value."""
    text = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    return _SCRIPT_UNSAFE.sub(lambda m: _SCRIPT_ESCAPES[m.group(0)], text)


def substitute(template: str, values: dict[str, str]) -> str:
    """Replace every __TOKEN__ in one pass, so a value that contains a token name is never replaced
    again. Tokens without a value are left as they are."""
    return _TOKEN.sub(lambda m: values.get(m.group(0), m.group(0)), template)


def brand_css(kit: dict) -> str:
    """The kit's CSS, safe inside <style>: a "<" (which could close the element) is written as a CSS escape."""
    return (brand.css_variables(kit) + "\n" + readable_ink_css(kit) + "\n" + brand.LOGO_CSS).replace("<", "\\3c ")


def _luminance(colour: str) -> float | None:
    """WCAG relative luminance of a #rgb or #rrggbb colour, None for anything else."""
    c = (colour or "").strip().lstrip("#")
    if not re.fullmatch(r"[0-9a-fA-F]{3}|[0-9a-fA-F]{6}", c):
        return None
    if len(c) == 3:
        c = "".join(ch * 2 for ch in c)
    channels = (int(c[i:i + 2], 16) / 255 for i in (0, 2, 4))
    lin = [v / 12.92 if v <= 0.03928 else ((v + 0.055) / 1.055) ** 2.4 for v in channels]
    return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2]


def contrast(a: str, b: str) -> float | None:
    la, lb = _luminance(a), _luminance(b)
    if la is None or lb is None:
        return None
    hi, lo = max(la, lb), min(la, lb)
    return (hi + 0.05) / (lo + 0.05)


def readable_ink(background: str, preferred: str | None = None) -> str | None:
    """A text colour for `background` with a contrast ratio of at least 4.5:1: the palette's own ink when
    it reaches that, otherwise black or white, whichever contrasts more. None if the colour is not hex."""
    if preferred and (contrast(preferred, background) or 0) >= 4.5:
        return preferred
    black, white = contrast("#000000", background), contrast("#ffffff", background)
    if black is None:
        return None
    return "#000000" if black >= white else "#ffffff"


def readable_ink_css(kit: dict) -> str:
    """--mark-ink and --mark-active-ink for each palette of the kit: the text colour on the highlight
    colours, chosen from the kit's colours so highlighted text stays readable (WCAG AA) whatever the kit."""
    colors = kit.get("colors") or {}

    def block(palette: dict) -> str:
        out = []
        for name in ("mark", "mark-active"):
            ink = readable_ink(palette.get(name, ""), palette.get("ink"))
            if ink:
                out.append(f"--{name}-ink: {ink};")
        return " ".join(out)

    light, dark = block(colors.get("light") or {}), block(colors.get("dark") or {})
    return (f":root {{ {light} }}\n"
            f"@media (prefers-color-scheme: dark) {{ :root:not([data-theme=\"light\"]) {{ {dark} }} }}\n"
            f":root[data-theme=\"dark\"] {{ {dark} }}")


def _brand_tokens(kit: dict, logo_url: str | None) -> dict[str, str]:
    esc = html_lib.escape
    return {"__BRAND_CSS__": brand_css(kit), "__BRAND_LOGO__": brand.logo_html(logo_url, kit),
            "__BRAND_TITLE__": esc(f"{kit['short_name']} {kit['product_name']}"),
            "__BRAND_COMPANY__": esc(kit["company_name"]), "__BRAND_PRODUCT__": esc(kit["product_name"])}


def render_html(data: dict, logo_url: str | None = None) -> str:
    """The desk page with the brand kit applied and `data` embedded. Used by the offline build (render)
    and by the server (quote_desk.app), which adds meta.server to switch the page to the server's API
    and passes `logo_url`, the route that serves the kit's logos (none on the offline page)."""
    kit = brand.get()
    tokens = _brand_tokens(kit, logo_url)
    tokens["__BRAND_ABOUT_NOTE__"] = html_lib.escape(kit["about_note"])
    tokens["__DESK_DATA__"] = script_json(data)
    return substitute(with_script_nonce(TEMPLATE.read_text(encoding="utf-8")), tokens)


DEMO_BANNER = ('<div class="demo-banner" role="status" style="background:var(--warn-bg);color:var(--warn-ink);'
               'padding:6px 20px;font-size:13px"><b>Demo mode.</b> All data is synthetic; outgoing email and the '
               'transport management system are simulated.</div>')


def brand_page(template: str, replacements: dict[str, str] | None = None, logo_url: str | None = None,
               demo: bool = False) -> str:
    """Apply the brand kit tokens (and extra, already escaped, tokens) to a small page template.
    `demo` shows the demo-mode banner (token __DEMO_BANNER__). The template's <script> elements get the
    response's CSP nonce (CSP_NONCE); __CSP_NONCE__ is also available as a token."""
    kit = brand.get()
    return substitute(with_script_nonce(template), {
        "__CSP_NONCE__": html_lib.escape(CSP_NONCE.get() or ""), **_brand_tokens(kit, logo_url),
        "__DEMO_BANNER__": DEMO_BANNER if demo else "", **(replacements or {})})


def render(data: dict, out: Path) -> Path:
    html = render_html(data)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(html, encoding="utf-8")
    return out


def latest_run() -> Path | None:
    runs = sorted(p for p in config.RUNS_DIR.glob("*_all-*.json") if not p.name.endswith(".metrics.json"))
    return runs[-1] if runs else None


def build_from_run(run_file: Path) -> dict:
    run = json.loads(Path(run_file).read_text(encoding="utf-8"))
    extractions = [r["extraction"] for r in run["results"]]
    ai = {r["email_id"]: _ai_summary(r) for r in run["results"]}
    models = sorted({r["final_model"] for r in run["results"] if r["final_model"]})
    note = (f"AI extraction by {', '.join(models)} (prompt {run['prompt_version']}, reasoning "
            f"{run['reasoning_effort']}), run {run['started_at']}; results computed at build time. "
            "Prices come from fixed rules, never from the model.")
    data = build_data(extractions, "ai", note, ai)
    data["meta"]["run"] = Path(run_file).name
    scored = Path(run_file).with_suffix(".metrics.json")  # aggregates written by evaluate.py, no labels
    if scored.exists():
        data["metrics"] = json.loads(scored.read_text(encoding="utf-8"))
    return data


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--run", type=Path, help="extraction run to build from (default: the latest *_all-* run)")
    ap.add_argument("--fixtures", action="store_true", help="build from the hand-written fixtures instead")
    ap.add_argument("--out", type=Path, default=config.OUT_DIR / "quote-desk.html")
    args = ap.parse_args()
    run_file = args.run or latest_run()
    if args.fixtures or run_file is None:
        fixture = json.loads(FIXTURES.read_text(encoding="utf-8"))
        data = build_data(fixture["extractions"], "fixtures", fixture["_note"])
    else:
        data = build_from_run(run_file)
    path = render(data, args.out)
    counts = {}
    for r in data["records"]:
        counts[r["assessment"]["bucket"]] = counts.get(r["assessment"]["bucket"], 0) + 1
    print(f"{path} ({path.stat().st_size / 1024:.0f} KB): {counts}")


if __name__ == "__main__":
    main()
