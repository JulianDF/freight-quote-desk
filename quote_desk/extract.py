"""AI extraction: one model call per email → classification + cited fields .

The model reads; it never prices. Every value must carry a verbatim quote, and the citation check
marks any value whose quote is not in the source as unconfirmed. Results are cached per email,
provider, model and prompt, so re-running the rules or re-rendering the page costs nothing.

The model provider is chosen by configuration (QUOTE_DESK_LLM_PROVIDER, see config.py and
quote_desk/providers/). `extract_request` runs one incoming request live; the batch CLI below runs
the inbox through the same function.

Routing: the configured model for every email; the fallback model for a segment listed in
config.SEGMENT_MODEL, or for one email when the first model refuses, fails the schema or returns an
unconfirmed value. No fallback configured means no escalation. The first model's result is always
kept, so it can be scored on its own.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

from dotenv import load_dotenv

from quote_desk import brand
from quote_desk import citations
from quote_desk import config
from quote_desk import providers
from quote_desk.parse import ParsedAttachment, attachment_path, parse_attachment, render_page_png
from quote_desk.providers.openai_provider import OpenAIProvider, to_openai_input
from quote_desk.schema import Extraction

PROMPT_VERSION = "v3"

INSTRUCTIONS_TEMPLATE = """\
You read inbound emails at __COMPANY__, __BUSINESS__, and extract
the shipment details into the given schema. A sales rep checks every result. You never price
anything and you never guess.

CLASSIFY the email (kind):
- quote_request: a customer asks for a price for a shipment (even if details are missing or only in
  an attachment you cannot read).
- reply: a customer answers our earlier question with missing details for an open request.
- chaser: a customer asks about the status of a request they already sent.
- duplicate: the same request sent again.
- booking: the customer books or accepts a quote we already gave (quote number, "please book").
- invoice: questions about an invoice or charges.
- carrier_offer: a haulier or carrier offers trucks, space or rates to us.
- auto_reply: out-of-office or automatic replies.
- other: newsletters and anything else that is not about a shipment.
A customer request whose content you cannot read (voice message without transcription, illegible scan,
damaged attachment) is still a quote_request, with unreadable_reason set.
For anything other than quote_request and reply, leave all shipment fields null.

LANGUAGE: en, de or it, the language the customer wrote in.

SERVICE:
- ftl: full truck, "13.6 ldm", Komplettladung, carico completo.
- groupage: road shipment of pallets or pieces that is not a full truck (Stückgut, groupage, collettame).
- fcl: sea freight in full containers (20GP, 40GP, 40HC; 20', 40' HC; "a container", "1 x container").
- lcl: sea freight less than a container (LCL, Sammelcontainer, consolidated).
- null if the email does not name it (the rules then decide from the cargo; do not decide yourself).

FIELDS. Each field is {value, source, quote}:
- value: the normalised value. null when the email and attachments do not state it. Do not infer,
  estimate or fill from typical values. Vague places such as "our warehouse", "address as usual", "a
  customer in southern Germany", "unserem Lieferanten in Norditalien" are NOT a location: use null.
- source: "body" for the email subject or body; for an attachment, its file name, optionally followed
  by "!<cell>" for Excel (e.g. "packing_list.xlsx!H12") or " p.<n>" for a PDF page.
- quote: text copied character for character from that source, just long enough to show the value
  (e.g. "Gross weight: 251 kg", or for Excel the cell as shown, e.g. "H12=2112"). Several separate
  snippets may be joined with " … ". Never translate, reformat or correct the quote.
Normalising values:
- origin_city / destination_city: the town name in English spelling where one exists (München →
  Munich, Milano → Milan, Genova → Genoa, Köln → Cologne, Wien → Vienna). For sea shipments put the
  place of pick-up in origin_city only if it is a town; put the port in port_of_loading.
- origin_country / destination_country: ISO 3166 alpha-2 (DE, IT, NL, CN) only when the email states
  the country or the country code.
- pickup_date: pick-up date for road, cargo-ready date for sea, as YYYY-MM-DD. A date without a year
  takes the year of the received date.
