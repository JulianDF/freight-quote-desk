"""Generic TMS output: a signed outbound webhook and a file export (JSON per quote plus two CSVs).

This is our own contract, not a vendor API. A forwarder on CargoWise, Magaya or another system can
receive the webhook through an integrator, or pick up the export files.

Variables: TMS_WEBHOOK_URL, TMS_WEBHOOK_SECRET, TMS_EXPORT_DIR (any may be empty).
Payload schema: docs/connectors.md, section "Generic TMS output".
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import logging
import os
import re
import tempfile
import threading
import time
from collections.abc import Callable, Mapping
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx

from .base import ConnectorError, ConnectorNotConfigured, RecordResult, TmsRecorder, clean
from .signing import IDEMPOTENCY_HEADER, signed_headers

SCHEMA_VERSION = "1"
EVENT = "quote.approved"
HEADER_COLUMNS = ["quote_id", "request_id", "customer_name", "customer_email", "service", "origin",
                  "destination", "pickup_date", "currency", "cost_eur", "price_eur", "margin",
                  "valid_until", "approved_by", "approved_at", "accept_url", "exported_at"]
LINE_COLUMNS = ["quote_id", "line_no", "label", "amount_eur", "sheet", "row", "valid_from",
                "valid_to", "basis"]
_SAFE_ID = re.compile(r"[^A-Za-z0-9._-]")
LOCAL_HOSTS = ("localhost", "127.0.0.1", "::1")
log = logging.getLogger("quote_desk.tms")

try:  # advisory file lock between processes (POSIX); elsewhere the export folder has a single writer
    import fcntl
except ImportError:  # pragma: no cover
    fcntl = None


def check_webhook_url(url: str) -> None:
    """The payload carries customer email, prices and the accept link: https only, except for a
    receiver on this machine (localhost, 127.0.0.1, ::1) during development."""
    parts = urlsplit(url)
    if parts.scheme == "https" and parts.hostname:
        return
    if parts.scheme == "http" and parts.hostname in LOCAL_HOSTS:
        return
    raise ConnectorNotConfigured("TMS_WEBHOOK_URL must be an https:// address "
                                 "(http:// is accepted only for localhost)")


def export_name(quote_id: str) -> str:
    """File stem for a quote id. Characters outside letters, digits, dot, underscore and hyphen become
    `_`; when that changed the id, a short hash of the raw id is appended so `a/b` and `a_b` never
    share files. A leading dot is also replaced (no hidden files, no `..`)."""
    safe = _SAFE_ID.sub("_", quote_id)
    if safe.startswith("."):
        safe = "_" + safe[1:]
    if safe != quote_id:
        safe += "-" + hashlib.sha256(quote_id.encode("utf-8")).hexdigest()[:10]
    return safe


def _json_default(obj: Any):
    if isinstance(obj, Decimal):
        return str(obj)
    if isinstance(obj, (date, datetime)):
        return obj.isoformat()
    raise TypeError(f"not JSON serialisable: {type(obj).__name__}")


def _require_id(quote: Mapping) -> str:
    qid = str(quote.get("quote_id") or "").strip()
    if not qid:
        raise ConnectorError("quote has no quote_id")
    return qid


def build_payload(quote: Mapping) -> bytes:
    """Canonical JSON body for the webhook (sorted keys, compact), so retries are byte-identical."""
    _require_id(quote)
    body = {"schema_version": SCHEMA_VERSION, "event": EVENT, "quote": dict(quote)}
    return json.dumps(body, sort_keys=True, separators=(",", ":"), default=_json_default,
                      ensure_ascii=False).encode("utf-8")


class WebhookTmsRecorder:
    # 408 and 429 are retried as well as 5xx: every attempt carries the same Idempotency-Key (quote-<id>),
    # which the receiver must use to ignore repeats (documented in docs/connectors.md).
    RETRY_STATUSES = (408, 429, *range(500, 600))

    def __init__(self, url: str, secret: str, *, http: httpx.Client | None = None,
                 sleep: Callable[[float], None] = time.sleep, max_attempts: int = 4,
                 backoff_seconds: float = 1.0) -> None:
        if not (url and secret):
            raise ConnectorNotConfigured("TMS_WEBHOOK_URL and TMS_WEBHOOK_SECRET must both be set")
        check_webhook_url(url)
        self.url, self._secret = url, secret
        self.http = http or httpx.Client(timeout=15.0)
        self._sleep, self.max_attempts, self.backoff = sleep, max_attempts, backoff_seconds

    def record_quote(self, quote: dict) -> RecordResult:
        qid = _require_id(quote)
        body = build_payload(quote)
        key = f"quote-{qid}"
        last = ""
        for attempt in range(1, self.max_attempts + 1):
            headers = {"Content-Type": "application/json", IDEMPOTENCY_HEADER: key,
                       **signed_headers(self._secret, body)}  # fresh timestamp, same body and key
            try:
                resp = self.http.post(self.url, content=body, headers=headers)
            except httpx.TransportError as exc:  # timeouts and connection errors
                last = exc.__class__.__name__
            else:
                if 200 <= resp.status_code < 300:
                    return RecordResult(ok=True, reference=key, detail=f"HTTP {resp.status_code}")
                if resp.status_code == 409:
                    return RecordResult(ok=True, reference=key, duplicate=True,
                                        detail="receiver reports the quote was already recorded")
                if resp.status_code not in self.RETRY_STATUSES:
                    raise ConnectorError(f"TMS webhook rejected the quote with HTTP {resp.status_code}")
                last = f"HTTP {resp.status_code}"
            if attempt < self.max_attempts:
                self._sleep(self.backoff * 2 ** (attempt - 1))
        raise ConnectorError(f"TMS webhook failed after {self.max_attempts} attempts ({last})")


class FileExportRecorder:
    """Per approved quote: two CSV appends, then `<id>.json` as the commit marker.

    The JSON file is written last (temp file and os.replace), so its presence means the CSV rows are
    complete. A crash between the steps leaves rows without a JSON file; the retry sees the quote id in
    the CSV, does not append the rows again, and writes the JSON. A thread lock and, where `fcntl` exists,
    a file lock (`.export.lock`) serialise writers; on other systems keep one writer per folder."""

    def __init__(self, directory: str | os.PathLike) -> None:
        if not str(directory):
            raise ConnectorNotConfigured("TMS_EXPORT_DIR must be set")
        self.dir = Path(directory)
        self._lock = threading.Lock()

    def record_quote(self, quote: dict) -> RecordResult:
        qid = _require_id(quote)
        try:
            return self._record(qid, quote)
        except OSError as exc:
            raise ConnectorError(f"file export failed: {exc.__class__.__name__}: {exc.strerror or exc}") from exc

    def _record(self, qid: str, quote: dict) -> RecordResult:
        self.dir.mkdir(parents=True, exist_ok=True)
        target = self.dir / f"{export_name(qid)}.json"
        with self._lock, self._file_lock():
            if target.exists():
                return RecordResult(ok=True, reference=str(target), duplicate=True,
                                    detail="already exported; files left unchanged")
            exported_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
            headers_csv, lines_csv = self.dir / "quote_headers.csv", self.dir / "quote_cost_lines.csv"
            # a file that already holds this id was written by an interrupted earlier attempt
            if not self._has_rows(lines_csv, qid):
                self._append_csv(lines_csv, LINE_COLUMNS, _line_rows(quote))
            if not self._has_rows(headers_csv, qid):
                self._append_csv(headers_csv, HEADER_COLUMNS, [_header_row(quote, exported_at)])
            self._write_json(target, quote)  # last: the commit marker
        return RecordResult(ok=True, reference=str(target), detail="exported")

    def _file_lock(self):
        return _FileLock(self.dir / ".export.lock")

    @staticmethod
    def _has_rows(path: Path, qid: str) -> bool:
        if not path.exists():
            return False
        with path.open(newline="", encoding="utf-8") as fh:
            return any(row and row[0].lstrip("'") == qid for row in csv.reader(fh))

    @staticmethod
    def _write_json(target: Path, quote: Mapping) -> None:
        text = json.dumps({"schema_version": SCHEMA_VERSION, "event": EVENT, "quote": dict(quote)},
                          sort_keys=True, indent=2, default=_json_default, ensure_ascii=False)
        fd, tmp = tempfile.mkstemp(dir=target.parent, suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(text + "\n")
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, target)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise

    @staticmethod
    def _append_csv(path: Path, columns: list[str], rows: list[list[str]]) -> None:
        new = not path.exists() or path.stat().st_size == 0
        out = io.StringIO()
        writer = csv.writer(out)
        if new:
            writer.writerow(columns)
        writer.writerows(rows)
        if not new and not rows:
            return
        with path.open("a", newline="", encoding="utf-8") as fh:
            fh.write(out.getvalue())  # one write call per file, then flushed to disk
            fh.flush()
            os.fsync(fh.fileno())


class _FileLock:
    def __init__(self, path: Path) -> None:
        self.path, self._fh = path, None

    def __enter__(self):
        if fcntl is not None:
            self._fh = open(self.path, "a")
            fcntl.flock(self._fh, fcntl.LOCK_EX)
        return self

    def __exit__(self, *exc):
        if self._fh is not None:
            fcntl.flock(self._fh, fcntl.LOCK_UN)
            self._fh.close()
            self._fh = None
        return False


class CompositeTmsRecorder:
    """Records to every configured target. Raises one error naming the targets that failed."""

    def __init__(self, recorders: list[TmsRecorder]) -> None:
        self.recorders = recorders

    def record_quote(self, quote: dict) -> RecordResult:
        results, errors = [], []
        for rec in self.recorders:
            try:
                results.append(rec.record_quote(quote))
            except (ConnectorError, OSError) as exc:
                errors.append(f"{rec.__class__.__name__}: {exc}")
        if errors:
            raise ConnectorError("; ".join(errors))
        return RecordResult(ok=True, reference=", ".join(r.reference or "" for r in results),
                            duplicate=all(r.duplicate for r in results), detail=f"{len(results)} target(s)")


def from_env(env: Mapping[str, str]) -> TmsRecorder | None:
    recorders: list[TmsRecorder] = []
    url, secret, export = clean(env, "TMS_WEBHOOK_URL"), clean(env, "TMS_WEBHOOK_SECRET"), clean(env, "TMS_EXPORT_DIR")
    if bool(url) != bool(secret):
        raise ConnectorNotConfigured("TMS_WEBHOOK_URL and TMS_WEBHOOK_SECRET must both be set")
    if url and secret:
        recorders.append(WebhookTmsRecorder(url, secret))
    if export:
        recorders.append(FileExportRecorder(export))
    if not recorders:
        return None
    return recorders[0] if len(recorders) == 1 else CompositeTmsRecorder(recorders)


def _header_row(q: Mapping, exported_at: str) -> list[str]:
    cust = q.get("customer") or {}
    vals = [q.get("quote_id"), q.get("request_id"), cust.get("name"), cust.get("email"), q.get("service"),
            q.get("origin"), q.get("destination"), q.get("pickup_date"), q.get("currency", "EUR"),
            q.get("cost_eur"), q.get("price_eur"), q.get("margin"), q.get("valid_until"),
            q.get("approved_by"), q.get("approved_at"), q.get("accept_url"), exported_at]
    return [_cell(v) for v in vals]


def _line_rows(q: Mapping) -> list[list[str]]:
    rows = []
    for i, line in enumerate(q.get("cost_lines") or [], start=1):
        rows.append([_cell(v) for v in (q.get("quote_id"), i, line.get("label"), line.get("amount_eur"),
                                        line.get("sheet"), line.get("row"), line.get("valid_from"),
                                        line.get("valid_to"), line.get("basis"))])
    return rows


_FORMULA_START = ("=", "+", "-", "@", "\t", "\r")


def _cell(v: Any) -> str:
    """A CSV cell. Text that a spreadsheet would read as a formula (=, +, -, @, tab or CR first) gets a
    leading apostrophe, so a customer name like =HYPERLINK(...) stays text when the file is opened in
    Excel. Numbers and dates are written as they are."""
    if v is None:
        return ""
    if isinstance(v, (date, datetime)):
        return v.isoformat()
    if isinstance(v, str) and v.startswith(_FORMULA_START):
        return "'" + v
    return str(v)
