"""HTTP hardening shared by every route: security headers with a per-response CSP nonce, the login and
CSRF guard, and the request body limit (ASGI middleware, installed by main.create_app)."""
from __future__ import annotations

import hashlib
import inspect
import secrets

from fastapi import Request
from fastapi.responses import JSONResponse
from starlette.datastructures import MutableHeaders

from quote_desk import render

from . import admin

PUBLIC_PREFIXES = ("/accept/", "/webhooks/", admin.LOGO_ROUTE + "/")
PUBLIC_PATHS = {"/login", "/healthz", "/favicon.ico"}
UNSAFE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}
# Administration: only the admin account (the environment admin) may use these, every method. The check is
# made in main.create_app's refuse(), before any route runs.
ADMIN_PATHS = ("/admin", "/api/brand", "/api/rate-sheets", "/api/users")
# Audit entries every role may read: desk work on requests and quotes. Anything else (accounts, logins and
# failed logins with addresses, branding, rate sheet imports, demo set-up, and any action added later) is
# admin-only until its name is listed here: default deny.
DESK_AUDIT_PREFIXES = ("decision:", "email_", "request_", "replies_merged", "tms_", "quote_accepted")
SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",  # accept links carry a token: never leak it in a Referer header
}  # plus a Content-Security-Policy with a per-response script nonce: security_headers()
HSTS = "max-age=31536000"


def security_headers(nonce: str, hsts: bool = False) -> dict[str, str]:
    """The headers every response gets. Scripts run only with this response's nonce (no 'unsafe-inline';
    the templates' <script> elements get it from render.with_script_nonce). Inline style attributes are
    still allowed. HSTS when the session cookie is HTTPS-only (outside demo mode, by default)."""
    headers = {**SECURITY_HEADERS, "Content-Security-Policy": (
        "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; "
        f"script-src 'self' 'nonce-{nonce}'; connect-src 'self'; form-action 'self'; "
        "frame-ancestors 'none'; base-uri 'none'; object-src 'none'")}
    if hsts:
        headers["Strict-Transport-Security"] = HSTS
    return headers


def is_public(path: str) -> bool:
    return path in PUBLIC_PATHS or path.startswith(PUBLIC_PREFIXES)


def is_admin_path(path: str) -> bool:
    return any(path == p or path.startswith(p + "/") for p in ADMIN_PATHS)


def client_ip(request: Request) -> str:
    """The peer address; behind a reverse proxy uvicorn's --proxy-headers puts the client's address here
    when the proxy is listed in FORWARDED_ALLOW_IPS (see .env.example)."""
    return request.client.host if request.client else "unknown"


def audit_name(username: str) -> str:
    """How a failed login with an unknown user name is written to the audit log: people sometimes type
    their password into the user field, so only a short fingerprint is kept, never the text itself."""
    if not username:
        return "?"
    return "unknown user #" + hashlib.sha256(username.encode("utf-8")).hexdigest()[:10]


class Guard:
    """ASGI middleware: refuses what `refuse(request)` refuses (login, role, CSRF; a function or a coroutine
    function), and gives every response the
    security headers with a fresh CSP nonce, which it also puts in render.CSP_NONCE for the templates.
    Cache-Control: no-store on everything but PNG images, unless the route set its own.
    Plain ASGI rather than @app.middleware("http"), so the nonce context variable reaches the routes and
    an error while a body is read is not wrapped in a task group."""

    def __init__(self, app, refuse, hsts: bool):
        self.app, self.refuse, self.hsts = app, refuse, hsts

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        nonce = secrets.token_urlsafe(18)
        headers = security_headers(nonce, hsts=self.hsts)
        token = render.CSP_NONCE.set(nonce)

        async def send_secure(message):
            if message["type"] == "http.response.start":
                h = MutableHeaders(scope=message)
                for k, v in headers.items():
                    if k not in h:
                        h[k] = v
                if not h.get("content-type", "").startswith("image/png") and "cache-control" not in h:
                    h["Cache-Control"] = "no-store"
            await send(message)

        try:
            refused = self.refuse(Request(scope, receive))
            if inspect.isawaitable(refused):
                refused = await refused
            if refused is not None:
                await refused(scope, receive, send_secure)
            else:
                await self.app(scope, receive, send_secure)
        finally:
            render.CSP_NONCE.reset(token)


class BodyTooLarge(Exception):
    """A request body went past BodyLimit's limit while it was read."""


def too_large() -> JSONResponse:
    return JSONResponse({"detail": "request body too large"}, status_code=413,
                        headers={"Connection": "close", "X-Content-Type-Options": "nosniff"})


class BodyLimit:
    """ASGI middleware: refuses a body larger than `limit` bytes, whether it is announced in Content-Length
    (413 before the app runs) or streamed in chunks (BodyTooLarge raised from receive(), and the response
    replaced by a 413 whatever the route made of it), so no route reads more than `limit` bytes."""

    def __init__(self, app, limit: int):
        self.app, self.limit = app, limit

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        for name, value in scope.get("headers") or []:
            if name == b"content-length":
                announced = value.decode("latin-1").strip()
                if not announced.isdigit() or int(announced) > self.limit:
                    return await too_large()(scope, receive, send)
        received, over, replaced = 0, False, False

        async def limited_receive():
            nonlocal received, over
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > self.limit:
                    over = True
                    raise BodyTooLarge()
            return message

        async def guarded_send(message):
            # FastAPI turns an error while it reads a body into a 400: once the limit was hit, the client
            # gets the 413 whatever the route made of the exception.
            nonlocal replaced
            if over and message["type"] == "http.response.start" and not replaced:
                replaced = True
                await too_large()(scope, receive, send)
                return
            if replaced:
                return
            await send(message)

        await self.app(scope, limited_receive, guarded_send)
