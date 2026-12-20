"""Shared types and protocols for the connectors package.

No web framework is imported here. The web app mounts the routes, passes headers, the raw body and
the query string in, and acts on the result objects that come back.
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Protocol, runtime_checkable

from quote_desk.addresses import recipient_problem


class ConnectorError(Exception):
    """A connector could not complete a call (network failure, bad status, bad payload)."""


class ConnectorNotConfigured(ConnectorError):
    """A required environment variable is empty."""


@dataclass
class Attachment:
    name: str
    media_type: str
    content: bytes


@dataclass
class InboundMessage:
    source: str  # connector name, e.g. "microsoft_graph", "web_form", "simulated"
    external_id: str  # id in the source system; stable, used to drop duplicates
    sender: str
    sender_name: str
    subject: str
    body_text: str
    received_at: datetime
    attachments: list[Attachment] = field(default_factory=list)
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass
class EventReference:
    """What a webhook notification points at. Pass it to the matching MailboxReader.fetch."""
    source: str
    external_id: str
    resource: str = ""
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass
class VerificationResult:
    """Outcome of checking an inbound webhook request.

    ok False: answer with `status` (and `reason` in the body if you like) and do not process.
    ok True and handshake True: answer with `status`, `response_body` and `response_content_type`
    exactly, and do not call parse (Microsoft Graph subscription validation).
    ok True and handshake False: answer 2xx quickly, then call parse.
    """
    ok: bool
    status: int = 200
    reason: str = ""
    handshake: bool = False
    response_body: str | None = None
    response_content_type: str = "text/plain"


@dataclass
class SendResult:
    ok: bool
    reference: str | None = None  # provider message id when the provider returns one
    detail: str = ""


@dataclass
class RecordResult:
    ok: bool
    reference: str | None = None  # file path, remote id or idempotency key
    detail: str = ""
    duplicate: bool = False
    skipped: bool = False  # the target does not take this kind of quote (not an error, nothing recorded)


@runtime_checkable
class InboundWebhook(Protocol):
    source: str

    def verify(self, headers: Mapping[str, str], raw_body: bytes,
               query: Mapping[str, str] | None = None) -> VerificationResult: ...

    def parse(self, headers: Mapping[str, str], raw_body: bytes) -> list[EventReference]: ...


@runtime_checkable
class MailboxReader(Protocol):
    source: str

    def fetch(self, reference: EventReference) -> InboundMessage: ...


@runtime_checkable
class EmailSender(Protocol):
    def send(self, to: str, subject: str, body_text: str, *,
             reply_to_external_id: str | None = None, html: str | None = None) -> SendResult: ...


@runtime_checkable
class TmsRecorder(Protocol):
    def record_quote(self, quote: dict) -> RecordResult: ...


def get_header(headers: Mapping[str, str], name: str) -> str | None:
    """Case-insensitive header lookup that works for plain dicts."""
    lname = name.lower()
    for key, value in headers.items():
        if key.lower() == lname:
            return value
    return None


def clean(env: Mapping[str, str], name: str) -> str:
    return (env.get(name) or "").strip()


def single_address(value: object) -> str:
    """One plain email address (local@domain.tld), or ConnectorError.

    Rejects lists (comma, semicolon, whitespace), display names and angle brackets, control
    characters (header injection) and non-ASCII text, so a recipient field can never address two
    people or smuggle headers."""
    text = value.strip() if isinstance(value, str) else ""
    if recipient_problem(text) is not None:  # the same check as the desk's (quote_desk/addresses.py)
        raise ConnectorError("recipient must be one plain email address")
    return text
