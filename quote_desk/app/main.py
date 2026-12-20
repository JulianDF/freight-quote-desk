"""The quote desk server: the FastAPI app factory.

Run locally:   uvicorn quote_desk.app.main:create_app --factory --port 8000
In Docker:     docker compose up   (demo mode, Postgres; see docker-compose.yml)

create_app checks the configuration (startup.py, auth.check_startup), builds the pipeline, the desk and
the connectors, installs the middleware (security.py: body limit, sessions, login and CSRF guard,
security headers with a per-response CSP nonce) and registers the routes:
  routes_public.py  /healthz, /login, /logout, /accept/{token}
  routes_desk.py    the desk page and the /api/... routes
  webhooks.py       /webhooks/... (public, each checks its own secret)
  admin.py          the Branding and Rate sheets screens, /brand/logo/{slot} (public)
Everything not public needs a logged-in session; state-changing requests also need the session's CSRF
token (X-CSRF-Token header).

Connectors: at start-up `build_connectors(environment)` picks the real connectors that are configured
and simulated ones for the rest; in demo mode everything is simulated (quote_desk/app/integrations.py).
"""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import hmac
import logging
import os
import secrets

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response
from starlette.concurrency import run_in_threadpool
from starlette.middleware.sessions import SessionMiddleware

from quote_desk import config, pricing
from quote_desk.connectors import ConnectorSet

from . import accounts, admin, auth, integrations, routes_desk, routes_public, routes_users, webhooks
from .context import AppContext
from .db import create_tables, make_engine, make_sessionmaker
from .inbound import InboundJobs
from .pipeline import Pipeline, live_extractor
from .ports import EmailSender, TmsRecorder, is_simulated
from .security import UNSAFE_METHODS, BodyLimit, BodyTooLarge, Guard, is_admin_path, is_public, too_large
from .startup import (
    COMPOSE_DATABASE_URL,  # noqa: F401  (kept importable from here: the tests read it)
    check_database_password,
    check_demo_database,
    check_implicit_demo,
)
from .workflow import Desk

