"""The quote desk server: FastAPI app factory, routes, login and the public accept page.

Run locally:   uvicorn quote_desk.app.main:create_app --factory --port 8000
In Docker:     docker compose up   (demo mode, Postgres; see docker-compose.yml)

Public routes: /login, /healthz, /accept/{token}, /brand/logo/{slot} and the inbound webhooks under
/webhooks/ (quote_desk/app/webhooks.py, each checks its own secret). Everything else needs a
logged-in session; state-changing requests also need the session's CSRF token (X-CSRF-Token header).

Connectors: at start-up `build_connectors(environment)` picks the real connectors that are configured
and simulated ones for the rest; in demo mode everything is simulated (quote_desk/app/integrations.py).
Admin screens (Branding, Rate sheets) are in quote_desk/app/admin.py.
"""
from __future__ import annotations

import asyncio
import base64
import binascii
import contextlib
import hashlib
import hmac
import html as html_lib
import logging
import os
import secrets
from collections import OrderedDict
from pathlib import Path
from urllib.parse import quote as url_quote

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from pydantic import BaseModel, Field
from sqlalchemy import func, select, text
from sqlalchemy.engine import make_url
from starlette.concurrency import run_in_threadpool
from starlette.middleware.sessions import SessionMiddleware

from quote_desk import config, pricing, render
from quote_desk.connectors import ConnectorSet
from quote_desk.parse import render_page_png

from . import admin, auth, integrations, quote_email, webhooks
from .db import (AuditEntry, OutboundEmail, PipelineResult, Quote, StoredAttachment, TmsRecord, create_tables,
                 make_engine, make_sessionmaker)
from .db import Request as RequestRow
from .desk import build_desk_data, page_record, _clock
from .inbound import InboundJobs
from .pipeline import MAX_ATTACHMENT_BYTES, IncomingAttachment, IntakeError, Pipeline, live_extractor
from .ports import EmailSender, TmsRecorder, describe, is_simulated
from . import workflow
from .workflow import ActionRefused, Desk, REPRICED, status_of

log = logging.getLogger("quote_desk.app")
TEMPLATES = Path(__file__).resolve().parent / "templates"
PUBLIC_PREFIXES = ("/accept/", "/webhooks/", admin.LOGO_ROUTE + "/")
PUBLIC_PATHS = {"/login", "/healthz", "/favicon.ico"}
UNSAFE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}
MAX_INTAKE_BYTES = 40 * 1024 * 1024
SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",  # accept links carry a token: never leak it in a Referer header
    "Content-Security-Policy": ("default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; "
                                "script-src 'self' 'unsafe-inline'; connect-src 'self'; form-action 'self'; "
                                "frame-ancestors 'none'; base-uri 'none'"),
}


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


def _is_public(path: str) -> bool:
    return path in PUBLIC_PATHS or path.startswith(PUBLIC_PREFIXES)


def _client_ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"


DEFAULT_POSTGRES_PASSWORD = "quote_desk"  # docker-compose.yml's default when POSTGRES_PASSWORD is not set


def check_implicit_demo(env, settings: config.AppSettings) -> None:
    """With QUOTE_DESK_DEMO unset and no model provider the app would start in demo mode, replacing
    every real connector with a simulated one. Refuse when real settings are present, so a forgotten
    provider never silently turns a real installation into the demo."""
    if not settings.demo or (env.get("QUOTE_DESK_DEMO") or "").strip():
        return
    names = [k for k in (*integrations.REAL_CONNECTOR_VARIABLES, "QUOTE_DESK_ADMIN_PASSWORD")
             if (env.get(k) or "").strip()]
    if names:
        raise auth.StartupRefused(
            "refusing to start: QUOTE_DESK_DEMO is not set and no model provider is configured "
            "(QUOTE_DESK_LLM_PROVIDER is empty), so the app would start in demo mode and ignore these "
            f"settings: {', '.join(names)}. Set QUOTE_DESK_LLM_PROVIDER (and its API key) to run with your "
            "connectors, or set QUOTE_DESK_DEMO=1 to run the demo on purpose (see .env.example)")


