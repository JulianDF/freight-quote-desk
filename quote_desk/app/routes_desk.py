"""The rep's routes (login required, CSRF on POST; enforced by security.Guard): the desk page and its
data, the request API (intake, re-processing, re-pricing, decisions, TMS retry), attachments and their
rendered pages, the audit log and the status overview."""
from __future__ import annotations

import base64
import binascii
import logging
import threading
from collections import OrderedDict
from urllib.parse import quote as url_quote

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response
from pydantic import BaseModel, Field
from sqlalchemy import func, or_, select
from starlette.concurrency import run_in_threadpool

from quote_desk import pricing, render
from quote_desk.parse import render_page_png

from . import admin, integrations, workflow
from .accounts import ROLE_ADMIN
from .context import AppContext
from .db import AuditEntry, OutboundEmail, PipelineResult, Quote, StoredAttachment, TmsRecord
from .db import Request as RequestRow
from .desk import _clock, build_desk_data, page_record
from .pipeline import MAX_ATTACHMENT_BYTES, IncomingAttachment, IntakeError
from .ports import describe
from .security import DESK_AUDIT_PREFIXES
from .workflow import ActionRefused, status_of

log = logging.getLogger("quote_desk.app")
PAGE_CACHE_SIZE = 64


class IntakeAttachmentIn(BaseModel):
    filename: str = Field(max_length=255)
    content_base64: str
    content_type: str | None = None


class IntakeIn(BaseModel):
    from_name: str = Field("", max_length=255)
    from_email: str = Field("", max_length=320)
    to: str = Field("", max_length=320)
    subject: str = Field("", max_length=2000)
    body: str = Field("", max_length=200_000)
    received_at: str | None = None
    external_id: str | None = Field(None, max_length=255)
    attachments: list[IntakeAttachmentIn] = []


def content_disposition(filename: str) -> str:
    """attachment; with an ASCII fallback name and the UTF-8 name per RFC 6266 / RFC 5987."""
    fallback = "".join(c if 32 <= ord(c) < 127 and c not in '"\\' else "_" for c in filename) or "attachment"
    return f"attachment; filename=\"{fallback}\"; filename*=UTF-8''{url_quote(filename, safe='')}"


