"""Database: SQLAlchemy 2 models and the engine/session factory.

Postgres in Docker Compose, a SQLite file for a plain local run and for the tests
(QUOTE_DESK_DATABASE_URL). Tables are created at start-up with `create_all` (a table added in a later
version, such as `users`, appears in an existing database this way); see docs/architecture.md for why there
is no migration tool yet.

JSON columns keep the shapes the desk page already consumes (email, attachment views, extraction,
citation checks, assessment with the priced draft). Money is stored as decimal strings, never floats.
"""
from __future__ import annotations

import hashlib
from datetime import UTC, datetime

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
    create_engine,
    event,
    false,
    inspect,
    text,
    true,
    update,
)
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship, sessionmaker


def utcnow() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def iso_now() -> str:
    """UTC timestamp with microseconds, e.g. 2026-12-17T10:00:00.123456Z (sorts as text)."""
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


class Base(DeclarativeBase):
    pass


class Request(Base):
    """One inbound request (email, web form, manual entry or a demo email), as received."""
    __tablename__ = "requests"
    __table_args__ = (UniqueConstraint("source", "external_id", name="uq_request_source_external_id"),)

    id: Mapped[str] = mapped_column(String(40), primary_key=True)  # shown in the desk, e.g. E0004 or R00001
    source: Mapped[str] = mapped_column(String(40), index=True)  # demo, manual, microsoft_graph, web_form ...
    external_id: Mapped[str | None] = mapped_column(String(255))  # id in the source system, for de-duplication
    received_at: Mapped[str] = mapped_column(String(16), index=True)  # "YYYY-MM-DD HH:MM", as the rules expect
    from_name: Mapped[str] = mapped_column(String(255), default="")
    from_email: Mapped[str] = mapped_column(String(320), default="")
    to_addr: Mapped[str] = mapped_column(String(320), default="")
    subject: Mapped[str] = mapped_column(Text, default="")
    body: Mapped[str] = mapped_column(Text, default="")
    message: Mapped[dict] = mapped_column(JSON, default=dict)  # the raw message as received
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    attachments: Mapped[list[StoredAttachment]] = relationship(
        back_populates="request", order_by="StoredAttachment.position", cascade="all, delete-orphan")
    result: Mapped[PipelineResult | None] = relationship(back_populates="request", cascade="all, delete-orphan")