log = logging.getLogger("quote_desk.app")
MAX_INTAKE_BYTES = 40 * 1024 * 1024  # largest request body any route reads (BodyLimit)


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

    if not settings.demo and not settings.cookie_secure:
        log.warning("QUOTE_DESK_COOKIE_SECURE=0 outside demo mode: the session cookie is also sent over plain "
                    "http://. Use this for a local test only, never on a server")

    engine = make_engine(settings.database_url)
    create_tables(engine)
    sessions = make_sessionmaker(engine)
    purged = check_demo_database(sessions, settings)

    llm = llm_settings or config.llm_settings(environ)
    if extractor is None and (provider is not None or llm.provider):
        extractor = live_extractor(llm, provider)
    pipeline = Pipeline(sessions, extractor)
    if connectors is None:
        try:
            # Outside demo mode a simulated email sender or TMS must be chosen explicitly (EMAIL_SENDER=simulated,
            # TMS_PROVIDER=simulated), unless the caller supplies its own outputs (the tests).
            connectors = integrations.select_connectors(
                env, settings.demo, require_explicit_simulation=(email_sender is None and tms_recorder is None))
        except integrations.ConnectorConfigError as e:
            raise auth.StartupRefused(str(e)) from e
    email_sender = email_sender or connectors.email_sender
    tms_recorder = tms_recorder or connectors.tms
    desk = Desk(email_sender, tms_recorder, settings.public_url, settings.demo, admin_user=settings.admin_user)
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
        prune_jobs()

    def prune_jobs() -> None:
        try:
            jobs.prune_done()
        except Exception as e:  # housekeeping only: never stops the catch-up or the start-up
            log.warning("inbound jobs: pruning old done jobs failed: %s: %s", type(e).__name__, str(e)[:300])

    def recover() -> None:
        """Start-up: requests stored without a result (the process died mid-pipeline) are run again."""
        try:
            pipeline.recover_stale()
        except Exception as e:
            log.warning("start-up recovery of unfinished requests failed: %s: %s", type(e).__name__, str(e)[:300])

    plan = integrations.subscription_plan(connectors, settings.public_url, settings.public_url_set)
    keeper = None

    def known_subscription() -> str | None:
        """The managed subscription's id from the database; the webhook then refuses other ids."""
        sub_id = (keeper.status() or {}).get("subscription_id") if keeper is not None else None
        if sub_id and hasattr(graph_hook, "expect_subscription"):
            graph_hook.expect_subscription(sub_id)
        return sub_id

    def after_renewal() -> None:
        known_subscription()
        graph_catch_up()

    if plan.managed:
        keeper = integrations.GraphSubscriptionKeeper(
            sessions, connectors.graph, plan.notification_url,
            (env.get("GRAPH_WEBHOOK_CLIENT_STATE") or "").strip(), on_renewed=after_renewal,
            on_checked=known_subscription)
    elif connectors.graph is not None:
        log.warning("Microsoft Graph subscription not managed: %s", plan.reason)
    run_jobs = bool(connectors.webhooks) and not settings.demo
    creds = auth.Credentials(settings)
    limiter = auth.RateLimiter(limits={"ip:": auth.MAX_FAILURES_PER_IP})
    # Without QUOTE_DESK_SECRET_KEY (demo mode only) sessions are signed with a random key per process.
    session_key = settings.secret_key or secrets.token_urlsafe(32)
    # Sessions carry a fingerprint of the password: changing QUOTE_DESK_ADMIN_PASSWORD ends every session.
    password_mark = hmac.new(session_key.encode("utf-8"), (creds.password or "").encode("utf-8"),
                             hashlib.sha256).hexdigest()[:24]

    seeded = pipeline.seed_demo() if settings.demo else 0

    @contextlib.asynccontextmanager
    async def lifespan(_app):
        tasks = []
        # Requests left without a result by a crash are run again, and old done jobs pruned, before the
        # inbound jobs start (in the background: the app serves meanwhile).
        recovered = asyncio.create_task(asyncio.to_thread(lambda: (recover(), prune_jobs())))
        tasks.append(recovered)
        if keeper:  # its start-up renewal runs the inbox catch-up (and with it the inbound jobs)
            async def upkeep() -> None:
                await asyncio.shield(recovered)
                await keeper.run_forever()
            tasks.append(asyncio.create_task(upkeep()))
        if run_jobs:  # resumes unfinished inbound jobs, then keeps checking
            start_up = graph_catch_up if (graph_reader is not None and keeper is None) else None

            async def inbound() -> None:
                await asyncio.shield(recovered)
                await jobs.run_forever(start_up=start_up)
            tasks.append(asyncio.create_task(inbound()))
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
    app.state.inbound_jobs, app.state.demo_purged, app.state.login_limiter = jobs, purged, limiter
    ctx = AppContext(settings=settings, sessions=sessions, pipeline=pipeline, desk=desk, connectors=connectors,
                     email_sender=email_sender, tms_recorder=tms_recorder, jobs=jobs, creds=creds, limiter=limiter,
                     password_mark=password_mark, simulated=simulated, ignored=ignored, plan=plan, keeper=keeper,
                     accounts=accounts.Accounts(sessions, settings.admin_user))

    app.state.accounts = ctx.accounts

    async def refuse(request: Request) -> Response | None:
        """Login, role and CSRF on every non-public route: the response that refuses the request, or None.
        On success the signed-in account is left in request.state.principal for the routes."""
        path = request.url.path
        if is_public(path):
            return None
        if not request.session.get("user"):
            principal = None
        elif request.session.get("uid") is None:
            principal = ctx.principal(request.session)  # the environment admin: no database access
        else:
            principal = await run_in_threadpool(ctx.principal, request.session)  # a stored user: one lookup
        if principal is None:
            if path.startswith("/api/") or request.method != "GET":
                return JSONResponse({"detail": "login required"}, status_code=401)
            return RedirectResponse("/login", status_code=303)
        request.state.principal = principal
        if is_admin_path(path) and not principal.is_admin:
            return JSONResponse({"detail": "this needs the admin account"}, status_code=403)
        if request.method in UNSAFE_METHODS and not auth.csrf_ok(request.session, request.headers.get("x-csrf-token")):
            return JSONResponse({"detail": "missing or wrong CSRF token"}, status_code=403)
        return None

    # inner to outer: Guard (login, CSRF, security headers), sessions, then the body limit outermost, so
    # every route, public ones included, reads at most MAX_INTAKE_BYTES of body, chunked or not
    app.add_middleware(Guard, refuse=refuse, hsts=settings.cookie_secure)
    app.add_middleware(SessionMiddleware, secret_key=session_key,
                       session_cookie="quote_desk_session", max_age=auth.SESSION_MAX_AGE, same_site="lax",
                       https_only=settings.cookie_secure)
    app.add_middleware(BodyLimit, limit=MAX_INTAKE_BYTES)
    app.add_exception_handler(BodyTooLarge, lambda _request, _exc: too_large())

    routes_public.register(app, ctx)
    routes_desk.register(app, ctx)
    webhooks.register(app, pipeline=pipeline, connectors=connectors, jobs=jobs, env=env,
                      subscription_id=known_subscription if keeper is not None else None)
    routes_users.register(app, ctx)
    admin.register(app, settings=settings, sessions=sessions, kit_dir=kit_dir)

    log.info("quote desk started (demo=%s, seeded=%s, database=%s)", settings.demo, seeded,
             settings.database_url.split("@")[-1])
    return app
