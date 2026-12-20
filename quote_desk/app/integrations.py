"""Connector wiring for the server: which connectors are active, inbound messages into the pipeline,
and the Microsoft Graph subscription upkeep.

- `select_connectors(env, demo)`: `build_connectors(env)` outside demo mode; in demo mode always the
  simulated set, whatever variables are set. With `require_explicit_simulation=True`, outside demo mode a
  simulated email sender or TMS is refused unless chosen explicitly (`EMAIL_SENDER=simulated`, `TMS_PROVIDER=simulated`), so a missing or
  misspelled variable cannot turn into "sent" for a customer who never got the email.
- `ingest(pipeline, message)`: one `InboundMessage` from a connector into `Pipeline.process_request`,
  de-duplicated on (source, external_id) in the database.
- `GraphSubscriptionKeeper`: creates or renews the Graph subscription at start-up and on a timer.
  A database lease makes sure only one process calls Graph at a time; the last outcome is stored with
  the lease, so every process can report it in /api/status.
"""
from __future__ import annotations

import asyncio
import logging
import os
import socket
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from quote_desk.connectors import ConnectorSet, InboundMessage, build_connectors
from quote_desk.connectors.base import ConnectorNotConfigured, EventReference
from quote_desk.connectors.microsoft_graph import client_state_fingerprint

from .db import acquire_lease, lease_detail, release_lease
from .pipeline import MAX_ATTACHMENT_BYTES, MAX_ATTACHMENTS, DuplicateInProgress, IncomingAttachment, IntakeError

log = logging.getLogger("quote_desk.integrations")

GRAPH_ROUTE = "/webhooks/microsoft-graph"
WEB_FORM_ROUTE = "/webhooks/web-form"
# Variables that switch on a real connector; in demo mode they are ignored (reported in /api/status).
REAL_CONNECTOR_VARIABLES = ("GRAPH_TENANT_ID", "GRAPH_CLIENT_ID", "GRAPH_CLIENT_SECRET", "GRAPH_MAILBOX",
                            "GRAPH_WEBHOOK_CLIENT_STATE", "WEBFORM_WEBHOOK_SECRET", "EMAIL_SENDER", "SMTP_HOST",
                            "SMTP_FROM", "TMS_WEBHOOK_URL", "TMS_WEBHOOK_SECRET", "TMS_EXPORT_DIR",
                            "TMS_PROVIDER", "GOFREIGHT_API_TOKEN")
EXPLICIT_SIMULATION = "simulated"


class ConnectorConfigError(RuntimeError):
    """The connector variables are inconsistent (for example EMAIL_SENDER=smtp without SMTP_HOST)."""


def select_connectors(env: Mapping[str, str], demo: bool, *, require_explicit_simulation: bool = False) -> ConnectorSet:
    """`require_explicit_simulation=True` (outside demo mode): an email sender or TMS that would be
    simulated must have been chosen with EMAIL_SENDER=simulated / TMS_PROVIDER=simulated, else
    ConnectorConfigError. Leave it False when the caller supplies its own sender or recorder."""
    if demo:
        state = (env.get("DEMO_STATE_DIR") or "").strip()
        return build_connectors({"DEMO_STATE_DIR": state} if state else {})
    try:
        cs = build_connectors(env)
    except ConnectorNotConfigured as e:
        raise ConnectorConfigError(f"connector settings: {e} (see .env.example)") from e
    except ValueError as e:  # e.g. a non-numeric SMTP_PORT or WEBFORM_REPLAY_WINDOW_SECONDS
        raise ConnectorConfigError(f"connector settings: {e} (see .env.example)") from e
    problems = unintended_simulation(cs, env) if require_explicit_simulation else []
    if problems:
        raise ConnectorConfigError("connector settings: " + "; ".join(problems) + " (see .env.example)")
    return cs


def unintended_simulation(cs: ConnectorSet, env: Mapping[str, str]) -> list[str]:
    """Outputs that are simulated outside demo mode without the operator having said so."""
    problems = []
    if cs.simulated.get("email") and (env.get("EMAIL_SENDER") or "").strip().lower() != EXPLICIT_SIMULATION:
        problems.append("no email sender is configured, so quotes would be marked sent but never leave the "
                        "server: set SMTP_HOST and SMTP_FROM, or the GRAPH_* variables, or "
                        "EMAIL_SENDER=simulated to run without sending")
    if cs.simulated.get("tms") and (env.get("TMS_PROVIDER") or "").strip().lower() != EXPLICIT_SIMULATION:
        problems.append("no TMS target is configured, so approved quotes would be recorded nowhere: set a "
                        "TMS_* or GOFREIGHT_* target, or TMS_PROVIDER=simulated to run without one")
    return problems