class StoredAttachment(Base):
    """Attachment bytes, kept so the request can be parsed again (new parser, new provider)."""
    __tablename__ = "attachments"
    __table_args__ = (UniqueConstraint("request_id", "position", name="uq_attachment_position"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    request_id: Mapped[str] = mapped_column(ForeignKey("requests.id", ondelete="CASCADE"), index=True)
    position: Mapped[int] = mapped_column(Integer)
    filename: Mapped[str] = mapped_column(String(255))
    content_type: Mapped[str] = mapped_column(String(120), default="application/octet-stream")
    size: Mapped[int] = mapped_column(Integer)
    data: Mapped[bytes] = mapped_column(LargeBinary)

    request: Mapped[Request] = relationship(back_populates="attachments")


class PipelineResult(Base):
    """The pipeline's output for one request: extraction with citations, checks, queue and priced draft.

    `record` holds {email, attachments, extraction, checks, assessment, ai} in the page's shapes
    (assessment includes the bucket, reasons, link to an earlier request and the priced draft with its
    cost lines). `status` is ok, extraction_failed or pipeline_error; `error` says why."""
    __tablename__ = "pipeline_results"

    request_id: Mapped[str] = mapped_column(ForeignKey("requests.id", ondelete="CASCADE"), primary_key=True)
    status: Mapped[str] = mapped_column(String(30), default="ok")
    error: Mapped[str | None] = mapped_column(Text)
    kind: Mapped[str | None] = mapped_column(String(30))  # quote_request, chaser, duplicate ...
    bucket: Mapped[str] = mapped_column(String(30), index=True)
    link_parent: Mapped[str | None] = mapped_column(String(40), index=True)  # earlier request this one belongs to
    record: Mapped[dict] = mapped_column(JSON)
    processed_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    request: Mapped[Request] = relationship(back_populates="result")


class Decision(Base):
    """One entry of the rep decision log (approve, senior approve, escalate, reject, take over, send...).

    `seq` is the entry's place in its request's log, written by the desk's decision step (workflow.py).
    It is unique per request (index uq_decision_seq), so two decisions taken at the same moment on the
    same log cannot both be stored: the second fails and is refused, in any process and on SQLite as
    on Postgres. Rows written before the column existed, and entries the server adds outside the desk
    step (re-pricing), have none."""
    __tablename__ = "decisions"
    __table_args__ = (Index("uq_decision_seq", "request_id", "seq", unique=True),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    seq: Mapped[int | None] = mapped_column(Integer)
    request_id: Mapped[str] = mapped_column(ForeignKey("requests.id", ondelete="CASCADE"), index=True)
    action: Mapped[str] = mapped_column(String(40))
    margin: Mapped[str | None] = mapped_column(String(20))  # decimal string, e.g. "0.14"
    price_eur: Mapped[str | None] = mapped_column(String(30))  # decimal string, computed on the server
    engine_margin: Mapped[str | None] = mapped_column(String(20))  # the draft's margin, to show the change
    # approvals and escalations: 1 - cost / price after rounding (the margin the customer's price really leaves)
    effective_margin: Mapped[str | None] = mapped_column(String(20))
    note: Mapped[str | None] = mapped_column(Text)
    review_seconds: Mapped[int | None] = mapped_column(Integer)
    by_user: Mapped[str] = mapped_column(String(120))
    at: Mapped[str] = mapped_column(String(32), default=iso_now)
    # approvals: a hash of the priced draft approved, so a draft replaced afterwards is not sent on it
    draft_fingerprint: Mapped[str | None] = mapped_column(String(64))
    # sends: the address the email went to (the customer's, or the one the rep typed instead)
    recipient: Mapped[str | None] = mapped_column(String(320))

    def to_page(self) -> dict:
        d = {"action": self.action, "at": self.at, "by": self.by_user}
        for key, value in (("margin", self.margin), ("price", self.price_eur), ("note", self.note),
                           ("review_seconds", self.review_seconds), ("to", self.recipient),
                           ("effective_margin", self.effective_margin)):
            if value is not None:
                d[key] = value
        return d


class OutboundEmail(Base):
    """An email the desk sent (or tried to send): a quote or a clarification."""
    __tablename__ = "outbound_emails"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    request_id: Mapped[str] = mapped_column(ForeignKey("requests.id", ondelete="CASCADE"), index=True)
    kind: Mapped[str] = mapped_column(String(20))  # quote | clarification
    to_addr: Mapped[str] = mapped_column(String(320))
    subject: Mapped[str] = mapped_column(Text)
    body: Mapped[str] = mapped_column(Text)
    state: Mapped[str] = mapped_column(String(20))  # sent | failed
    sender: Mapped[str] = mapped_column(String(80))  # which EmailSender handled it
    reference: Mapped[str | None] = mapped_column(String(255))  # provider message id
    detail: Mapped[str | None] = mapped_column(Text)
    by_user: Mapped[str] = mapped_column(String(120))
    created_at: Mapped[str] = mapped_column(String(32), default=iso_now)

    def to_page(self) -> dict:
        return {"kind": self.kind, "to": self.to_addr, "subject": self.subject, "body": self.body,
                "state": self.state, "sender": self.sender, "at": self.created_at, "detail": self.detail}


def hash_token(token: str) -> str:
    """What is stored for an accept token: its SHA-256, so a copy of the database holds no usable link.
    The token is 32 random bytes, so a plain hash (no salt, no stretching) is enough."""
    return "sha256:" + hashlib.sha256(token.encode("utf-8")).hexdigest()


class Quote(Base):
    """An approved quote sent to the customer. The accept token itself is never stored: the column
    `token` holds hash_token(token) (older databases are converted at start-up, see
    _hash_legacy_tokens). The plain token exists only in the email sent to the customer; `token` on a
    loaded object is the presented token, set by the desk after a lookup or right after sending."""
    __tablename__ = "quotes"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    request_id: Mapped[str] = mapped_column(ForeignKey("requests.id", ondelete="CASCADE"), index=True)
    quote_ref: Mapped[str] = mapped_column(String(60))
    token_hash: Mapped[str] = mapped_column("token", String(100), unique=True, index=True)
    token = None  # not a column: the plain token when known (see the class docstring)
    price_eur: Mapped[str] = mapped_column(String(30))
    cost_eur: Mapped[str] = mapped_column(String(30))
    margin: Mapped[str] = mapped_column(String(20))
    valid_until: Mapped[str | None] = mapped_column(String(10))
    language: Mapped[str] = mapped_column(String(5))
    facts: Mapped[list] = mapped_column(JSON)  # [[label, value], ...] in the customer's language
    approved_by: Mapped[str] = mapped_column(String(120))
    approved_at: Mapped[str] = mapped_column(String(32))
    email_id: Mapped[int | None] = mapped_column(ForeignKey("outbound_emails.id"))
    created_at: Mapped[str] = mapped_column(String(32), default=iso_now)

    acceptance: Mapped[Acceptance | None] = relationship(back_populates="quote")


class Acceptance(Base):
    """The customer's acceptance of a quote (at most one per quote)."""
    __tablename__ = "acceptances"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    quote_id: Mapped[int] = mapped_column(ForeignKey("quotes.id", ondelete="CASCADE"), unique=True)
    at: Mapped[str] = mapped_column(String(32), default=iso_now)
    ip: Mapped[str | None] = mapped_column(String(64))
    user_agent: Mapped[str | None] = mapped_column(String(400))

    quote: Mapped[Quote] = relationship(back_populates="acceptance")


class TmsRecord(Base):
    """The approved quote as handed to the transport management system (TmsRecorder)."""
    __tablename__ = "tms_records"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    request_id: Mapped[str] = mapped_column(ForeignKey("requests.id", ondelete="CASCADE"), index=True)
    quote_id: Mapped[int] = mapped_column(ForeignKey("quotes.id", ondelete="CASCADE"), index=True)
    recorder: Mapped[str] = mapped_column(String(80))
    ok: Mapped[bool] = mapped_column(Boolean)
    # True when the TMS does not take this service and nothing was recorded (ok is then also True)
    skipped: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    # True when the TMS gave no definite answer to a create (GoFreight QuotationMaybeCreated): the record
    # may exist, so a retry needs the rep's confirmation that they checked the TMS first
    maybe_created: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    reference: Mapped[str | None] = mapped_column(String(255))
    detail: Mapped[str | None] = mapped_column(Text)
    payload: Mapped[dict] = mapped_column(JSON)
    created_at: Mapped[str] = mapped_column(String(32), default=iso_now)

    def to_page(self) -> dict:
        return {"recorder": self.recorder, "ok": self.ok, "skipped": bool(self.skipped), "reference": self.reference,
                "detail": self.detail, "maybe_created": bool(self.maybe_created), "at": self.created_at}


class Lease(Base):
    """A short lease on a background job, so only one process runs it at a time (Graph subscription
    upkeep). `detail` keeps the job's last outcome, readable by every process."""
    __tablename__ = "leases"

    name: Mapped[str] = mapped_column(String(60), primary_key=True)
    holder: Mapped[str] = mapped_column(String(120), default="")
    expires_at: Mapped[datetime] = mapped_column(DateTime)
    detail: Mapped[dict] = mapped_column(JSON, default=dict)


class SendClaim(Base):
    """One claim per email the desk is about to send: committed before the sender is called, so two
    workers (or two clicks) cannot send the same quote or clarification twice. The unique constraint
    is the guard: the second insert fails. `key` is "quote" for a quote (one quote email per request,
    whatever approval it is sent on) and "clarification:<n>" for a clarification (n = times the request
    was reopened before; older rows hold the approval id or "clarification"). State: sending (claimed,
    outcome not yet stored), sent. While a claim of a request is `sending`, the desk takes no other
    decision on that request. A failed send deletes its claim, so the rep can send again."""
    __tablename__ = "send_claims"
    __table_args__ = (UniqueConstraint("request_id", "kind", "key", name="uq_send_claim"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    request_id: Mapped[str] = mapped_column(ForeignKey("requests.id", ondelete="CASCADE"), index=True)
    kind: Mapped[str] = mapped_column(String(20))  # quote | clarification
    key: Mapped[str] = mapped_column(String(40))
    state: Mapped[str] = mapped_column(String(20), default="sending")
    by_user: Mapped[str] = mapped_column(String(120))
    created_at: Mapped[str] = mapped_column(String(32), default=iso_now)


class InboundJob(Base):
    """An inbound message to fetch and process (a Microsoft Graph notification, a web form submission,
    or a message found by the Graph catch-up). Stored before the webhook is answered and processed from
    this table, with retries and backoff; unfinished jobs are resumed at start-up.

    state: pending (due at next_attempt_at), running (claimed until lease_until), done, failed (gave up
    after the maximum number of attempts, or the message cannot be stored)."""
    __tablename__ = "inbound_jobs"
    __table_args__ = (UniqueConstraint("source", "external_id", name="uq_inbound_job_source_external_id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    source: Mapped[str] = mapped_column(String(40), index=True)
    external_id: Mapped[str] = mapped_column(String(255))
    resource: Mapped[str] = mapped_column(Text, default="")
    payload: Mapped[dict] = mapped_column(JSON, default=dict)  # the reference's raw data (web form: the submission)
    state: Mapped[str] = mapped_column(String(20), default="pending", index=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    next_attempt_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    lease_until: Mapped[datetime | None] = mapped_column(DateTime)
    last_error: Mapped[str | None] = mapped_column(Text)
    request_id: Mapped[str | None] = mapped_column(String(40))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class AuditEntry(Base):
    """Who did what, when: logins, intake, every decision, sends, TMS records, acceptances."""
    __tablename__ = "audit_log"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    at: Mapped[str] = mapped_column(String(32), default=iso_now, index=True)
    actor: Mapped[str] = mapped_column(String(120))  # a user name, "system" or "customer"
    action: Mapped[str] = mapped_column(String(60))
    request_id: Mapped[str | None] = mapped_column(String(40), index=True)
    detail: Mapped[dict] = mapped_column(JSON, default=dict)

    def to_dict(self) -> dict:
        return {"id": self.id, "at": self.at, "actor": self.actor, "action": self.action,
                "request_id": self.request_id, "detail": self.detail}


class User(Base):
    """A login account made by the admin. The environment admin is not stored here.

    `username_key` is the lower-cased name (unique: names are case-insensitive). `token_version` is part of
    the session cookie: a password reset or a deactivation raises it, which ends that user's sessions."""
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    username: Mapped[str] = mapped_column(String(64))
    username_key: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    password_hash: Mapped[str] = mapped_column(String(255))
    role: Mapped[str] = mapped_column(String(16))  # senior | rep
    active: Mapped[bool] = mapped_column(Boolean, default=True, server_default=true())
    token_version: Mapped[int] = mapped_column(Integer, default=1, server_default="1")
    created_at: Mapped[str] = mapped_column(String(32), default=iso_now)
    updated_at: Mapped[str] = mapped_column(String(32), default=iso_now)

    def public(self) -> dict:
        return {"id": self.id, "username": self.username, "role": self.role, "active": bool(self.active),
                "created_at": self.created_at, "updated_at": self.updated_at}


def make_engine(url: str):
    kwargs = {"future": True, "pool_pre_ping": True}
    if url.startswith("sqlite"):
        kwargs["connect_args"] = {"check_same_thread": False}
    engine = create_engine(url, **kwargs)
    if url.startswith("sqlite"):
        @event.listens_for(engine, "connect")
        def _sqlite_pragmas(conn, _record):  # foreign keys on, better concurrency for a local run
            cur = conn.cursor()
            cur.execute("PRAGMA foreign_keys=ON")
            cur.execute("PRAGMA journal_mode=WAL")
            cur.close()
    return engine


def make_sessionmaker(engine):
    return sessionmaker(engine, expire_on_commit=False, future=True)


def create_tables(engine) -> None:
    Base.metadata.create_all(engine)
    _add_missing_columns(engine)
    _add_missing_indexes(engine)
    _hash_legacy_tokens(engine)


def _add_missing_columns(engine) -> None:
    """There is no migration tool. A database created before a column existed gets it added here at
    start-up (plain `ALTER TABLE ... ADD COLUMN`, valid on SQLite and Postgres). Only columns listed in
    ADDED_COLUMNS, each with a constant default, so existing rows are filled in."""
    insp = inspect(engine)
    for table, column, ddl in ADDED_COLUMNS:
        if table in insp.get_table_names() and column not in {c["name"] for c in insp.get_columns(table)}:
            with engine.begin() as conn:
                conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}"))


# (table, column, column definition) for columns added after the first release
ADDED_COLUMNS = [("tms_records", "skipped", "BOOLEAN NOT NULL DEFAULT false"),
                 ("tms_records", "maybe_created", "BOOLEAN NOT NULL DEFAULT false"),
                 ("decisions", "seq", "INTEGER"),
                 ("decisions", "draft_fingerprint", "VARCHAR(64)"),
                 ("decisions", "recipient", "VARCHAR(320)"),
                 ("decisions", "effective_margin", "VARCHAR(20)")]
# (index name, table, columns) for unique indexes added after the first release; created with
# CREATE UNIQUE INDEX IF NOT EXISTS (SQLite and Postgres). Existing rows have NULL there, and NULLs never
# collide in a unique index on either database.
ADDED_UNIQUE_INDEXES = [("uq_decision_seq", "decisions", "request_id, seq")]


def _add_missing_indexes(engine) -> None:
    insp = inspect(engine)
    for name, table, columns in ADDED_UNIQUE_INDEXES:
        if table in insp.get_table_names():
            with engine.begin() as conn:
                conn.execute(text(f"CREATE UNIQUE INDEX IF NOT EXISTS {name} ON {table} ({columns})"))


def _hash_legacy_tokens(engine) -> None:
    """Databases from before token hashing hold plain accept tokens in quotes.token: replace each with
    its hash, so the links already sent keep working and no plain token stays stored. Idempotent."""
    if "quotes" not in inspect(engine).get_table_names():
        return
    with engine.begin() as conn:
        rows = conn.execute(text("SELECT id, token FROM quotes WHERE token NOT LIKE 'sha256:%'")).all()
        for quote_id, token in rows:
            conn.execute(text("UPDATE quotes SET token = :h WHERE id = :id"),
                         {"h": hash_token(token), "id": quote_id})


def acquire_lease(sessions, name: str, holder: str, seconds: float) -> bool:
    """Take the lease `name` for `seconds` when it is free, expired or already ours. Atomic on SQLite and
    Postgres (one conditional UPDATE, or an INSERT that fails on the primary key)."""
    from datetime import timedelta
    now = utcnow()
    until = now + timedelta(seconds=seconds)
    with sessions() as s:
        res = s.execute(update(Lease).where(Lease.name == name, (Lease.expires_at < now) | (Lease.holder == holder))
                        .values(holder=holder, expires_at=until))
        if res.rowcount == 1:
            s.commit()
            return True
        if s.get(Lease, name) is not None:
            s.rollback()
            return False
        s.add(Lease(name=name, holder=holder, expires_at=until, detail={}))
        try:
            s.commit()
            return True
        except IntegrityError:
            s.rollback()
            return False


def release_lease(sessions, name: str, holder: str, detail: dict | None = None) -> None:
    with sessions() as s:
        lease = s.get(Lease, name)
        if lease is None or lease.holder != holder:
            return
        lease.expires_at = utcnow()
        if detail is not None:
            lease.detail = detail
        s.commit()


def lease_detail(sessions, name: str) -> dict:
    with sessions() as s:
        lease = s.get(Lease, name)
        return dict(lease.detail or {}) if lease else {}
