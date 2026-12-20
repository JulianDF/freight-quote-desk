"""Admin screens: Branding and Rate sheets (same login as the desk; POSTs need the CSRF header).

Branding (GET /admin/branding):
    GET  /api/brand            the kit in use: text fields, palette, which logos exist, limits
    POST /api/brand            multipart: `fields` (JSON: text fields, signoff, colors), optional files
                               `logo_light` / `logo_dark`, optional `remove_light` / `remove_dark` = 1
    POST /api/brand/reset      back to the default kit (no logos)
    GET  /brand/logo/{slot}    public: the light or dark logo (slot name only, never a file name)
All validation and saving is quote_desk.brand_upload's. The kit is written to <writable folder>/brand
and the brand loader picks it up at once (desk, login and accept pages), without a restart.

Rate sheets (GET /admin/rate-sheets):
    GET  /api/rate-sheets          the files the engine finds, problems, last import, whether import is on
    POST /api/rate-sheets/check    multipart `workbook`: the validation report, nothing written
    POST /api/rate-sheets/import   multipart `workbook`: validate and import into the active rate sheet
                                   folder (replacing files of the same types); refused in demo mode
"""
from __future__ import annotations

import html as html_lib
import json
import logging
import re
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response
from starlette.concurrency import run_in_threadpool

from quote_desk import brand, brand_upload, config, pricing, render
from quote_desk import rate_sheet_import as rsi

from .db import AuditEntry
from .webhooks import read_limited, too_large

log = logging.getLogger(__name__)
TEMPLATES = Path(__file__).resolve().parent / "templates"
LOGO_ROUTE = "/brand/logo"
LOGO_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; sandbox",
    "Cache-Control": "public, max-age=300",
    "Cross-Origin-Resource-Policy": "same-origin",
}
# Request-level limits, checked before the form is parsed: two logos at the brand_upload limit plus
# the fields; one workbook at the importer's limit plus the multipart overhead.
BRAND_MAX_BODY = 2 * brand_upload.MAX_LOGO_BYTES + 64 * 1024
RATE_SHEET_MAX_BODY = rsi.DEFAULT_MAX_BYTES + 64 * 1024
_SAFE_NAME = re.compile(r"[^A-Za-z0-9 ._()-]+")


def _workbook_name(upload) -> str:
    name = Path(str(getattr(upload, "filename", "") or "workbook.xlsx").replace("\\", "/")).name
    return (_SAFE_NAME.sub("_", name).strip(" .") or "workbook.xlsx")[:100]


def _issues(items) -> list[dict]:
    return [{"severity": i.severity, "message": i.message, "sheet": i.sheet, "row": i.row, "column": i.column}
            for i in items]


def _report_json(rep) -> dict:
    return {"ok": rep.ok, "written": rep.written, "dry_run": rep.dry_run, "source_name": rep.source_name,
            "files": rep.files, "errors": _issues(rep.errors), "warnings": _issues(rep.warnings),
            "sheets": [{"name": s.name, "type": s.sheet_type, "match": s.match, "header_row": s.header_row,
                        "rows": s.data_rows, "missing": s.missing_required, "visible": s.visible,
                        "unmapped": s.unmapped_headers}
                       for s in rep.sheets]}


def _brand_error(e: brand_upload.BrandKitError, status: int = 400) -> JSONResponse:
    return JSONResponse({"detail": e.message, "code": e.code}, status_code=status)


class _Admin:
    """What the admin routes share: settings, the database sessions, the saved kit folder, audit and pages."""

    def __init__(self, settings, sessions, kit_dir: Path):
        self.settings, self.sessions, self.kit_dir = settings, sessions, kit_dir

    def audit(self, user: str, action: str, **detail) -> None:
        with self.sessions() as s:
            s.add(AuditEntry(actor=user, action=action, detail=detail))
            s.commit()

    def page(self, name: str, request: Request, title: str) -> HTMLResponse:
        """A small admin page from its template. render.brand_page fills the brand tokens and puts the
        response's CSP nonce on every <script> element (and in the __CSP_NONCE__ token)."""
        esc = html_lib.escape
        body = render.brand_page((TEMPLATES / name).read_text(encoding="utf-8"), {
            "__CSRF_JSON__": render.script_json(request.session["csrf"]), "__USER__": esc(request.session["user"]),
            "__PAGE_TITLE__": esc(title)}, logo_url=LOGO_ROUTE, demo=self.settings.demo)
        return HTMLResponse(body)


# --- branding ---------------------------------------------------------------------------------------

