"""Builds the connectors the environment asks for, falling back to simulated ones."""
from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass, field

from . import gofreight, microsoft_graph, smtp_email, tms_generic, web_form
from .base import (ConnectorNotConfigured, EmailSender, InboundWebhook, MailboxReader, RecordResult,
                   TmsRecorder, clean)
from .simulated import SimulatedEmailSender, SimulatedMailbox, SimulatedTms


@dataclass
class ConnectorSet:
    webhooks: dict[str, InboundWebhook] = field(default_factory=dict)  # real inbound webhooks by source
    readers: dict[str, MailboxReader] = field(default_factory=dict)  # includes "simulated" in demo mode
    email_sender: EmailSender | None = None
    tms: TmsRecorder | None = None
    simulated: dict[str, bool] = field(default_factory=dict)  # mailbox / email / tms -> is simulated
    graph: microsoft_graph.GraphClient | None = None  # for subscription management
    mailbox_simulator: SimulatedMailbox | None = None

    @property
    def demo_mode(self) -> bool:
        return all(self.simulated.values()) and bool(self.simulated)

    def describe(self) -> dict[str, str]:
        """Human-readable status per slot, safe to show in a settings page (no secrets)."""
        return {
            "mailbox": "simulated" if self.simulated.get("mailbox") else "microsoft_graph",
            "web_form": "enabled" if "web_form" in self.webhooks else "disabled (no secret)",
            "email": "simulated" if self.simulated.get("email") else self.email_sender.__class__.__name__,
            "tms": "simulated" if self.simulated.get("tms") else (getattr(self.tms, "name", None)
                                                                  or self.tms.__class__.__name__),
        }


def build_connectors(env: Mapping[str, str] | None = None) -> ConnectorSet:
    env = os.environ if env is None else env
    cs = ConnectorSet()
    state_dir = clean(env, "DEMO_STATE_DIR") or None

    graph = microsoft_graph.from_env(env)
    if graph:
        client, hook, reader, graph_sender = graph
        cs.graph, cs.webhooks[microsoft_graph.SOURCE], cs.readers[microsoft_graph.SOURCE] = client, hook, reader
        cs.simulated["mailbox"] = False
    else:
        cs.mailbox_simulator = SimulatedMailbox()
        cs.readers["simulated"] = cs.mailbox_simulator
        cs.simulated["mailbox"] = True
        graph_sender = None

    form = web_form.from_env(env)
    if form:
        cs.webhooks[web_form.SOURCE], cs.readers[web_form.SOURCE] = form

    choice = clean(env, "EMAIL_SENDER").lower()
    smtp = smtp_email.from_env(env)
    if choice not in ("", "smtp", "graph", "simulated"):
        raise ConnectorNotConfigured("EMAIL_SENDER must be smtp, graph or simulated")
    if choice == "smtp" and not smtp or choice == "graph" and not graph_sender:
        raise ConnectorNotConfigured(f"EMAIL_SENDER={choice} but its variables are empty")
    if choice == "simulated":
        sender = None
    elif choice == "graph":
        sender = graph_sender
    else:
        sender = smtp or graph_sender
    cs.email_sender = sender or SimulatedEmailSender(state_dir)
    cs.simulated["email"] = sender is None

    tms = build_tms(env)
    cs.tms = tms or SimulatedTms(state_dir)
    cs.simulated["tms"] = tms is None
    return cs


TMS_PROVIDERS = ("gofreight", "webhook", "file")


class FallbackTmsRecorder:
    """GoFreight first; a quote it skips (a service it does not cover) goes to the fallback target(s)."""

    def __init__(self, primary: gofreight.GoFreightTmsRecorder, fallback: TmsRecorder | None) -> None:
        self.primary, self.fallback = primary, fallback
        self.name = "gofreight" + (f", fallback {_tms_name(fallback)}" if fallback else "")

    def record_quote(self, quote: dict) -> RecordResult:
        result = self.primary.record_quote(quote)
        if not result.skipped or self.fallback is None:
            return result
        res = self.fallback.record_quote(quote)
        return RecordResult(ok=res.ok, reference=res.reference, duplicate=res.duplicate, skipped=res.skipped,
                            detail=f"{result.detail}; recorded by {_tms_name(self.fallback)} instead"
                                   + (f" ({res.detail})" if res.detail else ""))


def _tms_name(rec: TmsRecorder) -> str:
    names = {"WebhookTmsRecorder": "webhook", "FileExportRecorder": "file export",
             "CompositeTmsRecorder": "webhook and file export"}
    return getattr(rec, "name", None) or names.get(type(rec).__name__, type(rec).__name__)


def build_tms(env: Mapping[str, str]) -> TmsRecorder | None:
    """The TMS recorder for TMS_PROVIDER (empty, or a comma-separated list of gofreight, webhook, file).

    Empty: every target whose variables are set (before GoFreight existed this was webhook and file).
    A list: exactly those targets, each must be configured. With gofreight among the targets, GoFreight
    records the quotes it supports and the webhook and/or file export take the others (fallback);
    without gofreight, every quote goes to each listed target. None means simulated."""
    raw = clean(env, "TMS_PROVIDER").lower()
    wanted = [p.strip() for p in raw.split(",") if p.strip()]
    unknown = [p for p in wanted if p not in TMS_PROVIDERS]
    if unknown:
        raise ConnectorNotConfigured(f"TMS_PROVIDER: unknown target(s) {', '.join(unknown)}; "
                                     "use gofreight, webhook and/or file")
    url, secret, export = clean(env, "TMS_WEBHOOK_URL"), clean(env, "TMS_WEBHOOK_SECRET"), clean(env, "TMS_EXPORT_DIR")
    gf = gofreight.from_env(env) if not wanted or "gofreight" in wanted else None
    if not wanted:
        wanted = [name for name, on in (("gofreight", gf is not None), ("webhook", bool(url and secret)),
                                        ("file", bool(export))) if on]
    missing = {"gofreight": gf is None and "GOFREIGHT_API_TOKEN",
               "webhook": not (url and secret) and "TMS_WEBHOOK_URL and TMS_WEBHOOK_SECRET",
               "file": not export and "TMS_EXPORT_DIR"}
    for name in wanted:
        if missing[name]:
            raise ConnectorNotConfigured(f"TMS_PROVIDER includes {name} but {missing[name]} is empty")
    generic: list[TmsRecorder] = []
    if "webhook" in wanted:
        generic.append(tms_generic.WebhookTmsRecorder(url, secret))
    if "file" in wanted:
        generic.append(tms_generic.FileExportRecorder(export))
    other = None if not generic else generic[0] if len(generic) == 1 else tms_generic.CompositeTmsRecorder(generic)
    if "gofreight" in wanted:
        return FallbackTmsRecorder(gf, other)
    return other
