"""Public routes: health check, login and logout, and the customer's accept page (the token in the
link is the credential). The webhooks and the brand logo route are public too (webhooks.py, admin.py)."""
from __future__ import annotations

import html as html_lib
import logging
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from sqlalchemy import text
from starlette.concurrency import run_in_threadpool

from quote_desk import render

from . import accounts, admin, auth, quote_email
from .context import AppContext, audit
from .db import Quote
from .security import audit_name, client_ip

log = logging.getLogger("quote_desk.app")
TEMPLATES = Path(__file__).resolve().parent / "templates"


def register(app: FastAPI, ctx: AppContext) -> None:
    settings, sessions, creds, limiter, desk = ctx.settings, ctx.sessions, ctx.creds, ctx.limiter, ctx.desk

    @app.get("/healthz")
    def healthz():
        """Says only whether the database answers (no mode, no error detail)."""
        try:
            with sessions() as s:
                s.execute(text("SELECT 1"))
        except Exception:
            log.exception("health check: the database does not answer")
            return JSONResponse({"status": "error"}, status_code=503)
        return {"status": "ok"}

    # --- login and logout -------------------------------------------------------------------------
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
        if ctx.signed_in(request.session):
            return RedirectResponse("/", status_code=303)
        return login_page(request)

    @app.post("/login")
    async def login(request: Request):
        form = await request.form()
        username = str(form.get("username") or "")[:200]
        password = str(form.get("password") or "")[:1000]
        if not auth.csrf_ok(request.session, form.get("csrf")):
            return login_page(request, "The form expired. Please sign in again.", username, 403)
        ip = client_ip(request)
        is_admin = username.casefold() == creds.user.casefold()

        # keys: the address, and the address with the typed name; no key depends on whether the name is an account
        keys = auth.login_keys(ip, username)
        pair_key = keys[1]
        wait = limiter.reserve(*keys)  # counts this attempt before the password is checked
        if wait:
            resp = login_page(request, f"Too many failed attempts. Try again in {int(wait) + 1} seconds.",
                              username, 429)
            resp.headers["Retry-After"] = str(int(wait) + 1)
            return resp

        def check_and_audit() -> dict | None:  # database and password work in the thread pool
            with sessions() as s:
                session_data, actor, detail = None, audit_name(username), {"ip": ip}
                if is_admin:
                    ok = creds.check(username, password)
                    accounts.burn_time(password)  # the three kinds of name cost about the same
                    actor = creds.user
                    if ok:
                        session_data = {"user": creds.user, "pw": ctx.password_mark}
                else:
                    row = accounts.find_by_name(s, username)
                    if row is None:
                        accounts.burn_time(password)
                    else:
                        actor = row.username
                        ok = accounts.verify_password(password, row.password_hash)
                        if ok and not row.active:
                            detail["reason"] = "deactivated"
                        elif ok:
                            session_data = {"user": row.username, "uid": row.id, "tv": row.token_version}
                if session_data is not None:
                    limiter.reset(pair_key)
                    limiter.forgive(keys[0])  # a success does not count against the address
                audit(s, actor, "login" if session_data is not None else "login_failed", **detail)
                s.commit()
                return session_data

        session_data = await run_in_threadpool(check_and_audit)
        if session_data is None:
            return login_page(request, "Wrong user or password.", username, 401)
        request.session.clear()
        request.session.update({**session_data, "csrf": auth.new_csrf()})
        return RedirectResponse("/", status_code=303)

    @app.post("/logout")
    def logout(request: Request):
        user = request.session.get("user")
        request.session.clear()
        with sessions() as s:
            audit(s, user, "logout")
            s.commit()
        return JSONResponse({"ok": True})

    # --- customer accept page ------------------------------------------------------------------------
    def accept_page(quote: Quote, token: str, state: str, status: int = 200) -> HTMLResponse:
        esc = html_lib.escape
        T = quote_email.text_for(quote.language)
        if state == "accepted":
            action_html = f'<button disabled>{esc(T["accepted"])}</button>'
        elif state == "expired":
            action_html = f'<div class="note warn">{esc(T["expired"])}</div>'
        else:  # the form posts back to the link the customer opened
            action_html = (f'<form method="post" action="/accept/{esc(token)}">'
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
            return accept_page(quote, token, state)

    @app.post("/accept/{token}")
    def accept(request: Request, token: str):
        with sessions() as s:
            quote = desk.find_quote(s, token)
            if quote is None:
                return not_valid()
            desk.accept(s, quote, client_ip(request), request.headers.get("user-agent"))
        return RedirectResponse(f"/accept/{token}", status_code=303)