def check_database_password(settings: config.AppSettings) -> None:
    if settings.demo:
        return
    try:
        password = make_url(settings.database_url).password
    except Exception:
        return
    if password == DEFAULT_POSTGRES_PASSWORD:
        raise auth.StartupRefused('refusing to start outside demo mode with the default database password '
                                  '"quote_desk": set POSTGRES_PASSWORD (Compose) or change the password in '
                                  "QUOTE_DESK_DATABASE_URL")


def content_disposition(filename: str) -> str:
    """attachment; with an ASCII fallback name and the UTF-8 name per RFC 6266 / RFC 5987."""
    fallback = "".join(c if 32 <= ord(c) < 127 and c not in '"\\' else "_" for c in filename) or "attachment"
    return f"attachment; filename=\"{fallback}\"; filename*=UTF-8''{url_quote(filename, safe='')}"


def create_app(*, environ=None, provider=None, llm_settings: config.LLMSettings | None = None,
               extractor=None, email_sender: EmailSender | None = None,
               tms_recorder: TmsRecorder | None = None, connectors: ConnectorSet | None = None) -> FastAPI:
    """Build the app. Raises auth.StartupRefused for an unsafe configuration outside demo mode.

    provider / llm_settings: the extraction provider (default: QUOTE_DESK_LLM_* from the environment).
    connectors: the connector set (default: build_connectors on the environment; simulated in demo mode).
    email_sender / tms_recorder: override the connector set's outputs (used by the tests)."""
    env = os.environ if environ is None else environ
    settings = config.app_settings(environ)
    check_implicit_demo(env, settings)
    auth.check_startup(settings)
    check_database_password(settings)
    data_dir = settings.data_dir.resolve()
    if not settings.demo and (data_dir == config.DEMO_DIR.resolve() or config.DEMO_DIR.resolve() in data_dir.parents):
        raise auth.StartupRefused("refusing to start outside demo mode with QUOTE_DESK_DATA_DIR inside demo/: "
                                  "point it at your own data folder")
    config.use_data_dir(data_dir)

    engine = make_engine(settings.database_url)
    create_tables(engine)
    sessions = make_sessionmaker(engine)

    llm = llm_settings or config.llm_settings(environ)
    if extractor is None and (provider is not None or llm.provider):
        extractor = live_extractor(llm, provider)
    pipeline = Pipeline(sessions, extractor)
    if connectors is None:
        try:
            connectors = integrations.select_connectors(env, settings.demo)
        except integrations.ConnectorConfigError as e:
            raise auth.StartupRefused(str(e)) from e
    email_sender = email_sender or connectors.email_sender
    tms_recorder = tms_recorder or connectors.tms
    desk = Desk(email_sender, tms_recorder, settings.public_url, settings.demo)
    simulated = {"email": is_simulated(email_sender), "tms": is_simulated(tms_recorder),
                 "extraction": extractor is None, "mailbox": "microsoft_graph" not in connectors.webhooks}
    ignored = integrations.ignored_in_demo(env, settings.demo)
    if ignored:
        log.warning("demo mode: connector settings ignored, everything is simulated (%s)", ", ".join(ignored))

    # writable folder: the saved brand kit (and, outside demo mode, the rate sheets in the data folder)
    state_dir = (settings.state_dir or data_dir).resolve()
    kit_dir = state_dir / "brand"
    config.BRAND_SAVED_DIR = kit_dir
    sheets = pricing.rate_sheet_status()
    if not sheets["ok"]:
        log.warning("rate sheets: %s (the app runs; new requests cannot be priced until this is fixed)",
                    "; ".join(sheets["problems"]))

    graph_hook = connectors.webhooks.get("microsoft_graph")
    graph_reader = connectors.readers.get("microsoft_graph")
    jobs = InboundJobs(sessions, pipeline, connectors.readers,
                       mailbox=connectors.graph.mailbox if connectors.graph is not None else "",
                       on_stored={"microsoft_graph": graph_hook.mark_seen} if hasattr(graph_hook, "mark_seen") else {})

    def graph_catch_up() -> None:
        jobs.catch_up(graph_reader)
        jobs.run_due()

    plan = integrations.subscription_plan(connectors, settings.public_url, settings.public_url_set)
    keeper = None
    if plan.managed:
        keeper = integrations.GraphSubscriptionKeeper(
            sessions, connectors.graph, plan.notification_url,
            (env.get("GRAPH_WEBHOOK_CLIENT_STATE") or "").strip(), on_renewed=graph_catch_up)
    elif connectors.graph is not None:
        log.warning("Microsoft Graph subscription not managed: %s", plan.reason)
    run_jobs = bool(connectors.webhooks) and not settings.demo
    creds = auth.Credentials(settings)
    limiter = auth.RateLimiter()
    # Sessions carry a fingerprint of the password: changing QUOTE_DESK_ADMIN_PASSWORD ends every session.
    password_mark = hmac.new((settings.secret_key or "demo").encode("utf-8"), (creds.password or "").encode("utf-8"),
                             hashlib.sha256).hexdigest()[:24]

    seeded = pipeline.seed_demo() if settings.demo else 0

    @contextlib.asynccontextmanager
    async def lifespan(_app):
        tasks = []
        if keeper:  # its start-up renewal runs the inbox catch-up
            tasks.append(asyncio.create_task(keeper.run_forever()))
        if run_jobs:  # resumes unfinished inbound jobs, then keeps checking
            start_up = graph_catch_up if (graph_reader is not None and keeper is None) else None
            tasks.append(asyncio.create_task(jobs.run_forever(start_up=start_up)))
        try:
            yield
        finally:
            for task in tasks:
                task.cancel()
            for task in tasks:
                with contextlib.suppress(asyncio.CancelledError):
                    await task

    app = FastAPI(title="Quote desk", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
    app.state.settings, app.state.sessions, app.state.engine = settings, sessions, engine
    app.state.pipeline, app.state.desk, app.state.seeded = pipeline, desk, seeded
    app.state.connectors, app.state.graph_keeper, app.state.kit_dir = connectors, keeper, kit_dir
    app.state.inbound_jobs = jobs
    page_cache: OrderedDict[tuple, bytes] = OrderedDict()

    # --- middleware: login and CSRF on every non-public route, security headers everywhere ---------
    @app.middleware("http")
    async def guard(request: Request, call_next):
        path = request.url.path
        if not _is_public(path):
            user = request.session.get("user")
            if not user or user != creds.user or request.session.get("pw") != password_mark:
                if path.startswith("/api/") or request.method != "GET":
                    resp = JSONResponse({"detail": "login required"}, status_code=401)
                else:
                    resp = RedirectResponse("/login", status_code=303)
                return _secure(resp)
            if request.method in UNSAFE_METHODS and not auth.csrf_ok(request.session,
                                                                   request.headers.get("x-csrf-token")):
                return _secure(JSONResponse({"detail": "missing or wrong CSRF token"}, status_code=403))
            length = request.headers.get("content-length")
            if length and length.isdigit() and int(length) > MAX_INTAKE_BYTES:
                return _secure(JSONResponse({"detail": "request body too large"}, status_code=413))
        return _secure(await call_next(request))

    def _secure(resp: Response) -> Response:
        for k, v in SECURITY_HEADERS.items():
            resp.headers.setdefault(k, v)
        if request_is_private(resp):
            resp.headers.setdefault("Cache-Control", "no-store")
        return resp

    def request_is_private(resp: Response) -> bool:
        return resp.media_type != "image/png"

    app.add_middleware(SessionMiddleware, secret_key=settings.secret_key or secrets.token_urlsafe(32),
                       session_cookie="quote_desk_session", max_age=auth.SESSION_MAX_AGE, same_site="lax",
                       https_only=settings.cookie_secure)

    def audit(s, actor, action, request_id=None, **detail):
        s.add(AuditEntry(actor=actor, action=action, request_id=request_id, detail=detail))

    # --- public -------------------------------------------------------------------------------
    @app.get("/healthz")
    def healthz():
        try:
            with sessions() as s:
                s.execute(text("SELECT 1"))
        except Exception as e:
            return JSONResponse({"status": "error", "detail": type(e).__name__}, status_code=503)
        return {"status": "ok", "demo": settings.demo}

    def login_page(request: Request, error: str = "", username: str = "", status: int = 200) -> HTMLResponse:
        csrf = request.session.get("csrf") or auth.new_csrf()
        request.session["csrf"] = csrf
        esc = html_lib.escape
        hint = ('<div class="hint">Demo mode: sign in as <b>admin</b> with password <b>admin</b>. '
                "All data is synthetic.</div>" if creds.show_demo_default else "")
        page = render.brand_page((TEMPLATES / "login.html").read_text(encoding="utf-8"), {
            "__LOGIN_HINT__": hint, "__LOGIN_ERROR__": f'<div class="error">{esc(error)}</div>' if error else "",
            "__CSRF__": esc(csrf), "__USERNAME__": esc(username)}, logo_url=admin.LOGO_ROUTE, demo=settings.demo)
        return HTMLResponse(page, status_code=status)

    @app.get("/login")
    def login_form(request: Request):
        if request.session.get("user") == creds.user and request.session.get("pw") == password_mark:
            return RedirectResponse("/", status_code=303)
        return login_page(request)

    @app.post("/login")
    async def login(request: Request):
        form = await request.form()
        username = str(form.get("username") or "")[:200]
        password = str(form.get("password") or "")[:1000]
        if not auth.csrf_ok(request.session, form.get("csrf")):
            return login_page(request, "The form expired. Please sign in again.", username, 403)
        keys = (f"ip:{_client_ip(request)}", f"user:{username.casefold()}")
        wait = limiter.blocked(*keys)
        if wait:
            resp = login_page(request, f"Too many failed attempts. Try again in {int(wait) + 1} seconds.",
                              username, 429)
            resp.headers["Retry-After"] = str(int(wait) + 1)
            return resp
        ip = _client_ip(request)

        def check_and_audit() -> bool:  # database work in the thread pool, not on the event loop
            with sessions() as s:
                ok = creds.check(username, password)
                if ok:
                    limiter.reset(*keys)
                else:
                    limiter.failure(*keys)
                audit(s, creds.user if ok else (username or "?"), "login" if ok else "login_failed", ip=ip)
                s.commit()
                return ok

        if not await run_in_threadpool(check_and_audit):
            return login_page(request, "Wrong user or password.", username, 401)
        request.session.clear()
        request.session.update({"user": creds.user, "csrf": auth.new_csrf(), "pw": password_mark})
        return RedirectResponse("/", status_code=303)

    @app.post("/logout")
    def logout(request: Request):
        user = request.session.get("user")
        request.session.clear()
        with sessions() as s:
            audit(s, user, "logout")
            s.commit()
        return JSONResponse({"ok": True})

    # --- the desk page and its data ------------------------------------------------------------
    def desk_data(request: Request) -> dict:
        with sessions() as s:
            data = build_desk_data(s, desk, demo=settings.demo, user=request.session["user"],
                                   csrf=request.session["csrf"], simulated=simulated,
                                   extra_server={"rate_sheets": pricing.rate_sheet_status()})
        return data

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
            if desk.log(s, request_id):
                return JSONResponse({"detail": "a rep has already decided on this request"}, status_code=409)
        res = pipeline.reprocess(request_id, actor=request.session["user"])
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
            from .db import Decision
            draft = res.record["assessment"].get("draft") or {}
            s.add(Decision(request_id=request_id, action=REPRICED, by_user=user, price_eur=draft.get("price_eur"),
                           margin=draft.get("margin"), note=f"re-priced on {workflow.today().isoformat()}"))
            s.commit()
            return record_json(s, s.get(RequestRow, request_id))

    @app.post("/api/requests/{request_id}/actions")
    async def action(request: Request, request_id: str):
        try:
            payload = await request.json()
        except ValueError:
            return JSONResponse({"detail": "body must be JSON"}, status_code=400)
        if not isinstance(payload, dict):
            return JSONResponse({"detail": "body must be a JSON object"}, status_code=400)
        user = request.session["user"]

        def run():  # sending and the TMS call block: in the thread pool, never on the event loop
            with sessions() as s:
                try:
                    return desk.apply(s, request_id, payload, user)
                except ActionRefused as e:
                    s.rollback()
                    return JSONResponse({"detail": e.message}, status_code=e.status)

        return await run_in_threadpool(run)

    @app.post("/api/requests/{request_id}/tms-retry")
    def tms_retry(request: Request, request_id: str):
        with sessions() as s:
            try:
                return desk.retry_tms(s, request_id, request.session["user"])
            except ActionRefused as e:
                s.rollback()
                return JSONResponse({"detail": e.message}, status_code=e.status)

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
        if key not in page_cache:
            with sessions() as s:
                att = attachment(s, request_id, position)
                if att is None or not att.filename.lower().endswith(".pdf") or page < 1:
                    return JSONResponse({"detail": "page not found"}, status_code=404)
                from .pipeline import materialise
                try:
                    with materialise([att]) as paths:
                        png = render_page_png(paths[0], page, render.PAGE_IMAGE_WIDTH)
                except Exception:
                    return JSONResponse({"detail": "page not found"}, status_code=404)
            page_cache[key] = png
            while len(page_cache) > 64:
                page_cache.popitem(last=False)
        return Response(page_cache[key], media_type="image/png", headers={"Cache-Control": "private, max-age=3600"})

    @app.get("/api/audit")
    def audit_log(limit: int = 200, request_id: str | None = None):
        with sessions() as s:
            q = select(AuditEntry).order_by(AuditEntry.id.desc()).limit(max(1, min(limit, 2000)))
            if request_id:
                q = q.where(AuditEntry.request_id == request_id)
            return {"entries": [e.to_dict() for e in s.scalars(q)]}

    @app.get("/api/status")
    def status():
        with sessions() as s:
            counts = dict(s.execute(select(PipelineResult.bucket, func.count()).group_by(PipelineResult.bucket)).all())
        graph = {"managed": plan.managed, "reason": plan.reason or None}
        if keeper:
            graph.update(notification_url=plan.notification_url, last=keeper.status())
        return {"demo": settings.demo, "simulated": simulated, "buckets": counts,
                "email_sender": describe(email_sender), "tms_recorder": describe(tms_recorder),
                "connectors": {**connectors.describe(), "email": describe(email_sender), "tms": describe(tms_recorder)},
                "inputs": integrations.describe_inputs(connectors),
                "ignored_in_demo_mode": ignored,
                "graph_subscription": graph,
                "inbound_jobs": jobs.status(),
                "rate_sheets": pricing.rate_sheet_status()}

    # --- customer accept page (public, the token is the credential) --------------------------------
    def accept_page(quote: Quote, state: str, status: int = 200) -> HTMLResponse:
        esc = html_lib.escape
        T = quote_email.text_for(quote.language)
        if state == "accepted":
            action_html = f'<button disabled>{esc(T["accepted"])}</button>'
        elif state == "expired":
            action_html = f'<div class="note warn">{esc(T["expired"])}</div>'
        else:
            action_html = (f'<form method="post" action="/accept/{esc(quote.token)}">'
                           f'<button type="submit">{esc(T["accept"])}</button></form>')
        page = render.brand_page((TEMPLATES / "accept.html").read_text(encoding="utf-8"), {
            "__LANG__": esc(quote.language), "__QUOTE_LABEL__": esc(T["quote"]), "__QUOTE_REF__": esc(quote.quote_ref),
            "__PRICE__": esc(quote_email.eur0(quote.price_eur)),
            "__VALID__": esc(T["valid"].format(date=quote_email.fmt_date(quote.valid_until))),
            "__FACTS__": "".join(f"<div>{esc(k)}</div><div>{esc(v)}</div>" for k, v in quote.facts),
            "__ACTION__": action_html}, logo_url=admin.LOGO_ROUTE, demo=settings.demo)
        return HTMLResponse(page, status_code=status)

    def not_valid() -> HTMLResponse:
        return HTMLResponse("<!DOCTYPE html><title>Not found</title><p>This link is not valid.</p>", status_code=404)

    @app.get("/accept/{token}")
    def accept_view(token: str):
        with sessions() as s:
            quote = desk.find_quote(s, token)
            if quote is None:
                return not_valid()
            state = "accepted" if quote.acceptance else "expired" if desk.expired(quote) else "open"
            return accept_page(quote, state)

    @app.post("/accept/{token}")
    def accept(request: Request, token: str):
        with sessions() as s:
            quote = desk.find_quote(s, token)
            if quote is None:
                return not_valid()
            desk.accept(s, quote, _client_ip(request), request.headers.get("user-agent"))
        return RedirectResponse(f"/accept/{token}", status_code=303)

    webhooks.register(app, pipeline=pipeline, connectors=connectors, jobs=jobs)
    admin.register(app, settings=settings, sessions=sessions, kit_dir=kit_dir)

    log.info("quote desk started (demo=%s, seeded=%s, database=%s)", settings.demo, seeded,
             settings.database_url.split("@")[-1])
    return app
