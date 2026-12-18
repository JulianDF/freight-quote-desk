"""The desk page's data, built from the database in the same shape render.build_data embeds offline.

Server mode adds `meta.server` (user, CSRF token, which outputs are simulated), `decisions` (the
persisted decision log per request) and, per record, `pipeline`, `quote` and `outbound`. Page images
are URLs served by the app instead of embedded base64.
"""
from __future__ import annotations

from datetime import datetime, timezone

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
    return datetime.now(timezone.utc).replace(tzinfo=None)


def page_record(req: Request, res: PipelineResult, as_of: datetime, desk: Desk,
                quote: Quote | None, outbound: list[OutboundEmail], tms: list[TmsRecord] | None = None) -> dict:
    rec = res.record
    attachments = []
    for pos, view in enumerate(rec["attachments"]):
        view = {**view, "pages": [{**p, "image": page_image_url(req.id, pos, p["number"])} for p in view["pages"]]}
        attachments.append(view)
    received = datetime.fromisoformat(req.received_at)
    assessment = dict(rec["assessment"])
    if assessment.get("clarification"):  # the sign-off of the brand kit in use now
        assessment["clarification"] = rules.current_clarification(assessment["clarification"])
    return {
        "email": rec["email"], "attachments": attachments, "extraction": rec["extraction"],
        "checks": rec["checks"], "assessment": assessment,
        "stale": desk.stale(assessment.get("draft")),
        "waiting_hours": round((as_of - received).total_seconds() / 3600, 1),
        "ai": rec.get("ai"), "followups": [],
        "pipeline": {"status": res.status, "error": res.error, "source": req.source},
        "quote": desk.quote_view(quote), "outbound": [o.to_page() for o in outbound],
        "tms": [t.to_page() for t in (tms or [])],
    }


def build_desk_data(s: Session, desk: Desk, *, demo: bool, user: str, csrf: str,
                    simulated: dict[str, bool], extra_server: dict | None = None) -> dict:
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

    records = [page_record(r, r.result, as_of, desk, quotes.get(r.id), outbound.get(r.id, []), tms.get(r.id, []))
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
            "server": {"user": user, "csrf": csrf, "demo": demo, "simulated": simulated, **(extra_server or {})},
        },
        "records": records,
        "decisions": decisions,
        "metrics": None,
    }
