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
import re
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response
from starlette.concurrency import run_in_threadpool

from quote_desk import brand, brand_upload, config, pricing, rate_sheet_import as rsi, render

from .db import AuditEntry
from .webhooks import read_limited, too_large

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
                        "rows": s.data_rows, "missing": s.missing_required, "visible": s.visible}
                       for s in rep.sheets]}


def register(app: FastAPI, *, settings, sessions, kit_dir: Path) -> None:
    def audit(user: str, action: str, **detail) -> None:
        with sessions() as s:
            s.add(AuditEntry(actor=user, action=action, detail=detail))
            s.commit()

    def page(name: str, request: Request, title: str) -> HTMLResponse:
        esc = html_lib.escape
        body = render.brand_page((TEMPLATES / name).read_text(encoding="utf-8"), {
            "__CSRF_JSON__": render.script_json(request.session["csrf"]), "__USER__": esc(request.session["user"]),
            "__PAGE_TITLE__": esc(title)}, logo_url=LOGO_ROUTE, demo=settings.demo)
        return HTMLResponse(body)

    # --- branding -------------------------------------------------------------------------------
    @app.get("/admin/branding")
    def branding_page(request: Request):
        return page("admin_branding.html", request, "Branding")

    def brand_state() -> dict:
        kit = brand.get()
        fields = {k: kit.get(k, "") for k in brand_upload.TEXT_LIMITS}
        return {"fields": fields, "signoff": kit.get("signoff", {}), "colors": kit.get("colors", {}),
                "variables": {m: list(v) for m, v in brand_upload.palette_variables().items()},
                "logos": {slot: brand.logo_file(slot, kit) is not None for slot in brand.LOGO_SLOTS},
                "saved_kit": brand.kit_dir() == kit_dir,
                "limits": {"text": brand_upload.TEXT_LIMITS, "signoff": brand_upload.SIGNOFF_LIMIT,
                           "logo_bytes": brand_upload.MAX_LOGO_BYTES,
                           "logo_dimension": brand_upload.MAX_LOGO_DIMENSION}}

    @app.get("/api/brand")
    def brand_get():
        return brand_state()

    def brand_error(e: brand_upload.BrandKitError, status: int = 400) -> JSONResponse:
        return JSONResponse({"detail": e.message, "code": e.code}, status_code=status)

    def save_kit(data, uploads: dict, removals: set, user: str):
        """Validation, SVG sanitising, image checks and the write: run in the thread pool."""
        fields = brand_upload.validate_brand_fields(data)
        logos: dict = {}
        for slot in brand.LOGO_SLOTS:
            if slot in uploads:
                filename, content, content_type = uploads[slot]
                logos[slot] = brand_upload.validate_logo(filename, content, content_type)
            elif slot in removals:
                logos[slot] = None
        # start from the kit in use, so logos already shown are kept when nothing new is uploaded
        if not (kit_dir / "brand.json").exists() and brand.kit_dir() != kit_dir:
            for slot in brand.LOGO_SLOTS:
                found = brand.logo_file(slot)
                if slot not in logos and found:
                    logos[slot] = brand_upload.validate_logo(None, found[0].read_bytes(), found[1])
        brand_upload.save_brand_kit(kit_dir, fields, logos)
        config.BRAND_SAVED_DIR = kit_dir
        brand.reload()
        audit(user, "brand_saved", logos={k: (v.filename if v else None) for k, v in logos.items()})
        return brand_state()

    @app.post("/api/brand")
    async def brand_save(request: Request):
        if await read_limited(request, BRAND_MAX_BODY) is None:
            return too_large()
        try:
            form = await request.form(max_files=2, max_fields=8)
        except Exception:
            return JSONResponse({"detail": "the form could not be read"}, status_code=400)
        try:
            raw = form.get("fields")
            try:
                data = json.loads(raw) if isinstance(raw, str) and raw else {}
            except ValueError:
                raise brand_upload.BrandKitError("invalid_fields", "Brand fields must be JSON.") from None
            uploads, removals = {}, set()
            for slot in brand.LOGO_SLOTS:
                upload = form.get(f"logo_{slot}")
                if upload is not None and not isinstance(upload, str) and getattr(upload, "filename", None):
                    uploads[slot] = (upload.filename, await upload.read(brand_upload.MAX_LOGO_BYTES + 1),
                                     upload.content_type)
                elif form.get(f"remove_{slot}") in ("1", "true", "on"):
                    removals.add(slot)
            return await run_in_threadpool(save_kit, data, uploads, removals, request.session["user"])
        except brand_upload.BrandKitError as e:
            return brand_error(e)
        finally:
            await form.close()

    @app.post("/api/brand/reset")
    def brand_reset(request: Request):
        try:
            brand_upload.reset_brand_kit(kit_dir)
        except brand_upload.BrandKitError as e:
            return brand_error(e)
        config.BRAND_SAVED_DIR = kit_dir
        brand.reload()
        audit(request.session["user"], "brand_reset")
        return brand_state()

    @app.get(LOGO_ROUTE + "/{slot}")
    def logo(slot: str):
        found = brand.logo_file(slot) if slot in brand.LOGO_SLOTS else None
        if found is None:
            return Response(status_code=404, headers=LOGO_HEADERS)
        path, content_type = found
        return Response(path.read_bytes(), media_type=content_type, headers=LOGO_HEADERS)

    # --- rate sheets ----------------------------------------------------------------------------
    @app.get("/admin/rate-sheets")
    def rate_sheets_page(request: Request):
        return page("admin_rate_sheets.html", request, "Rate sheets")

    def import_refusal() -> str | None:
        if settings.demo:
            return ("Import is off in demo mode: the demo prices from the bundled demo sheets. You can check a "
                    "workbook here; to import, run outside demo mode with your own data folder.")
        return None

    def sheets_state() -> dict:
        folder = Path(config.RATE_SHEETS_DIR)
        manifest = None
        try:
            manifest = json.loads((folder / rsi.MANIFEST_NAME).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            pass
        return {"status": pricing.rate_sheet_status(folder), "last_import": manifest,
                "import_allowed": import_refusal() is None, "import_refused": import_refusal(),
                "max_bytes": rsi.DEFAULT_MAX_BYTES}

    @app.get("/api/rate-sheets")
    def sheets_get():
        return sheets_state()

    async def workbook_from(request: Request):
        if await read_limited(request, RATE_SHEET_MAX_BODY) is None:
            return None, too_large()
        try:
            form = await request.form(max_files=1, max_fields=2)
        except Exception:
            return None, JSONResponse({"detail": "the form could not be read"}, status_code=400)
        upload = form.get("workbook")
        if upload is None or isinstance(upload, str):
            await form.close()
            return None, JSONResponse({"detail": "choose an .xlsx workbook to upload"}, status_code=400)
        data = await upload.read(rsi.DEFAULT_MAX_BYTES + 1)
        name = _workbook_name(upload)
        await form.close()
        return (data, name), None

    def run_import(data: bytes, name: str, *, dry_run: bool):
        try:
            rep = rsi.import_workbook(data, config.RATE_SHEETS_DIR, replace=True, dry_run=dry_run, source_name=name)
        except rsi.WorkbookRejected as e:
            return JSONResponse({"detail": str(e), "rejected": True}, status_code=400)
        return rep

    @app.post("/api/rate-sheets/check")
    async def sheets_check(request: Request):
        got, error = await workbook_from(request)
        if error:
            return error
        rep = await run_in_threadpool(run_import, *got, dry_run=True)
        if isinstance(rep, JSONResponse):
            return rep
        return {"report": _report_json(rep), **(await run_in_threadpool(sheets_state))}

    @app.post("/api/rate-sheets/import")
    async def sheets_import(request: Request):
        refused = import_refusal()
        if refused:
            return JSONResponse({"detail": refused}, status_code=409)
        got, error = await workbook_from(request)
        if error:
            return error
        rep = await run_in_threadpool(run_import, *got, dry_run=False)
        if isinstance(rep, JSONResponse):
            return rep
        if rep.written:
            pricing.default_book.cache_clear()  # also reloaded on the next quote by the folder check
            await run_in_threadpool(audit, request.session["user"], "rate_sheets_imported",
                                    workbook=rep.source_name, files=rep.files)
        status = 200 if rep.ok else 422
        return JSONResponse({"report": _report_json(rep), **(await run_in_threadpool(sheets_state))},
                            status_code=status)