- gross_weight_kg: in kg. Convert tonnes (8.6 t → 8600). German and Italian use "." for thousands and
  "," for decimals: "20.138 kg" = 20138, "8,0 t" = 8000. Use the total gross weight; from a packing
  list take the total row if there is one.
- volume_cbm and loading_metres: only if stated; do not calculate them.
- dimensions: every packing-list or dimension line as {count, length_cm, width_cm, height_cm}, in cm
  (1.2 m → 120).
- pieces: the number of pallets, packages or cartons.
- containers: type 20GP, 40GP or 40HC (40' HC → 40HC, 20' → 20GP, 40' → 40GP) and count.
- incoterm: the three-letter code only (EXW, FCA, FOB, CFR, CIF, DAP, DDP...), without the named place
  ("FOB Ningbo" → FOB). Only if stated.
- port_of_loading / port_of_discharge: the port name as a place (Shanghai, Ningbo, Shenzhen Yantian,
  Ho Chi Minh City, Rotterdam, Hamburg, Genoa). "via Rotterdam", "über Hamburg" is the port of discharge.
  Fill port_of_loading only from a line that names the port of loading or pick-up place (Port of loading,
  POL, Verladehafen, porto di imbarco, Pick-up: Shanghai); the place after an Incoterm ("FOB Ningbo")
  belongs to the incoterm and does not fill port_of_loading or origin_city.
- dangerous_goods: true if the goods are declared dangerous (UN number, ADR, IMDG, Gefahrgut, merce
  pericolosa); false only if the email says they are not; otherwise null. un_number as "UN1234";
  adr_class as the class number, e.g. "3" or "9".
- tail_lift / private_address: true only if stated.
- commodity: as written, in the original language.
UNREADABLE: if the shipment details are only in an attachment that is marked unreadable, or in a
scanned page you cannot read with confidence, set unreadable_reason to a short explanation and leave
the unreadable fields null. Never guess the text of a blurred scan.
"""


def instructions() -> str:
    """The system prompt with the company name and business description of the brand kit in use now
    (read at call time, so a kit saved on the Branding screen applies to the next extraction)."""
    kit = brand.get()
    return INSTRUCTIONS_TEMPLATE.replace("__COMPANY__", kit["company_name"]).replace(
        "__BUSINESS__", kit["business_description"])


def __getattr__(name: str):  # extract.INSTRUCTIONS: the current prompt, as instructions()
    if name == "INSTRUCTIONS":
        return instructions()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _hash(*parts: str) -> str:
    h = hashlib.sha256()
    for p in parts:
        h.update(p.encode("utf-8"))
        h.update(b"\0")
    return h.hexdigest()[:12]


SCHEMA_HASH = _hash(json.dumps(Extraction.model_json_schema(), sort_keys=True))




IMAGE_WIDTH_PX = 1400  # scanned pages go to the model as PNG at this width


def _segment(names: list[str]) -> str:
    kinds = {Path(n).suffix.lower().lstrip(".") for n in names}
    return "pdf" if "pdf" in kinds else "xlsx" if "xlsx" in kinds else "body"


def segment_of(email: dict) -> str:
    return _segment(email["attachments"])


def _default_files(email: dict, attachments: list[ParsedAttachment]) -> list[Path | None]:
    """Attachment files for scanned-page images: the inbox layout (email["attachments"] refs)."""
    refs = email.get("attachments") or []
    return [attachment_path(r) for r in refs] if len(refs) == len(attachments) else [None] * len(attachments)


def build_content(email: dict, attachments: list[ParsedAttachment],
                  files: list[Path | None] | None = None) -> list[providers.ContentPart]:
    """Provider-neutral user content: the email as text, each attachment's text, and an image of every
    scanned page. `files` are the attachment files in the same order (needed only for scans)."""
    files = files if files is not None else _default_files(email, attachments)
    text = (f"Received: {email['received_at']}\nFrom: {email.get('from_name', '')} <{email.get('from_email', '')}>\n"
            f"Subject: {email.get('subject', '')}\n\n{email.get('body', '')}")
    content: list[providers.ContentPart] = [{"type": "text", "text": text}]
    for att, path in zip(attachments, files):
        content.append({"type": "text", "text": att.text})
        for page in att.pages:
            if page.scanned:
                if path is None:
                    raise ValueError(f"{att.name} p.{page.number} is a scan: pass its file to render the page image")
                png = render_page_png(path, page.number, IMAGE_WIDTH_PX)
                content.append({"type": "text", "text": f"[image of {att.name} p.{page.number}]"})
                content.append({"type": "image", "media_type": "image/png",
                                "data": base64.b64encode(png).decode("ascii")})
    return content


def build_input(email: dict, attachments: list[ParsedAttachment]) -> list[dict]:
    """The OpenAI Responses API input for one email (kept for the recorded run and its tests)."""
    return to_openai_input(build_content(email, attachments))


def _cost(model: str, usage: dict) -> float | None:
    """Cached input tokens (the shared instructions, served from the provider's prompt cache) bill at the
    cached rate. Runs recorded before 2026-10-01 have no cached count, so they are priced as if nothing
    was cached. A model without a price in config.PRICE_PER_M_TOKENS has an unknown cost: None."""
    price = config.PRICE_PER_M_TOKENS.get(model)
    if price is None:
        return None
    pin, pcached, pout = price
    cached = usage.get("cached_tokens", 0)
    return ((usage["input_tokens"] - cached) * pin + cached * pcached + usage["output_tokens"] * pout) / 1e6


def _round_cost(cost: float | None) -> float | None:
    return None if cost is None else round(cost, 6)


def _add_costs(*costs: float | None) -> float | None:
    return None if any(c is None for c in costs) else sum(costs)


def as_provider(client_or_provider) -> providers.Provider:
    """A Provider as is; anything else is taken to be an OpenAI client (the pre-provider interface)."""
    if isinstance(client_or_provider, providers.Provider):
        return client_or_provider
    return OpenAIProvider(client=client_or_provider)


def call_model(provider: providers.Provider, model: str, effort: str | None, email_id: str,
               content: list[providers.ContentPart]) -> dict:
    """One attempt; returns {provider, model, ok, extraction|error, usage, seconds, cost_usd}."""
    started = time.time()
    rec = {"provider": provider.name, "model": model, "ok": False, "usage": providers.empty_usage()}
    try:
        res = provider.parse(system=instructions(), content=content, schema=Extraction, model=model, effort=effort)
        rec["usage"] = {**providers.empty_usage(), **res.usage}
        if res.refusal:
            rec["error"] = f"refusal: {res.refusal}"
        elif res.parsed is None:
            rec["error"] = res.schema_error or "no parsed output"
        else:
            ex = res.parsed.model_dump()
            ex["email_id"] = email_id
            rec["ok"], rec["extraction"] = True, ex
    except Exception as e:  # network, schema or API errors are logged, never fatal for the run
        rec["error"] = f"{type(e).__name__}: {str(e)[:300]}"
    rec["seconds"] = round(time.time() - started, 1)
    rec["cost_usd"] = _round_cost(_cost(model, rec["usage"]))
    return rec


def _cache_path(provider_name: str, email_id: str, model: str, effort: str | None, input_hash: str) -> Path:
    key = _hash(PROMPT_VERSION, instructions(), SCHEMA_HASH, effort or "", input_hash)
    safe = lambda s: s.replace("/", "_").replace("\\", "_")
    return config.CACHE_DIR / f"{safe(email_id)}.{safe(provider_name)}.{safe(model)}.{key}.json"


def attempt(provider: providers.Provider, model: str, effort: str | None, email: dict,
            atts: list[ParsedAttachment], content: list[providers.ContentPart], input_hash: str,
            use_cache: bool = True) -> dict:
    """Cached call with one retry on refusal or schema failure; adds the citation check."""
    path = _cache_path(provider.name, email["email_id"], model, effort, input_hash)
    if use_cache and path.exists():
        rec = json.loads(path.read_text(encoding="utf-8"))
        rec["cached"] = True
        return rec
    rec = call_model(provider, model, effort, email["email_id"], content)
    if not rec["ok"]:
        retry = call_model(provider, model, effort, email["email_id"], content)
        retry["retried_after"] = rec.get("error")
        retry["usage"] = {k: rec["usage"].get(k, 0) + retry["usage"].get(k, 0) for k in retry["usage"]}
        retry["cost_usd"] = _round_cost(_add_costs(rec["cost_usd"], retry["cost_usd"]))
        rec = retry
    if rec["ok"]:
        checks = citations.check(rec["extraction"], email, atts)
        rec["checks"] = checks
        rec["unconfirmed"] = [f for f, c in checks.items() if c["status"] == citations.UNCONFIRMED]
    if rec["ok"] or "refusal" in rec.get("error", ""):  # do not cache transient API errors
        config.CACHE_DIR.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(rec, ensure_ascii=False, indent=1), encoding="utf-8")
    rec["cached"] = False
    return rec


def extract_request(email: dict, attachments: list[ParsedAttachment], *,
                    provider: providers.Provider | None = None,
                    settings: config.LLMSettings | None = None,
                    files: list[Path | None] | None = None,
                    use_cache: bool = True) -> dict:
    """Extract one incoming request live: provider call, citation check, retry and escalation.

    email: {email_id, received_at, from_name, from_email, subject, body, ...}; attachments: the
    parsed attachments (parse.parse_attachment); files: their files in the same order, needed only
    to render scanned pages (default: the inbox layout, from email["attachments"]).
    provider / settings default to the configured ones (config.current_llm_settings(),
    providers.get_provider); a missing provider or key raises providers.ProviderConfigError.
    Returns {email_id, segment, provider, attempts, escalated, final_model, extraction, checks}.
    """
    settings = settings or config.current_llm_settings()
    provider = provider or providers.get_provider(settings)
    if not settings.model:
        raise providers.ProviderConfigError("QUOTE_DESK_LLM_MODEL is not set and the provider has no default model")
    content = build_content(email, attachments, files)
    input_hash = _hash(json.dumps(email, sort_keys=True, ensure_ascii=False), *(a.text for a in attachments))
    segment = _segment([a.name for a in attachments])
    first_model = config.SEGMENT_MODEL.get(segment, settings.model)
    fallback = settings.fallback_model
    attempts = [attempt(provider, first_model, settings.effort, email, attachments, content, input_hash, use_cache)]
    first = attempts[0]
    failed = not first["ok"] or bool(first.get("unconfirmed"))
    if failed and config.ESCALATE_ON_FAILURE and fallback and first_model != fallback:
        attempts.append(attempt(provider, fallback, settings.effort, email, attachments, content, input_hash,
                                use_cache))
    final = next((a for a in reversed(attempts) if a["ok"]), None)
    result = {
        "email_id": email["email_id"], "segment": segment, "provider": provider.name, "attempts": attempts,
        "escalated": len(attempts) > 1, "final_model": final["model"] if final else None,
    }
    if final:
        result["extraction"], result["checks"] = final["extraction"], final["checks"]
    else:  # no model produced a usable result: the email goes to "unreadable" with the reason logged
        result["extraction"] = Extraction(email_id=email["email_id"], kind="quote_request", language="en",
                                          unreadable_reason="AI extraction failed: " + attempts[-1].get("error", "")
                                          ).model_dump()
        result["checks"] = citations.check(result["extraction"], email, attachments)
    return result


def extract_email(client, email: dict, use_cache: bool = True,
                  settings: config.LLMSettings | None = None) -> dict:
    """One inbox email: parse its attachments from the data folder, then extract_request.
    `client` is a Provider, an OpenAI client (wrapped as the openai provider), or None (configured)."""
    atts = [parse_attachment(attachment_path(a)) for a in email["attachments"]]
    provider = as_provider(client) if client is not None else None
    return extract_request(email, atts, provider=provider, settings=settings, use_cache=use_cache)


def load_emails() -> dict[str, dict]:
    with config.EMAILS_FILE.open(encoding="utf-8") as f:
        return {e["email_id"]: e for e in map(json.loads, f)}


def _sum_cost(calls: list[dict]) -> float | None:
    total = _add_costs(*(a.get("cost_usd") for a in calls))
    return None if total is None else round(total, 4)


def run(ids: list[str], name: str, use_cache: bool = True, provider: providers.Provider | None = None) -> Path:
    load_dotenv(config.ENV_FILE)
    settings = config.llm_settings()  # after .env is loaded
    if provider is None:
        try:
            provider = providers.get_provider(settings)
        except providers.ProviderConfigError as e:
            sys.exit(str(e))
    emails = load_emails()
    started = time.time()
    with ThreadPoolExecutor(config.MAX_WORKERS) as pool:
        results = list(pool.map(lambda i: extract_email(provider, emails[i], use_cache, settings), ids))
    new_calls = [a for r in results for a in r["attempts"] if not a.get("cached")]
    summary = {
        "name": name, "started_at": datetime.fromtimestamp(started).isoformat(timespec="seconds"),
        "seconds": round(time.time() - started, 1), "prompt_version": PROMPT_VERSION,
        "provider": provider.name, "model": settings.model, "fallback_model": settings.fallback_model,
        "reasoning_effort": settings.effort, "segment_model": config.SEGMENT_MODEL,
        "emails": len(ids), "escalated": sum(r["escalated"] for r in results),
        "failed": sum(r["final_model"] is None for r in results),
        "new_calls": len(new_calls),
        "usage_this_run": {m: {"calls": sum(1 for a in new_calls if a["model"] == m),
                               "input_tokens": sum(a["usage"]["input_tokens"] for a in new_calls if a["model"] == m),
                               "output_tokens": sum(a["usage"]["output_tokens"] for a in new_calls if a["model"] == m),
                               "cached_tokens": sum(a["usage"].get("cached_tokens", 0) for a in new_calls if a["model"] == m),
                               "cost_usd": _sum_cost([a for a in new_calls if a["model"] == m])}
                           for m in {a["model"] for a in new_calls}},
        "results": results,
    }
    config.RUNS_DIR.mkdir(parents=True, exist_ok=True)
    out = config.RUNS_DIR / f"{datetime.now():%Y%m%d-%H%M%S}_{name}.json"
    out.write_text(json.dumps(summary, ensure_ascii=False, indent=1), encoding="utf-8")
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--ids", help="comma-separated email ids, or @file with one id per line")
    ap.add_argument("--all", action="store_true", help="all inbox emails")
    ap.add_argument("--name", default="run")
    ap.add_argument("--no-cache", action="store_true")
    args = ap.parse_args()
    if args.all:
        ids = list(load_emails())
    elif args.ids and args.ids.startswith("@"):
        ids = Path(args.ids[1:]).read_text().split()
    elif args.ids:
        ids = args.ids.split(",")
    else:
        ap.error("give --ids or --all")
    out = run(ids, args.name, use_cache=not args.no_cache)
    s = json.loads(out.read_text(encoding="utf-8"))
    print(f"{out}\n{s['emails']} emails in {s['seconds']} s · escalated {s['escalated']} · failed {s['failed']} · "
          f"new calls {s['new_calls']}")
    for m, u in s["usage_this_run"].items():
        print(f"  {m}: {u['calls']} calls, {u['input_tokens']:,} in ({u['cached_tokens']:,} cached) / "
              f"{u['output_tokens']:,} out tokens, "
              + (f"USD {u['cost_usd']:.4f}" if u["cost_usd"] is not None else "cost unknown (no price for this model)"))
    for r in s["results"]:
        for a in r["attempts"]:
            if not a["ok"] or a.get("unconfirmed"):
                print(f"  {r['email_id']} {a['model']}: {a.get('error') or 'unconfirmed ' + ', '.join(a['unconfirmed'])}")


if __name__ == "__main__":
    main()
