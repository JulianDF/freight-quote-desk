"""What the route modules share: the objects main.create_app builds once at start-up."""
from __future__ import annotations

from dataclasses import dataclass, field

from quote_desk import config
from quote_desk.connectors import ConnectorSet

from . import auth
from .db import AuditEntry
from .inbound import InboundJobs
from .pipeline import Pipeline
from .workflow import Desk


@dataclass
class AppContext:
    settings: config.AppSettings
    sessions: object  # sqlalchemy sessionmaker
    pipeline: Pipeline
    desk: Desk
    connectors: ConnectorSet
    email_sender: object
    tms_recorder: object
    jobs: InboundJobs
    creds: auth.Credentials
    limiter: auth.RateLimiter
    password_mark: str  # fingerprint of the password kept in each session (see main.create_app)
    simulated: dict = field(default_factory=dict)
    ignored: list = field(default_factory=list)
    plan: object = None  # integrations.subscription_plan(...)
    keeper: object = None  # integrations.GraphSubscriptionKeeper, when the subscription is managed

    def signed_in(self, session) -> bool:
        return session.get("user") == self.creds.user and session.get("pw") == self.password_mark


def audit(s, actor, action, request_id=None, **detail) -> None:
    s.add(AuditEntry(actor=actor, action=action, request_id=request_id, detail=detail))
