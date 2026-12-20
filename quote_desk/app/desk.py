"""The desk page's data, built from the database in the same shape render.build_data embeds offline.

Server mode adds `meta.server` (user, CSRF token, which outputs are simulated), `decisions` (the
persisted decision log per request) and, per record, `pipeline`, `quote`, `outbound` and `recipient`
({to, valid, problem}: the customer's address and why the desk cannot send to it). Page images
are URLs served by the app instead of embedded base64.

The page's list (`/` and `/api/desk`) carries slim records (`slim: true`): the parsed attachment content
(`sheets`, `text`, each page's `text`) is left out, because it is most of the payload and only the
request view shows it; that view fetches `/api/requests/{id}`, which has the full record. The offline
page (render.py) embeds full records and has no server to fetch from.
"""
from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from quote_desk import config, render, rules
from quote_desk.schema import FIELDS

from .db import Decision, OutboundEmail, PipelineResult, Quote, Request, TmsRecord
from .workflow import Desk


def page_image_url(request_id: str, position: int, page: int) -> str:
    return f"/api/requests/{request_id}/attachments/{position}/pages/{page}.png"


def _clock(s: Session, demo: bool) -> datetime:
    """'Now' for waiting times: the last demo email in demo mode (as the offline page), else the real clock."""
    if demo:
        latest = s.scalar(select(Request.received_at).where(Request.source == "demo")
                          .order_by(Request.received_at.desc()).limit(1))
        if latest:
            return datetime.fromisoformat(latest)
    return datetime.now(UTC).replace(tzinfo=None)


# Parsed attachment content the list does not need (the request view fetches the full record).
HEAVY_ATTACHMENT_KEYS = ("sheets", "text")
HEAVY_PAGE_KEYS = ("text",)


def page_record(req: Request, res: PipelineResult, as_of: datetime, desk: Desk,
                quote: Quote | None, outbound: list[OutboundEmail], tms: list[TmsRecord] | None = None,
                *, slim: bool = False) -> dict:
    """One request as the page shows it. `slim` leaves out the parsed attachment content (for the list)."""
    rec = res.record
    attachments = []
    for pos, view in enumerate(rec["attachments"]):
        pages = [{**p, "image": page_image_url(req.id, pos, p["number"])} for p in view["pages"]]
        if slim:
            view = {k: v for k, v in view.items() if k not in HEAVY_ATTACHMENT_KEYS}
            pages = [{k: v for k, v in p.items() if k not in HEAVY_PAGE_KEYS} for p in pages]
        attachments.append({**view, "pages": pages})
    received = datetime.fromisoformat(req.received_at)
    assessment = dict(rec["assessment"])
    if assessment.get("clarification"):  # the sign-off of the brand kit in use now
        assessment["clarification"] = rules.current_clarification(assessment["clarification"])
    return {
        "email": rec["email"], "attachments": attachments, "extraction": rec["extraction"],
        "checks": rec["checks"], "assessment": assessment,
        "stale": desk.stale(assessment.get("draft")),
        # where a quote or clarification would go, and why it cannot (the rep may type another address)
        "recipient": desk.recipient(rec),
        "waiting_hours": round((as_of - received).total_seconds() / 3600, 1),
        "ai": rec.get("ai"), "followups": [],
        "pipeline": {"status": res.status, "error": res.error, "source": req.source},
        "quote": desk.quote_view(quote), "outbound": [o.to_page() for o in outbound],
        "tms": [t.to_page() for t in (tms or [])],
        "slim": slim,
    }


def build_desk_data(s: Session, desk: Desk, *, demo: bool, user: str, role: str = "admin",
                    csrf: str, simulated: dict[str, bool], extra_server: dict | None = None) -> dict:
    as_of = _clock(s, demo)
    reqs = s.scalars(select(Request).options(selectinload(Request.result)).order_by(Request.received_at,
                                                                                     Request.id)).all()
    quotes = {q.request_id: q for q in s.scalars(select(Quote).options(selectinload(Quote.acceptance))
                                                 .order_by(Quote.id))}
    outbound: dict[str, list[OutboundEmail]] = {}
    for o in s.scalars(select(OutboundEmail).order_by(OutboundEmail.id)):
        outbound.setdefault(o.request_id, []).append(o)
    tms: dict[str, list[TmsRecord]] = {}
    for t in s.scalars(select(TmsRecord).order_by(TmsRecord.id)):
        tms.setdefault(t.request_id, []).append(t)
    decisions: dict[str, list[dict]] = {}
    for d in s.scalars(select(Decision).order_by(Decision.id)):
        decisions.setdefault(d.request_id, []).append(d.to_page())

    records = [page_record(r, r.result, as_of, desk, quotes.get(r.id), outbound.get(r.id, []), tms.get(r.id, []),
                           slim=True)
               for r in reqs if r.result is not None]
    by_id = {r["email"]["email_id"]: r for r in records}
    for r in records:
        link = r["assessment"].get("link")
        if link and link.get("parent") in by_id:
            by_id[link["parent"]]["followups"].append(
                {"email_id": r["email"]["email_id"], "type": link["type"], "received_at": r["email"]["received_at"]})
    return {
        "meta": {
            "mode": "demo" if demo else "live",
            "note": ("Demo mode: synthetic requests with AI results from a recorded run." if demo
                     else "Live extraction through the configured model provider."),
            "generated_at": datetime.now().isoformat(timespec="seconds"),
            "as_of": as_of.isoformat(sep=" ", timespec="minutes"),
            "fields": FIELDS,
            "buckets": render.BUCKET_LABELS,
            "target_margin": {k: str(v) for k, v in config.TARGET_MARGIN.items()},
            "margin_floor": {k: str(v) for k, v in config.MARGIN_FLOOR.items()},
            "senior_above_eur": str(config.SENIOR_REVIEW_ABOVE_EUR),
            "round_to_eur": str(config.ROUND_TO_EUR),
            "brand": render.brand_meta(),
            "review_idle_seconds": config.REVIEW_IDLE_SECONDS,
            "server": {"user": user, "role": role, "csrf": csrf, "demo": demo, "simulated": simulated, **(extra_server or {})},
        },
        "records": records,
        "decisions": decisions,
        "metrics": None,
    }
