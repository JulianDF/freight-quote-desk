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
both limit the body size while reading it.
"""
from __future__ import annotations

import logging

from fastapi import BackgroundTasks, FastAPI, Request
from fastapi.responses import JSONResponse, Response
from starlette.concurrency import run_in_threadpool

from quote_desk.connectors import ConnectorError

from .integrations import GRAPH_ROUTE, WEB_FORM_ROUTE

log = logging.getLogger("quote_desk.webhooks")

GRAPH_MAX_BODY = 1024 * 1024  # notification batches are small
WEB_FORM_MAX_BODY = 25 * 1024 * 1024  # JSON with base64 attachments
MAX_VALIDATION_TOKEN = 4096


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


def register(app: FastAPI, *, pipeline, connectors, jobs) -> None:
    graph_hook = connectors.webhooks.get("microsoft_graph")
    form_hook = connectors.webhooks.get("web_form")
    form_reader = connectors.readers.get("web_form")

    @app.post(GRAPH_ROUTE)
    async def graph_notifications(request: Request, background: BackgroundTasks):
        if graph_hook is None:
            return JSONResponse({"detail": "the Microsoft Graph input is not configured"}, status_code=503)
        body = await read_limited(request, GRAPH_MAX_BODY)
        if body is None:
            return too_large()
        query = dict(request.query_params)
        if len(query.get("validationToken") or "") > MAX_VALIDATION_TOKEN:
            return JSONResponse({"detail": "validation token too long"}, status_code=400)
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

    @app.post(WEB_FORM_ROUTE)
    async def web_form(request: Request, background: BackgroundTasks):
        if form_hook is None:
            return JSONResponse({"detail": "the web form input is not configured"}, status_code=503)
        body = await read_limited(request, WEB_FORM_MAX_BODY)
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