def register(app: FastAPI, ctx: AppContext) -> None:
    settings, sessions, desk, pipeline = ctx.settings, ctx.sessions, ctx.desk, ctx.pipeline
    page_cache: OrderedDict[tuple, bytes] = OrderedDict()
    page_cache_lock = threading.Lock()  # the page-image route runs in the thread pool

    # --- the desk page and its data ------------------------------------------------------------
    def desk_data(request: Request) -> dict:
        with sessions() as s:
            return build_desk_data(s, desk, demo=settings.demo, user=request.session["user"],
                                   role=request.state.principal.role, csrf=request.session["csrf"], simulated=ctx.simulated,
                                   extra_server={"rate_sheets": pricing.rate_sheet_status()})

    @app.get("/")
    def page(request: Request):
        return HTMLResponse(render.render_html(desk_data(request), logo_url=admin.LOGO_ROUTE))

    @app.get("/api/desk")
    def api_desk(request: Request):
        return desk_data(request)

    def record_json(s, req: RequestRow) -> dict:
        res = req.result
        quote = s.scalar(select(Quote).where(Quote.request_id == req.id).order_by(Quote.id.desc()))
        outbound = list(s.scalars(select(OutboundEmail).where(OutboundEmail.request_id == req.id)
                                  .order_by(OutboundEmail.id)))
        tms = list(s.scalars(select(TmsRecord).where(TmsRecord.request_id == req.id).order_by(TmsRecord.id)))
        rec = page_record(req, res, _clock(s, settings.demo), desk, quote, outbound, tms)
        rec["decisions"] = [d.to_page() for d in desk.log(s, req.id)]
        return rec

    # --- requests ------------------------------------------------------------------------------
    @app.get("/api/requests")
    def list_requests(bucket: str | None = None, limit: int = 500):
        with sessions() as s:
            q = select(RequestRow, PipelineResult).join(PipelineResult).order_by(RequestRow.received_at.desc())
            if bucket:
                q = q.where(PipelineResult.bucket == bucket)
            rows = s.execute(q.limit(max(1, min(limit, 5000)))).all()
            return {"requests": [{"id": r.id, "source": r.source, "received_at": r.received_at,
                                  "from_email": r.from_email, "subject": r.subject, "bucket": p.bucket,
                                  "status": p.status, "error": p.error, "link_parent": p.link_parent}
                                 for r, p in rows]}

    @app.get("/api/requests/{request_id}")
    def get_request(request_id: str):
        with sessions() as s:
            req = s.get(RequestRow, request_id)
            if req is None or req.result is None:
                return JSONResponse({"detail": "request not found"}, status_code=404)
            return record_json(s, req)

    @app.post("/api/requests", status_code=201)
    def intake(request: Request, body: IntakeIn):
        """Manual JSON intake for testing: runs the full pipeline on one message."""
        atts = []
        for a in body.attachments:
            try:
                content = base64.b64decode(a.content_base64, validate=True)
            except (binascii.Error, ValueError):
                return JSONResponse({"detail": f"attachment {a.filename!r} is not valid base64"}, status_code=400)
            if len(content) > MAX_ATTACHMENT_BYTES:
                return JSONResponse({"detail": f"attachment {a.filename!r} is too large"}, status_code=413)
            atts.append(IncomingAttachment(a.filename, content, a.content_type or "application/octet-stream"))
        message = body.model_dump(exclude={"attachments", "external_id"})
        try:
            res = pipeline.process_request(message, atts, source="manual", external_id=body.external_id,
                                           actor=request.session["user"])
        except IntakeError as e:
            return JSONResponse({"detail": str(e)}, status_code=400)
        return {"id": res.request_id, "status": res.status, "error": res.error, "bucket": res.bucket,
                "rule": res.record["assessment"]["rule"]}

    @app.post("/api/requests/{request_id}/reprocess")
    def reprocess(request: Request, request_id: str):
        with sessions() as s:
            req = s.get(RequestRow, request_id)
            if req is None:
                return JSONResponse({"detail": "request not found"}, status_code=404)
            reason = desk.reprocess_refusal(s, request_id)
            if reason is not None:
                return JSONResponse({"detail": reason}, status_code=409)
        try:  # the guard runs when the result is stored: a decision taken meanwhile wins (409)
            res = pipeline.reprocess(request_id, actor=request.session["user"], guard=lambda s2: desk.lock_for_reprocess(s2, request_id))
        except ActionRefused as e:
            return JSONResponse({"detail": e.message}, status_code=e.status)
        return {"id": res.request_id, "status": res.status, "error": res.error, "bucket": res.bucket}

    @app.post("/api/requests/{request_id}/reprice")
    def reprice_request(request: Request, request_id: str):
        """Price a stale draft again from today's rates. Voids earlier approvals and escalations."""
        if settings.demo:
            return JSONResponse({"detail": "re-pricing is off in demo mode: the demo data and its rate sheets "
                                           "are dated in the past"}, status_code=409)
        user = request.session["user"]
        with sessions() as s:
            req = s.get(RequestRow, request_id)
            if req is None or req.result is None:
                return JSONResponse({"detail": "request not found"}, status_code=404)
            if status_of(req.result.bucket, desk.log(s, request_id)).processed:
                return JSONResponse({"detail": "this request is already processed"}, status_code=409)
            if not desk.stale((req.result.record.get("assessment") or {}).get("draft")):
                return JSONResponse({"detail": "the draft is still valid: nothing to re-price"}, status_code=409)
        try:
            res = pipeline.reprice(request_id, workflow.today(), actor=user)
        except RuntimeError as e:
            return JSONResponse({"detail": str(e)}, status_code=409)
        with sessions() as s:
            draft = res.record["assessment"].get("draft") or {}
            try:
                desk.record_repriced(s, request_id, draft, user, workflow.today())
            except ActionRefused as e:
                s.rollback()
                return JSONResponse({"detail": e.message}, status_code=e.status)
            return record_json(s, s.get(RequestRow, request_id))

    @app.post("/api/requests/{request_id}/actions")
    async def action(request: Request, request_id: str):
        try:
            payload = await request.json()
        except ValueError:
            return JSONResponse({"detail": "body must be JSON"}, status_code=400)
        if not isinstance(payload, dict):
            return JSONResponse({"detail": "body must be a JSON object"}, status_code=400)
        user, role = request.session["user"], request.state.principal.role

        def run():  # sending and the TMS call block: in the thread pool, never on the event loop
            with sessions() as s:
                try:
                    return desk.apply(s, request_id, payload, user, role)
                except ActionRefused as e:
                    s.rollback()
                    return JSONResponse({"detail": e.message}, status_code=e.status)

        return await run_in_threadpool(run)

    @app.post("/api/requests/{request_id}/tms-retry")
    async def tms_retry(request: Request, request_id: str):
        try:
            payload = await request.json()
        except ValueError:
            payload = {}
        # {"confirmed": true}: the rep checked the TMS after an answer that left the record uncertain
        confirmed = isinstance(payload, dict) and payload.get("confirmed") is True
        user = request.session["user"]
        return await run_in_threadpool(lambda: _retry(request_id, user, confirmed))

    def _retry(request_id: str, user: str, confirmed: bool):
        with sessions() as s:
            try:
                return desk.retry_tms(s, request_id, user, confirmed)
            except ActionRefused as e:
                s.rollback()
                return JSONResponse({"detail": e.message}, status_code=e.status)

    # --- attachments --------------------------------------------------------------------------------
    def attachment(s, request_id: str, position: int) -> StoredAttachment | None:
        return s.scalar(select(StoredAttachment).where(StoredAttachment.request_id == request_id,
                                                       StoredAttachment.position == position))

    @app.get("/api/requests/{request_id}/attachments/{position}")
    def download(request_id: str, position: int):
        with sessions() as s:
            att = attachment(s, request_id, position)
            if att is None:
                return JSONResponse({"detail": "attachment not found"}, status_code=404)
            return Response(att.data, media_type="application/octet-stream",
                            headers={"Content-Disposition": content_disposition(att.filename)})

    @app.get("/api/requests/{request_id}/attachments/{position}/pages/{page}.png")
    def page_image(request_id: str, position: int, page: int):
        key = (request_id, position, page)
        with page_cache_lock:
            png = page_cache.get(key)
        if png is None:
            with sessions() as s:
                att = attachment(s, request_id, position)
                if att is None or not att.filename.lower().endswith(".pdf") or page < 1:
                    return JSONResponse({"detail": "page not found"}, status_code=404)
                from .pipeline import materialise
                try:
                    with materialise([att]) as paths:
                        png = render_page_png(paths[0], page, render.PAGE_IMAGE_WIDTH)
                except Exception as e:  # a page past the end, or a PDF the renderer cannot read
                    log.info("page image %s/%s/%s not rendered: %s: %s", request_id, position, page,
                             type(e).__name__, e)
                    return JSONResponse({"detail": "page not found"}, status_code=404)
            with page_cache_lock:
                page_cache[key] = png
                while len(page_cache) > PAGE_CACHE_SIZE:
                    page_cache.popitem(last=False)
        return Response(png, media_type="image/png", headers={"Cache-Control": "private, max-age=3600"})

    # --- audit log and status ---------------------------------------------------------------------
    @app.get("/api/audit")
    def audit_log(request: Request, limit: int = 200, request_id: str | None = None):
        """The admin reads everything; other roles only desk work (security.DESK_AUDIT_PREFIXES)."""
        with sessions() as s:
            q = select(AuditEntry).order_by(AuditEntry.id.desc()).limit(max(1, min(limit, 2000)))
            if request.state.principal.role != ROLE_ADMIN:
                q = q.where(or_(*(AuditEntry.action.startswith(p, autoescape=True)
                                  for p in DESK_AUDIT_PREFIXES)))
            if request_id:
                q = q.where(AuditEntry.request_id == request_id)
            return {"entries": [e.to_dict() for e in s.scalars(q)]}

    @app.get("/api/status")
    def status():
        with sessions() as s:
            counts = dict(s.execute(select(PipelineResult.bucket, func.count()).group_by(PipelineResult.bucket)).all())
        plan, keeper, connectors = ctx.plan, ctx.keeper, ctx.connectors
        email_sender, tms_recorder = ctx.email_sender, ctx.tms_recorder
        graph = {"managed": plan.managed, "reason": plan.reason or None}
        if keeper:
            graph.update(notification_url=plan.notification_url, last=keeper.status())
        hook = connectors.webhooks.get("microsoft_graph")
        if connectors.graph is not None and hasattr(hook, "status"):
            graph["webhook"] = hook.status()  # clientState rejections since this process started
        inbound = ctx.jobs.status()
        return {"demo": settings.demo, "simulated": ctx.simulated, "buckets": counts,
                "email_sender": describe(email_sender), "tms_recorder": describe(tms_recorder),
                "connectors": {**connectors.describe(), "email": describe(email_sender), "tms": describe(tms_recorder)},
                "inputs": integrations.describe_inputs(connectors),
                "ignored_in_demo_mode": ctx.ignored,
                "graph_subscription": graph,
                "inbound_jobs": inbound,
                "failed_inbound_jobs": (inbound.get("counts") or {}).get("failed", 0),
                "rate_sheets": pricing.rate_sheet_status()}
