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

from .base import (Attachment, ConnectorError, EventReference, InboundMessage, VerificationResult,
                   clean, get_header)
from .signing import DEFAULT_REPLAY_WINDOW_SECONDS, TIMESTAMP_HEADER, check_signature

SOURCE = "web_form"
MAX_ATTACHMENTS = 10
MAX_ATTACHMENT_BYTES = 10 * 1024 * 1024


class WebFormWebhook:
    source = SOURCE

    def __init__(self, secret: str, *, window_seconds: int = DEFAULT_REPLAY_WINDOW_SECONDS,
                 now=None) -> None:
        self._secret = secret or ""
        self._window = window_seconds
        self._now = now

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
            sender=str(p.get("email") or ""), sender_name=str(p.get("name") or ""),
            subject=str(p.get("subject") or "Web form quote request"),
            body_text="\n".join(lines).strip(), received_at=_received_at(p),
            attachments=_attachments(p.get("attachments")),
            raw={k: v for k, v in p.items() if k != "attachments"})


def from_env(env: Mapping[str, str]) -> tuple[WebFormWebhook, WebFormReader] | None:
    secret = clean(env, "WEBFORM_WEBHOOK_SECRET")
    if not secret:
        return None
    window = clean(env, "WEBFORM_REPLAY_WINDOW_SECONDS")
    return (WebFormWebhook(secret, window_seconds=int(window) if window else DEFAULT_REPLAY_WINDOW_SECONDS),
            WebFormReader())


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
