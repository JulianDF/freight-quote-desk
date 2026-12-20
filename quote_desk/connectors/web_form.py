"""Web form input: quote requests posted by the website as signed JSON webhooks.

Our own contract (no vendor involved). Signing scheme is in signing.py. Requests are rejected when
WEBFORM_WEBHOOK_SECRET is empty; unsigned requests are never accepted.

Payload (JSON object):
  id            optional string, unique per submission (falls back to a hash of the body)
  name, email   sender
  subject       optional, default "Web form quote request"
  message       free text
  submitted_at  optional ISO 8601 timestamp (falls back to the X-Timestamp header)
  fields        optional object of extra shipment fields, shown to the extractor as "key: value" lines
  attachments   optional list of {"name", "media_type", "content_base64"}
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import json
from collections.abc import Mapping
from datetime import datetime, timezone

from .base import (Attachment, ConnectorError, ConnectorNotConfigured, EventReference, InboundMessage,
                   VerificationResult, clean, get_header, single_address)
from .signing import DEFAULT_REPLAY_WINDOW_SECONDS, TIMESTAMP_HEADER, check_headers, check_signature

SOURCE = "web_form"
MAX_ATTACHMENTS = 10
MAX_ATTACHMENT_BYTES = 10 * 1024 * 1024
MAX_REPLAY_WINDOW_SECONDS = 24 * 3600
# field limits (characters): a form post is untrusted input, and these values reach the rep's screen
MAX_ID, MAX_NAME, MAX_SUBJECT, MAX_MESSAGE, MAX_TIMESTAMP = 128, 200, 300, 100_000, 64
MAX_EXTRA_FIELDS, MAX_FIELD_KEY, MAX_FIELD_VALUE = 50, 100, 2000


class WebFormWebhook:
    source = SOURCE

    def __init__(self, secret: str, *, window_seconds: int = DEFAULT_REPLAY_WINDOW_SECONDS,
                 now=None) -> None:
        if not isinstance(window_seconds, int) or not 0 < window_seconds <= MAX_REPLAY_WINDOW_SECONDS:
            raise ConnectorNotConfigured("WEBFORM_REPLAY_WINDOW_SECONDS must be a whole number of seconds "
                                         f"between 1 and {MAX_REPLAY_WINDOW_SECONDS}")
        self._secret = secret or ""
        self._window = window_seconds
        self._now = now

    def precheck(self, headers: Mapping[str, str]) -> VerificationResult:
        """Refuse a request from its headers alone (no secret configured, missing or malformed
        signature headers, outside the replay window) before the body is read. ok=True means only
        that the body may be read; `verify` still checks the signature."""
        if not self._secret:
            return VerificationResult(ok=False, status=503, reason="webhook secret is not configured")
        ok, reason = check_headers(headers, window_seconds=self._window,
                                   now=self._now() if self._now else None)
        if not ok:
            return VerificationResult(ok=False, status=401, reason=reason)
        return VerificationResult(ok=True, status=202)

    def verify(self, headers: Mapping[str, str], raw_body: bytes,
               query: Mapping[str, str] | None = None) -> VerificationResult:
        if not self._secret:
            return VerificationResult(ok=False, status=503, reason="webhook secret is not configured")
        ok, reason = check_signature(self._secret, headers, raw_body, window_seconds=self._window,
                                     now=self._now() if self._now else None)
        if not ok:
            return VerificationResult(ok=False, status=401, reason=reason)
        try:
            payload = json.loads(raw_body)
        except (ValueError, UnicodeDecodeError):
            return VerificationResult(ok=False, status=400, reason="body is not valid JSON")
        if not isinstance(payload, dict):
            return VerificationResult(ok=False, status=400, reason="body must be a JSON object")
        try:
            validate_payload(payload)
        except ConnectorError as exc:
            return VerificationResult(ok=False, status=400, reason=str(exc))
        return VerificationResult(ok=True, status=202)

    def parse(self, headers: Mapping[str, str], raw_body: bytes) -> list[EventReference]:
        payload = json.loads(raw_body)
        external_id = str(payload.get("id") or "wf-" + hashlib.sha256(raw_body).hexdigest()[:24])
        payload["_received_ts"] = get_header(headers, TIMESTAMP_HEADER)
        return [EventReference(source=SOURCE, external_id=external_id, raw=payload)]


class WebFormReader:
    """The submission is carried in the reference, so fetch only maps it to an InboundMessage."""
    source = SOURCE

    def fetch(self, reference: EventReference) -> InboundMessage:
        p = reference.raw
        if not isinstance(p, dict) or not p:
            raise ConnectorError("web form reference carries no payload")
        extra = p.get("fields") or {}
        lines = [str(p.get("message") or "").strip()]
        if isinstance(extra, dict) and extra:
            lines.append("")
            lines.extend(f"{k}: {v}" for k, v in extra.items())
        return InboundMessage(
            source=SOURCE, external_id=reference.external_id,
            sender=str(p.get("email") or "").strip(), sender_name=str(p.get("name") or ""),
            subject=str(p.get("subject") or "Web form quote request"),
            body_text="\n".join(lines).strip(), received_at=_received_at(p),
            attachments=_attachments(p.get("attachments")),
            raw={k: v for k, v in p.items() if k != "attachments"})


def from_env(env: Mapping[str, str]) -> tuple[WebFormWebhook, WebFormReader] | None:
    secret = clean(env, "WEBFORM_WEBHOOK_SECRET")
    if not secret:
        return None
    window = clean(env, "WEBFORM_REPLAY_WINDOW_SECONDS")
    try:
        seconds = int(window) if window else DEFAULT_REPLAY_WINDOW_SECONDS
    except ValueError as exc:
        raise ConnectorNotConfigured("WEBFORM_REPLAY_WINDOW_SECONDS must be a whole number of seconds") from exc
    return WebFormWebhook(secret, window_seconds=seconds), WebFormReader()


def _text(payload: dict, key: str, limit: int) -> str:
    value = payload.get(key)
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ConnectorError(f"{key} must be a string")
    if len(value) > limit:
        raise ConnectorError(f"{key} is longer than {limit} characters")
    return value


def validate_payload(payload: dict) -> None:
    """Check types, lengths and the recipient address of a form post; ConnectorError on the first problem.
    The email must be one plain address (it becomes the recipient of the quote)."""
    _text(payload, "id", MAX_ID)
    _text(payload, "name", MAX_NAME)
    _text(payload, "subject", MAX_SUBJECT)
    _text(payload, "message", MAX_MESSAGE)
    _text(payload, "submitted_at", MAX_TIMESTAMP)
    email = _text(payload, "email", 254)
    if email.strip():
        single_address(email)
    extra = payload.get("fields")
    if extra is not None:
        if not isinstance(extra, dict) or len(extra) > MAX_EXTRA_FIELDS:
            raise ConnectorError(f"fields must be an object with at most {MAX_EXTRA_FIELDS} entries")
        for k, v in extra.items():
            if len(str(k)) > MAX_FIELD_KEY or not (v is None or isinstance(v, (str, int, float, bool))) \
                    or len(str(v)) > MAX_FIELD_VALUE:
                raise ConnectorError("fields entries must be short text, number or boolean values")
    items = payload.get("attachments")
    if items is not None and (not isinstance(items, list)
                              or not all(isinstance(i, dict) for i in items)):
        raise ConnectorError("attachments must be a list of objects")


def _received_at(p: dict) -> datetime:
    for candidate in (p.get("submitted_at"),):
        if isinstance(candidate, str):
            try:
                dt = datetime.fromisoformat(candidate.replace("Z", "+00:00"))
                return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
            except ValueError:
                pass
    ts = p.get("_received_ts")
    if ts and str(ts).isdigit():
        return datetime.fromtimestamp(int(ts), tz=timezone.utc)
    return datetime.now(timezone.utc)


def _attachments(items) -> list[Attachment]:
    out: list[Attachment] = []
    if not items:
        return out
    if not isinstance(items, list) or len(items) > MAX_ATTACHMENTS:
        raise ConnectorError(f"attachments must be a list of at most {MAX_ATTACHMENTS}")
    for item in items:
        try:
            data = base64.b64decode(item["content_base64"], validate=True)
        except (KeyError, TypeError, binascii.Error) as exc:
            raise ConnectorError("attachment content_base64 is missing or invalid") from exc
        if len(data) > MAX_ATTACHMENT_BYTES:
            raise ConnectorError("attachment too large")
        out.append(Attachment(name=str(item.get("name") or "attachment"),
                              media_type=str(item.get("media_type") or "application/octet-stream"),
                              content=data))
    return out