def _brand_state(admin: _Admin) -> dict:
    kit = brand.get()
    fields = {k: kit.get(k, "") for k in brand_upload.TEXT_LIMITS}
    return {"fields": fields, "signoff": kit.get("signoff", {}), "colors": kit.get("colors", {}),
            "variables": {m: list(v) for m, v in brand_upload.palette_variables().items()},
            "logos": {slot: brand.logo_file(slot, kit) is not None for slot in brand.LOGO_SLOTS},
            "saved_kit": brand.kit_dir() == admin.kit_dir,
            "limits": {"text": brand_upload.TEXT_LIMITS, "signoff": brand_upload.SIGNOFF_LIMIT,
                       "logo_bytes": brand_upload.MAX_LOGO_BYTES,
                       "logo_dimension": brand_upload.MAX_LOGO_DIMENSION}}


def _save_kit(admin: _Admin, data: dict, uploads: dict, removals: set, user: str) -> dict:
    """Validation, SVG sanitising, image checks and the write: run in the thread pool."""
    fields = brand_upload.validate_brand_fields(data, brand.get())  # items left out keep the kit in use
    logos: dict = {}
    for slot in brand.LOGO_SLOTS:
        if slot in uploads:
            filename, content, content_type = uploads[slot]
            logos[slot] = brand_upload.validate_logo(filename, content, content_type)
        elif slot in removals:
            logos[slot] = None
    # start from the kit in use, so logos already shown are kept when nothing new is uploaded
    if not (admin.kit_dir / "brand.json").exists() and brand.kit_dir() != admin.kit_dir:
        for slot in brand.LOGO_SLOTS:
            found = brand.logo_file(slot)
            if slot not in logos and found:
                logos[slot] = brand_upload.validate_logo(None, found[0].read_bytes(), found[1])
    brand_upload.save_brand_kit(admin.kit_dir, fields, logos)
    config.BRAND_SAVED_DIR = admin.kit_dir
    brand.reload()
    admin.audit(user, "brand_saved", logos={k: (v.filename if v else None) for k, v in logos.items()})
    return _brand_state(admin)


def _fields_from(form) -> dict:
    """The `fields` part of the brand form: a text part holding a JSON object. Missing, a file, not JSON or
    not an object is a 400: it must never fall through to "reset everything to the defaults"."""
    raw = form.get("fields")
    if not isinstance(raw, str) or not raw.strip():
        raise brand_upload.BrandKitError("invalid_fields", "The form needs a `fields` part holding the brand fields as JSON.")
    try:
        data = json.loads(raw)
    except ValueError:
        raise brand_upload.BrandKitError("invalid_fields", "Brand fields must be JSON.") from None
    if not isinstance(data, dict):
        raise brand_upload.BrandKitError("invalid_fields", "Brand fields must be a JSON object.")
    return data


async def _logos_from(form) -> tuple[dict, set]:
    uploads, removals = {}, set()
    for slot in brand.LOGO_SLOTS:
        upload = form.get(f"logo_{slot}")
        if isinstance(upload, str):
            if upload.strip():
                raise brand_upload.BrandKitError("invalid_logo", f"logo_{slot} must be a file.")
            upload = None
        if upload is not None and getattr(upload, "filename", None):
            uploads[slot] = (upload.filename, await upload.read(brand_upload.MAX_LOGO_BYTES + 1), upload.content_type)
        elif form.get(f"remove_{slot}") in ("1", "true", "on"):
            removals.add(slot)
    return uploads, removals


def _register_branding(app: FastAPI, admin: _Admin) -> None:
    @app.get("/admin/branding")
    def branding_page(request: Request):
        return admin.page("admin_branding.html", request, "Branding")

    @app.get("/api/brand")
    def brand_get():
        return _brand_state(admin)

    @app.post("/api/brand")
    async def brand_save(request: Request):
        if await read_limited(request, BRAND_MAX_BODY) is None:
            return too_large()
        try:
            form = await request.form(max_files=2, max_fields=8)
        except Exception:  # noqa: BLE001  malformed multipart: the client gets a 400, the log gets the reason
            log.warning("brand form could not be read", exc_info=True)
            return JSONResponse({"detail": "the form could not be read"}, status_code=400)
        try:
            data = _fields_from(form)
            uploads, removals = await _logos_from(form)
            return await run_in_threadpool(_save_kit, admin, data, uploads, removals, request.session["user"])
        except brand_upload.BrandKitError as e:
            return _brand_error(e, 409 if e.code == "save_busy" else 400)
        finally:
            await form.close()

    @app.post("/api/brand/reset")
    def brand_reset(request: Request):
        try:
            brand_upload.reset_brand_kit(admin.kit_dir)
        except brand_upload.BrandKitError as e:
            return _brand_error(e, 409 if e.code == "save_busy" else 400)
        config.BRAND_SAVED_DIR = admin.kit_dir
        brand.reload()
        admin.audit(request.session["user"], "brand_reset")
        return _brand_state(admin)

    @app.get(LOGO_ROUTE + "/{slot}")
    def logo(slot: str):
        found = brand.logo_file(slot) if slot in brand.LOGO_SLOTS else None
        if found is None:
            return Response(status_code=404, headers=LOGO_HEADERS)
        path, content_type = found
        return Response(path.read_bytes(), media_type=content_type, headers=LOGO_HEADERS)


