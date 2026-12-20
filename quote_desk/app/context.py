"""What the route modules share: the objects main.create_app builds once at start-up."""
from __future__ import annotations

from dataclasses import dataclass, field

from quote_desk import config
from quote_desk.connectors import ConnectorSet

from . import accounts, auth
from .db import AuditEntry, User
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
    accounts: accounts.Accounts | None = None

    def principal(self, session) -> accounts.Principal | None:
        """Who the session belongs to, or None when it is not valid (any more). The environment admin's
        session carries the password fingerprint; a stored user's carries the account id and token
        version, checked against the database on every request (so a deactivation, a password reset or a
        deletion ends the session at once, and a role change applies at once)."""
        name, uid = session.get("user"), session.get("uid")
        if not name:
            return None
        if uid is None:
            if name == self.creds.user and session.get("pw") == self.password_mark:
                return accounts.Principal(self.creds.user, accounts.ROLE_ADMIN)
            return None
        if not isinstance(uid, int) or isinstance(uid, bool):
            return None
        with self.sessions() as s:
            row = s.get(User, uid)
            if (row is None or not row.active or row.username != name
                    or row.token_version != session.get("tv")
                    or row.username_key == self.creds.user.casefold()):
                return None
            return accounts.Principal(row.username, row.role, row.id)

    def signed_in(self, session) -> bool:
        return self.principal(session) is not None


def audit(s, actor, action, request_id=None, **detail) -> None:
    s.add(AuditEntry(actor=actor, action=action, request_id=request_id, detail=detail))
