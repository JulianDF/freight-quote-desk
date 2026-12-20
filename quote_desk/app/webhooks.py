"""Public inbound webhook routes under /webhooks/ (no session, no CSRF: each verifies its own secret).

POST /webhooks/microsoft-graph   Microsoft Graph change notifications for the shared mailbox.
    Validation handshake (?validationToken=...) is echoed as text/plain. Notifications must carry the
    configured clientState. One inbound job per message is stored before the answer (202); fetching
    the message and running the pipeline happen from that job (quote_desk/app/inbound.py), with
    retries, so a failed fetch or a restart does not lose the message. A message id already stored or
    queued is skipped.
POST /webhooks/web-form          The website's quote form, signed with WEBFORM_WEBHOOK_SECRET
    (HMAC over timestamp and raw body, replay window). The submission is stored as an inbound job
    before the answer (202); the pipeline runs from that job. A submission id already stored or queued
    answers 200 with status "duplicate".

Both refuse every request with 503 when their secret is not configured (always in demo mode), and
both limit the body size while reading it. The web form route checks the signature headers (present,
well-formed, inside the replay window) before it reads any of the body. Each route also limits the
requests per minute and the requests in flight per client address (429); behind a reverse proxy the
address seen is the proxy's, so the limits then apply to everyone together (set them with care).
"""
from __future__ import annotations

import logging
import os
import threading
import time
from collections import defaultdict, deque

from fastapi import BackgroundTasks, FastAPI, Request
from fastapi.responses import JSONResponse, Response
from starlette.concurrency import run_in_threadpool

from quote_desk.connectors import ConnectorError

from .integrations import GRAPH_ROUTE, WEB_FORM_ROUTE

log = logging.getLogger("quote_desk.webhooks")

GRAPH_MAX_BODY = 1024 * 1024  # notification batches are small
# One form post: at most 10 attachments of 10 MB (base64 adds a third), but a normal request is far
# smaller; WEBFORM_MAX_BODY_BYTES raises or lowers the limit.
WEB_FORM_MAX_BODY = 16 * 1024 * 1024
MAX_VALIDATION_TOKEN = 4096
GRAPH_PER_MINUTE, GRAPH_CONCURRENT = 600, 16  # Microsoft delivers from a few addresses, in bursts
FORM_PER_MINUTE, FORM_CONCURRENT = 120, 4
MAX_TRACKED_CLIENTS = 4096


class RequestGuard:
    """In-process limit per client key: requests in the last minute and requests in flight. Not shared
    between worker processes (each has its own budget); it blunts a flood from one address, it is not
    a substitute for a rate limit at the reverse proxy."""

    def __init__(self, per_minute: int, concurrent: int, *, clock=time.monotonic) -> None:
        self.per_minute, self.concurrent, self._clock = per_minute, concurrent, clock
        self._hits: dict[str, deque] = defaultdict(deque)
        self._inflight: dict[str, int] = defaultdict(int)
        self._lock = threading.Lock()

    def enter(self, key: str) -> bool:
        now = self._clock()
        with self._lock:
            if len(self._hits) > MAX_TRACKED_CLIENTS:
                for k in [k for k, q in self._hits.items() if not q or now - q[-1] > 60]:
                    self._hits.pop(k, None)
                    if not self._inflight.get(k):
                        self._inflight.pop(k, None)
            hits = self._hits[key]
            while hits and now - hits[0] > 60:
                hits.popleft()
            if len(hits) >= self.per_minute or self._inflight[key] >= self.concurrent:
                return False
            hits.append(now)
            self._inflight[key] += 1
            return True

    def leave(self, key: str) -> None:
        with self._lock:
            if self._inflight.get(key):
                self._inflight[key] -= 1