def ignored_in_demo(env: Mapping[str, str], demo: bool) -> list[str]:
    """Names (never values) of real-connector variables that are set but ignored because of demo mode."""
    return [k for k in REAL_CONNECTOR_VARIABLES if demo and (env.get(k) or "").strip()]


def describe_inputs(cs: ConnectorSet) -> dict:
    return {
        "microsoft_graph": {"active": "microsoft_graph" in cs.webhooks, "route": GRAPH_ROUTE},
        "web_form": {"active": "web_form" in cs.webhooks, "route": WEB_FORM_ROUTE},
    }


# --- inbound messages into the pipeline -----------------------------------------------------------
def pipeline_message(msg: InboundMessage, mailbox: str = "") -> tuple[dict, list[IncomingAttachment]]:
    """An InboundMessage as the pipeline's message dict and attachments. Attachments the desk cannot
    store (too large, too many) are left out and named at the end of the body, so the rep sees it."""
    kept, skipped = [], list((msg.raw or {}).get("skipped_attachments") or [])
    for att in msg.attachments:
        if len(att.content) > MAX_ATTACHMENT_BYTES or len(kept) >= MAX_ATTACHMENTS:
            skipped.append(att.name)
            continue
        kept.append(IncomingAttachment(att.name, att.content, att.media_type or "application/octet-stream"))
    body = msg.body_text or ""
    if skipped:
        body += ("\n\n[Quote desk: attachment(s) not stored (too large, too many or not a file): "
                 + ", ".join(str(s) for s in skipped) + "]")
    raw = msg.raw or {}
    message = {
        "from_name": msg.sender_name, "from_email": msg.sender, "to": mailbox or msg.source,
        "subject": msg.subject, "body": body, "received_at": msg.received_at,
        "internet_message_id": raw.get("internetMessageId"), "conversation_id": raw.get("conversationId"),
        "in_reply_to": raw.get("inReplyTo"), "references": raw.get("references"),
        "skipped_attachments": skipped,
    }
    return {k: v for k, v in message.items() if v not in (None, [])}, kept


def ingest(pipeline, msg: InboundMessage, mailbox: str = "") -> str | None:
    """Store and process one inbound message. Returns the request id, or None when it was a duplicate
    still in progress or could not be stored (logged)."""
    message, atts = pipeline_message(msg, mailbox)
    message["received_at"] = msg.received_at.astimezone(timezone.utc).isoformat() if msg.received_at else None
    try:
        res = pipeline.process_request(message, atts, source=msg.source, external_id=msg.external_id,
                                       actor=msg.source)
    except DuplicateInProgress:
        return None
    except IntakeError as e:
        log.warning("inbound %s message %s not stored: %s", msg.source, msg.external_id, e)
        return None
    return res.request_id


def fetch_and_ingest(pipeline, reader, refs: list[EventReference], mailbox: str = "") -> list[str]:
    """Fetch and process without a stored job (kept for scripts and tests). The webhooks do not use
    it: they store an inbound job first (quote_desk/app/inbound.py), so a failed fetch is retried."""
    ids = []
    for ref in refs:
        if pipeline.exists(ref.source, ref.external_id):
            log.info("%s notification for %s: already stored, skipped", ref.source, ref.external_id)
            continue
        try:
            msg = reader.fetch(ref)
        except Exception as e:  # connector or network failure: logged; Graph keeps the mail in the mailbox
            log.warning("%s message %s could not be fetched: %s: %s", ref.source, ref.external_id,
                        type(e).__name__, str(e)[:300])
            continue
        rid = ingest(pipeline, msg, mailbox)
        if rid:
            ids.append(rid)
    return ids


# --- Microsoft Graph subscription upkeep ------------------------------------------------------------
@dataclass
class SubscriptionPlan:
    managed: bool
    reason: str = ""
    notification_url: str = ""


