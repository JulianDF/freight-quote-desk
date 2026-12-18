"""Ports: the two outputs the server application calls on approval.

The types are the connectors package's own (`quote_desk/connectors/base.py`), re-exported here so the
app and the connectors share one set: `EmailSender`, `TmsRecorder`, `SendResult`, `RecordResult`.
The simulated versions are `quote_desk/connectors/simulated.py`'s (`SimulatedTmsRecorder` is the
same class as `SimulatedTms`). At start-up the app picks real or simulated connectors with
`quote_desk.connectors.build_connectors` (see `quote_desk/app/integrations.py`).

The app records every call in the database itself (outbound_emails, tms_records, audit_log), whatever
the implementation, so in demo mode and in the tests nothing leaves the server.

EmailSender.send(to, subject, body_text, *, reply_to_external_id=None, html=None) -> SendResult
    Send one plain-text email. Return ok=False with a detail on a refusal; raising is also handled
    (the send is recorded as failed and the rep sees the error). Called only after a recorded approval
    by a logged-in user (quotes) or a rep's explicit send (clarification emails).

TmsRecorder.record_quote(quote: dict) -> RecordResult
    Record one approved, sent quote. `quote` has: quote_id, request_id, customer {name, email}, service,
    origin, destination, pickup_date, currency, cost_eur, price_eur, margin (decimal strings),
    valid_until, approved_by, approved_at, accept_url, cost_lines [{label, amount_eur, sheet, row,
    valid_from, valid_to, basis}], shipment {port_of_loading, port_of_discharge, incoterm, pieces,
    weight_kg, volume_cbm, containers}. Should be idempotent on quote_id. RecordResult.skipped means the
    target does not take this kind of quote (the GoFreight connector for non-ocean services).
"""
from __future__ import annotations

from quote_desk.connectors.base import EmailSender, RecordResult, SendResult, TmsRecorder
from quote_desk.connectors.simulated import SimulatedEmailSender, SimulatedTms

SimulatedTmsRecorder = SimulatedTms

_NAMES = {"SimulatedEmailSender": "simulated", "SimulatedTms": "simulated", "SmtpEmailSender": "smtp",
          "GraphEmailSender": "microsoft_graph", "WebhookTmsRecorder": "tms_webhook",
          "FileExportRecorder": "tms_file_export", "CompositeTmsRecorder": "tms_webhook+file_export"}


def describe(port) -> str:
    """A short, secret-free name for a connector object (shown in the desk and in /api/status)."""
    return getattr(port, "name", None) or _NAMES.get(type(port).__name__) or type(port).__name__


def is_simulated(port) -> bool:
    return bool(getattr(port, "simulated", False)) or type(port).__name__.lower().startswith("simulated")


__all__ = ["EmailSender", "TmsRecorder", "SendResult", "RecordResult", "SimulatedEmailSender",
           "SimulatedTms", "SimulatedTmsRecorder", "describe", "is_simulated"]