# --- rate sheets ------------------------------------------------------------------------------------

def _import_refusal(admin: _Admin) -> str | None:
    if admin.settings.demo:
        return ("Import is off in demo mode: the demo prices from the bundled demo sheets. You can check a "
                "workbook here; to import, run outside demo mode with your own data folder.")
    return None


def _sheets_state(admin: _Admin) -> dict:
    folder = Path(config.RATE_SHEETS_DIR)
    manifest = None
    try:
        manifest = json.loads((folder / rsi.MANIFEST_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        pass
    refusal = _import_refusal(admin)
    return {"status": pricing.rate_sheet_status(folder), "last_import": manifest,
            "import_allowed": refusal is None, "import_refused": refusal, "max_bytes": rsi.DEFAULT_MAX_BYTES}


async def _workbook_from(request: Request):
    if await read_limited(request, RATE_SHEET_MAX_BODY) is None:
        return None, too_large()
    try:
        form = await request.form(max_files=1, max_fields=2)
    except Exception:  # noqa: BLE001  malformed multipart: the client gets a 400, the log gets the reason
        log.warning("rate sheet form could not be read", exc_info=True)
        return None, JSONResponse({"detail": "the form could not be read"}, status_code=400)
    upload = form.get("workbook")
    if upload is None or isinstance(upload, str):
        await form.close()
        return None, JSONResponse({"detail": "choose an .xlsx workbook to upload"}, status_code=400)
    data = await upload.read(rsi.DEFAULT_MAX_BYTES + 1)
    name = _workbook_name(upload)
    await form.close()
    return (data, name), None


def _run_import(data: bytes, name: str, *, dry_run: bool):
    try:
        return rsi.import_workbook(data, config.RATE_SHEETS_DIR, replace=True, dry_run=dry_run, source_name=name)
    except rsi.WorkbookRejected as e:
        return JSONResponse({"detail": str(e), "rejected": True}, status_code=400)
    except rsi.ImportBusy as e:
        return JSONResponse({"detail": str(e), "busy": True}, status_code=409)


def _register_rate_sheets(app: FastAPI, admin: _Admin) -> None:
    @app.get("/admin/rate-sheets")
    def rate_sheets_page(request: Request):
        return admin.page("admin_rate_sheets.html", request, "Rate sheets")

    @app.get("/api/rate-sheets")
    def sheets_get():
        return _sheets_state(admin)

    @app.post("/api/rate-sheets/check")
    async def sheets_check(request: Request):
        got, error = await _workbook_from(request)
        if error:
            return error
        rep = await run_in_threadpool(_run_import, *got, dry_run=True)
        if isinstance(rep, JSONResponse):
            return rep
        return {"report": _report_json(rep), **(await run_in_threadpool(_sheets_state, admin))}

    @app.post("/api/rate-sheets/import")
    async def sheets_import(request: Request):
        refused = _import_refusal(admin)
        if refused:
            return JSONResponse({"detail": refused}, status_code=409)
        got, error = await _workbook_from(request)
        if error:
            return error
        rep = await run_in_threadpool(_run_import, *got, dry_run=False)
        if isinstance(rep, JSONResponse):
            return rep
        if rep.written:
            pricing.default_book.cache_clear()  # also reloaded on the next quote by the folder check
            await run_in_threadpool(admin.audit, request.session["user"], "rate_sheets_imported",
                                    workbook=rep.source_name, files=rep.files)
        status = 200 if rep.ok else 422
        return JSONResponse({"report": _report_json(rep), **(await run_in_threadpool(_sheets_state, admin))},
                            status_code=status)


def register(app: FastAPI, *, settings, sessions, kit_dir: Path) -> None:
    admin = _Admin(settings, sessions, kit_dir)
    _register_branding(app, admin)
    _register_rate_sheets(app, admin)