def subscription_plan(cs: ConnectorSet, public_url: str, public_url_set: bool) -> SubscriptionPlan:
    if cs.graph is None:
        return SubscriptionPlan(False, "Microsoft Graph is not configured (GRAPH_* variables)")
    if not public_url_set:
        return SubscriptionPlan(False, "QUOTE_DESK_PUBLIC_URL is not set: Microsoft Graph needs a public "
                                       "HTTPS address to deliver notifications to")
    if not public_url.lower().startswith("https://"):
        return SubscriptionPlan(False, "QUOTE_DESK_PUBLIC_URL is not an https:// address: Microsoft Graph "
                                       "delivers notifications only to HTTPS endpoints")
    return SubscriptionPlan(True, "", public_url.rstrip("/") + GRAPH_ROUTE)


def _now() -> datetime:
    return datetime.now(timezone.utc)


class GraphSubscriptionKeeper:
    """Ensures the Graph mailbox subscription exists and renews it well before it expires.

    The subscription lasts DEFAULT_SUBSCRIPTION_MINUTES (about 6.9 days); it is renewed once it is
    older than `renew_every` (default 24 hours). Every `check_every` seconds each process tries the
    lease; the holder renews when due, or retries after a failure. Failures are logged and stored,
    and the app keeps serving."""
    LEASE = "graph_subscription"

    def __init__(self, sessions, client, notification_url: str, client_state: str, *,
                 renew_every: timedelta = timedelta(hours=24), check_every: float = 1800,
                 lease_seconds: float = 300, now=_now, on_renewed=None, on_checked=None):
        self.sessions, self.client = sessions, client
        self.notification_url, self.client_state = notification_url, client_state
        self.renew_every, self.check_every, self.lease_seconds = renew_every, check_every, lease_seconds
        self.holder = f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:8]}"
        self._now = now
        self.on_renewed = on_renewed  # called after each successful create or renewal (the inbox catch-up)
        self.on_checked = on_checked  # called after every check in run_forever, in every process

    def status(self) -> dict:
        return lease_detail(self.sessions, self.LEASE)

    def run_once(self, *, force: bool = False) -> dict:
        if not acquire_lease(self.sessions, self.LEASE, self.holder, self.lease_seconds):
            return {**self.status(), "skipped": "another process holds the upkeep lease"}
        detail = self.status()
        try:
            last_ok = detail.get("last_ok_at")
            fingerprint = client_state_fingerprint(self.client_state, self.notification_url)
            # Graph never returns a subscription's clientState: only a subscription this app created with
            # the current secret is "attributed". After a rotation (or on the first run after an upgrade)
            # the subscription is deleted and created again so the notifications carry the new secret.
            attributed = detail.get("client_state_fingerprint") == fingerprint
            due = force or not detail.get("ok") or not last_ok or not attributed or \
                self._now() - datetime.fromisoformat(last_ok) >= self.renew_every
            if not due:
                return detail
            sub = self.client.ensure_subscription(self.notification_url, self.client_state, attributed=attributed)
            at = self._now().isoformat(timespec="seconds")
            detail = {"ok": True, "subscription_id": sub.get("id"), "expires": sub.get("expirationDateTime"),
                      "last_ok_at": at, "last_attempt_at": at, "error": None,
                      "client_state_fingerprint": fingerprint}
            log.info("Microsoft Graph subscription %s active until %s", detail["subscription_id"], detail["expires"])
        except Exception as e:  # keep serving; retried at the next check
            detail = {**detail, "ok": False, "last_attempt_at": self._now().isoformat(timespec="seconds"),
                      "error": f"{type(e).__name__}: {str(e)[:300]}"}
            log.warning("Microsoft Graph subscription upkeep failed (the app keeps running, retry in %s s): %s",
                        int(self.check_every), detail["error"])
        finally:
            release_lease(self.sessions, self.LEASE, self.holder, detail)
        if detail.get("ok") and detail.get("last_attempt_at") == detail.get("last_ok_at") and self.on_renewed:
            try:
                self.on_renewed()
            except Exception as e:  # the subscription is fine; the catch-up is retried at the next renewal
                log.warning("after the subscription renewal: %s: %s", type(e).__name__, str(e)[:300])
        return detail

    async def run_forever(self) -> None:
        await asyncio.to_thread(self._check, True)
        while True:
            await asyncio.sleep(self.check_every)
            await asyncio.to_thread(self._check, False)

    def _check(self, force: bool) -> None:
        self.run_once(force=force)
        if self.on_checked:
            try:
                self.on_checked()
            except Exception as e:  # e.g. the database briefly unavailable: the next check tries again
                log.warning("after the subscription check: %s: %s", type(e).__name__, str(e)[:300])
