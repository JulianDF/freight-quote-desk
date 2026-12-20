"""The Users screen and its API (admin only: security.is_admin_path refuses every other role before these
routes run, and each route checks the role again).

    GET    /admin/users                  the screen
    GET    /api/users                    the accounts (never a password or hash)
    POST   /api/users                    {username, password, role}  role: senior | rep
    PATCH  /api/users/{id}               {role}
    POST   /api/users/{id}/password      {password}: reset; ends the user's sessions
    POST   /api/users/{id}/active        {active: true | false}: deactivating ends the user's sessions
    DELETE /api/users/{id}
The environment admin is not listed and cannot be changed here. Every change is written to the audit log.
"""
from __future__ import annotations

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse
from starlette.concurrency import run_in_threadpool

from . import admin
from .accounts import AccountError
from .context import AppContext

MAX_BODY_KEYS = 8


def register(app: FastAPI, ctx: AppContext) -> None:
    accts, settings = ctx.accounts, ctx.settings
    page = admin._Admin(settings, ctx.sessions, app.state.kit_dir)  # for its page() helper only

    def refuse_non_admin(request: Request) -> JSONResponse | None:
        principal = getattr(request.state, "principal", None)
        if principal is None or not principal.is_admin:
            return JSONResponse({"detail": "this needs the admin account"}, status_code=403)
        return None

    async def body_of(request: Request):
        try:
            data = await request.json()
        except ValueError:
            return None, JSONResponse({"detail": "body must be JSON"}, status_code=400)
        if not isinstance(data, dict) or len(data) > MAX_BODY_KEYS:
            return None, JSONResponse({"detail": "body must be a JSON object"}, status_code=400)
        return data, None

    def failure(e: AccountError) -> JSONResponse:
        return JSONResponse({"detail": e.message}, status_code=e.status)

    @app.get("/admin/users")
    def users_page(request: Request) -> HTMLResponse:
        return refuse_non_admin(request) or page.page("admin_users.html", request, "Users")

    @app.get("/api/users")
    async def users_list(request: Request):
        if (r := refuse_non_admin(request)) is not None:
            return r
        return {"users": await run_in_threadpool(accts.list), "admin": settings.admin_user}

    @app.post("/api/users", status_code=201)
    async def users_create(request: Request):
        if (r := refuse_non_admin(request)) is not None:
            return r
        data, error = await body_of(request)
        if error:
            return error
        try:
            return await run_in_threadpool(accts.create, request.session["user"], data.get("username"),
                                           data.get("password"), data.get("role"))
        except AccountError as e:
            return failure(e)

    @app.patch("/api/users/{user_id}")
    async def users_role(request: Request, user_id: int):
        if (r := refuse_non_admin(request)) is not None:
            return r
        data, error = await body_of(request)
        if error:
            return error
        try:
            return await run_in_threadpool(accts.set_role, request.session["user"], user_id, data.get("role"))
        except AccountError as e:
            return failure(e)

    @app.post("/api/users/{user_id}/password")
    async def users_password(request: Request, user_id: int):
        if (r := refuse_non_admin(request)) is not None:
            return r
        data, error = await body_of(request)
        if error:
            return error
        try:
            return await run_in_threadpool(accts.reset_password, request.session["user"], user_id,
                                           data.get("password"))
        except AccountError as e:
            return failure(e)

    @app.post("/api/users/{user_id}/active")
    async def users_active(request: Request, user_id: int):
        if (r := refuse_non_admin(request)) is not None:
            return r
        data, error = await body_of(request)
        if error:
            return error
        try:
            return await run_in_threadpool(accts.set_active, request.session["user"], user_id, data.get("active"))
        except AccountError as e:
            return failure(e)

    @app.delete("/api/users/{user_id}")
    async def users_delete(request: Request, user_id: int):
        if (r := refuse_non_admin(request)) is not None:
            return r
        try:
            await run_in_threadpool(accts.delete, request.session["user"], user_id)
        except AccountError as e:
            return failure(e)
        return {"ok": True}