def _client(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def too_many() -> JSONResponse:
    return JSONResponse({"detail": "too many requests"}, status_code=429, headers={"Retry-After": "30"})


def web_form_body_limit(env=None) -> int:
    """WEBFORM_MAX_BODY_BYTES from the app's environment (create_app's `environ`), else the default."""
    raw = ((os.environ if env is None else env).get("WEBFORM_MAX_BODY_BYTES") or "").strip()
    if raw:
        if raw.isdigit() and int(raw) > 0:
            return int(raw)
        log.warning("WEBFORM_MAX_BODY_BYTES is not a positive whole number; using %d", WEB_FORM_MAX_BODY)
    return WEB_FORM_MAX_BODY


async def read_limited(request: Request, limit: int) -> bytes | None:
    """The raw body, or None when it is larger than `limit` (checked on Content-Length and while
    reading, so a chunked upload cannot get past it). Later calls to request.form()/json() reuse it."""
    length = request.headers.get("content-length")
    if length is not None and (not length.strip().isdigit() or int(length) > limit):
        return None
    size, chunks = 0, []
    async for chunk in request.stream():
        size += len(chunk)
        if size > limit:
            return None
        chunks.append(chunk)
    body = b"".join(chunks)
    request._body = body  # Starlette serves request.form() / json() from this
    return body


def too_large() -> JSONResponse:
    return JSONResponse({"detail": "request body too large"}, status_code=413)


def register(app: FastAPI, *, pipeline, connectors, jobs, env=None, subscription_id=None) -> None:
    """`subscription_id`: a callable returning the id of the Graph subscription this deployment manages (read
    from the database, so every process sees a renewal or re-creation by another one), or None when the
    subscription is not managed by the app. Notifications for any other subscription id are refused."""
    graph_hook = connectors.webhooks.get("microsoft_graph")
    form_hook = connectors.webhooks.get("web_form")
    form_reader = connectors.readers.get("web_form")
    graph_guard = RequestGuard(GRAPH_PER_MINUTE, GRAPH_CONCURRENT)
    form_guard = RequestGuard(FORM_PER_MINUTE, FORM_CONCURRENT)
    form_limit = web_form_body_limit(env)

    @app.post(GRAPH_ROUTE)
    async def graph_notifications(request: Request, background: BackgroundTasks):
        key = _client(request)
        if not graph_guard.enter(key):
            return too_many()
        try:
            return await _graph(request, background)
        finally:
            graph_guard.leave(key)

    @app.post(WEB_FORM_ROUTE)
    async def web_form(request: Request, background: BackgroundTasks):
        key = _client(request)
        if not form_guard.enter(key):
            return too_many()
        try:
            return await _web_form(request, background)
        finally:
            form_guard.leave(key)

    async def _graph(request: Request, background: BackgroundTasks):
        if graph_hook is None:
            return JSONResponse({"detail": "the Microsoft Graph input is not configured"}, status_code=503)
        body = await read_limited(request, GRAPH_MAX_BODY)
        if body is None:
            return too_large()
        query = dict(request.query_params)
        if len(query.get("validationToken") or "") > MAX_VALIDATION_TOKEN:
            return JSONResponse({"detail": "validation token too long"}, status_code=400)
        result = graph_hook.verify(dict(request.headers), body, query)
        if not result.ok and result.reason == "unknown subscriptionId" and subscription_id is not None:
            # another process may have re-created the subscription since this one learnt its id
            current = await run_in_threadpool(subscription_id)
            if current:
                graph_hook.expect_subscription(current)
                result = graph_hook.verify(dict(request.headers), body, query)
        if not result.ok:
            log.warning("Microsoft Graph notification refused: %s", result.reason)
            return JSONResponse({"detail": result.reason}, status_code=result.status)
        if result.handshake:
            return Response(result.response_body or "", status_code=result.status,
                            media_type=result.response_content_type)
        refs = graph_hook.parse(dict(request.headers), body)
        if refs:
            # stored before the 202: Graph does not redeliver an acknowledged notification
            await run_in_threadpool(jobs.enqueue_all, refs)
            background.add_task(jobs.run_due)
        return Response(status_code=202)

    async def _web_form(request: Request, background: BackgroundTasks):
        if form_hook is None:
            return JSONResponse({"detail": "the web form input is not configured"}, status_code=503)
        precheck = getattr(form_hook, "precheck", None)
        if precheck is not None:  # headers first: nothing is read for a request that cannot be valid
            early = precheck(dict(request.headers))
            if not early.ok:
                log.warning("web form submission refused before reading the body: %s", early.reason)
                return JSONResponse({"detail": early.reason}, status_code=early.status)
        body = await read_limited(request, form_limit)
        if body is None:
            return too_large()
        result = form_hook.verify(dict(request.headers), body)
        if not result.ok:
            log.warning("web form submission refused: %s", result.reason)
            return JSONResponse({"detail": result.reason}, status_code=result.status)
        ref = form_hook.parse(dict(request.headers), body)[0]
        if await run_in_threadpool(pipeline.exists, ref.source, ref.external_id):
            return JSONResponse({"status": "duplicate", "id": ref.external_id}, status_code=200)
        try:
            await run_in_threadpool(form_reader.fetch, ref)  # bad attachments are refused now, not later
        except ConnectorError as e:
            return JSONResponse({"detail": str(e)}, status_code=400)
        if not await run_in_threadpool(jobs.enqueue, ref):
            return JSONResponse({"status": "duplicate", "id": ref.external_id}, status_code=200)
        background.add_task(jobs.run_due)
        return JSONResponse({"status": "accepted", "id": ref.external_id}, status_code=202)
