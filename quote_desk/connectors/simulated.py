"""Simulated mailbox, email sender and TMS for the keyless demo mode. No network access.

Everything is kept in memory. If a state directory is given, sent emails and recorded quotes are also
appended to JSON Lines files there, so a demo survives a restart.
"""
from __future__ import annotations

import json
import threading
import uuid
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

from .base import ConnectorError, EventReference, InboundMessage, RecordResult, SendResult

SOURCE = "simulated"


def _default(obj):
    if isinstance(obj, (datetime, date)):
        return obj.isoformat()
    if isinstance(obj, Decimal):
        return str(obj)
    if isinstance(obj, bytes):
        return f"<{len(obj)} bytes>"
    raise TypeError(type(obj).__name__)


def _append(path: Path | None, record: dict) -> None:
    if path is None:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, default=_default, ensure_ascii=False) + "\n")


class SimulatedMailbox:
    source = SOURCE

    def __init__(self) -> None:
        self._messages: dict[str, InboundMessage] = {}
        self._lock = threading.Lock()

    def deliver(self, message: InboundMessage) -> EventReference:
        """Put a message in the mailbox, as if new mail had arrived; returns the event reference."""
        with self._lock:
            self._messages[message.external_id] = message
        return EventReference(source=SOURCE, external_id=message.external_id)

    def fetch(self, reference: EventReference) -> InboundMessage:
        try:
            return self._messages[reference.external_id]
        except KeyError:
            raise ConnectorError(f"simulated mailbox has no message {reference.external_id}") from None

    def references(self) -> list[EventReference]:
        return [EventReference(source=SOURCE, external_id=i) for i in self._messages]


class SimulatedEmailSender:
    def __init__(self, state_dir: str | Path | None = None) -> None:
        self.sent: list[dict] = []
        self._file = Path(state_dir) / "sent_emails.jsonl" if state_dir else None

    def send(self, to: str, subject: str, body_text: str, *,
             reply_to_external_id: str | None = None, html: str | None = None) -> SendResult:
        ref = f"sim-mail-{uuid.uuid4().hex[:12]}"
        record = {"reference": ref, "to": to, "subject": subject, "body_text": body_text, "html": html,
                  "reply_to_external_id": reply_to_external_id,
                  "sent_at": datetime.now().astimezone().isoformat(timespec="seconds")}
        self.sent.append(record)
        _append(self._file, record)
        return SendResult(ok=True, reference=ref, detail="simulated: nothing was sent")


class SimulatedTms:
    def __init__(self, state_dir: str | Path | None = None) -> None:
        self.recorded: dict[str, dict] = {}
        self._file = Path(state_dir) / "tms_quotes.jsonl" if state_dir else None

    def record_quote(self, quote: dict) -> RecordResult:
        qid = str(quote.get("quote_id") or "").strip()
        if not qid:
            raise ConnectorError("quote has no quote_id")
        if qid in self.recorded:
            return RecordResult(ok=True, reference=f"sim-tms-{qid}", duplicate=True,
                                detail="simulated: already recorded")
        self.recorded[qid] = dict(quote)
        _append(self._file, {"quote_id": qid, "quote": quote})
        return RecordResult(ok=True, reference=f"sim-tms-{qid}", detail="simulated: nothing was sent")
