"""Pipeline service: an incoming request is stored, parsed, extracted, checked, linked, priced and queued.

    parse attachments -> extract_request (AI, cited fields) -> citation check -> link to stored requests
    -> rules.assess (queue rules and deterministic pricing from the rate sheets) -> stored result

The request is always stored first. A missing provider, a model failure or a pricing error never
loses it: the result is stored with status extraction_failed or pipeline_error, the reason is shown
to the rep, and `reprocess` runs it again later. The model never sets a price.
"""
from __future__ import annotations

import json
import logging
import re
import tempfile
from collections.abc import Callable, Iterable
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from quote_desk import citations, config, providers, render, rules
from quote_desk.citations import REPLY_MARK
from quote_desk.extract import extract_request
from quote_desk.parse import ParsedAttachment, attachment_path, parse_attachment
from quote_desk.schema import Extraction

from .db import AuditEntry, Decision, PipelineResult, Request, StoredAttachment, utcnow
from .workflow import REOPENED, ActionRefused

log = logging.getLogger("quote_desk.pipeline")

MAX_ATTACHMENT_BYTES = 15 * 1024 * 1024
MAX_ATTACHMENTS = 20
MAX_FILENAME_BYTES = 200  # a file name is limited to 255 BYTES on most file systems, not characters
STALE_AFTER_SECONDS = 600  # a stored request with no result after this long was left by a crash: run it again

# extractor(email, parsed attachments, attachment files) -> extract_request's result dict
Extractor = Callable[[dict, list[ParsedAttachment], list[Path]], dict]


@dataclass
class IncomingAttachment:
    filename: str
    content: bytes
    content_type: str = "application/octet-stream"


class IntakeError(ValueError):
    """The message cannot be stored (bad shape, too large). Nothing was stored."""


class DuplicateInProgress(IntakeError):
    """The same (source, external_id) was stored a moment ago and is still being processed."""


def live_extractor(settings: config.LLMSettings, provider: providers.Provider | None = None) -> Extractor:
    """Extraction through the configured provider. The provider is built per call, so a missing key
    becomes a per-request reason instead of a start-up failure."""
    def run(email: dict, atts: list[ParsedAttachment], files: list[Path]) -> dict:
        return extract_request(email, atts, provider=provider or providers.get_provider(settings),
                               settings=settings, files=files, use_cache=False)
    return run


_UNSAFE = re.compile(r"[\x00-\x1f\x7f/\\:*?\"<>|]+")


def _fit_bytes(name: str) -> str:
    """The last MAX_FILENAME_BYTES bytes of `name` (keeps the extension), on a character boundary."""
    raw = name.encode("utf-8")
    if len(raw) <= MAX_FILENAME_BYTES:
        return name
    return raw[-MAX_FILENAME_BYTES:].decode("utf-8", "ignore").lstrip(" .") or "attachment"


def safe_filename(name: str | None, position: int) -> str:
    base = _UNSAFE.sub("_", Path(str(name or "")).name).strip(" .")
    return _fit_bytes(base or f"attachment-{position + 1}")


def normalise_received(value) -> str:
    """'YYYY-MM-DD HH:MM' (what the rules read). Aware times are converted to UTC; empty means now."""
    if value in (None, ""):
        dt = datetime.now(UTC)
    elif isinstance(value, datetime):
        dt = value
    else:
        try:
            dt = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
        except ValueError as e:
            raise IntakeError(f"received_at is not an ISO date and time: {value!r}") from e
    if dt.tzinfo is not None:
        # The rules read the UTC date and time. A server in another time zone, or a customer writing at
        # night, can therefore see a different calendar date than the sender's; naive times (no offset)
        # are taken as already UTC.
        dt = dt.astimezone(UTC).replace(tzinfo=None)
    return dt.strftime("%Y-%m-%d %H:%M")


@contextmanager
def materialise(attachments: Iterable[StoredAttachment]):
    """Write stored attachment bytes to a temporary folder (the parser and page renderer read files)."""
    with tempfile.TemporaryDirectory(prefix="quote-desk-") as tmp:
        paths = []
        for att in attachments:
            folder = Path(tmp) / str(att.position)
            folder.mkdir()
            path = folder / _fit_bytes(att.filename)  # old rows may hold a name that is too long
            path.write_bytes(att.data)
            paths.append(path)
        yield paths


# Message headers kept from the source and passed to the rules, which link a reply to the request it
# answers on them (rules.link_emails: in_reply_to / references against message_id / internet_message_id).
THREAD_KEYS = ("message_id", "internet_message_id", "in_reply_to", "references")
LATER_REPLIES = "later_replies"  # Request.message key: customer replies merged into a reopened request


def email_dict(req: Request) -> dict:
    """The email in the shape the rules, citation check and page expect. A reopened request that took in
    the customer's later reply (Pipeline.reprocess) has the reply appended to its body, clearly marked."""
    msg = dict(req.message or {})
    email = {
        "email_id": req.id, "received_at": req.received_at, "from_name": req.from_name,
        "from_email": req.from_email, "to": req.to_addr or msg.get("to", ""), "subject": req.subject,
        "body": req.body + "".join(_reply_section(r) for r in msg.get(LATER_REPLIES) or []),
        "attachments": msg.get("attachments") or [a.filename for a in req.attachments],
    }
    email.update({k: msg[k] for k in THREAD_KEYS if msg.get(k)})
    if msg.get(LATER_REPLIES):
        email["later_replies"] = [r.get("id") for r in msg[LATER_REPLIES]]
    return email


def _reply_section(reply: dict) -> str:
    return (f"\n\n{REPLY_MARK} (request {reply.get('id')}, received {reply.get('received_at')}, "
            f"from {reply.get('from_email') or 'unknown sender'}): this is later information; where it differs "
            f"from the message above, it replaces it -----\nSubject: {reply.get('subject') or ''}\n\n"
            f"{reply.get('body') or ''}")


def _not_run_result(email: dict, atts: list[ParsedAttachment], reason: str) -> dict:
    ex = Extraction(email_id=email["email_id"], kind="quote_request", language="en",
                    unreadable_reason=f"AI extraction did not run: {reason}").model_dump()
    return {"extraction": ex, "checks": citations.check(ex, email, atts), "final_model": None,
            "attempts": [], "escalated": False}


def _fallback_assessment(email_id: str, reason: str) -> dict:
    return {"email_id": email_id, "bucket": rules.SENIOR, "rule": f"needs attention: {reason}",
            "missing": [], "senior_reasons": [reason], "derived": [], "warnings": [], "draft": None,
            "clarification": None, "service": None, "link": None, "missing_labels": []}


def _ai_summary(result: dict) -> dict | None:
    if not result.get("attempts"):
        return None
    return render._ai_summary({"final_model": result.get("final_model"), "escalated": result.get("escalated"),
                               "attempts": result["attempts"]})


class Pipeline:
    def __init__(self, sessions: sessionmaker, extractor: Extractor | None):
        self.sessions = sessions
        self.extractor = extractor

    # --- intake --------------------------------------------------------------------------
    def process_request(self, message: dict, attachments: list[IncomingAttachment] | None = None, *,
                        source: str = "manual", external_id: str | None = None,
                        actor: str = "system") -> PipelineResult:
        """Store one request and run the pipeline on it. Returns the stored result.

        message: from_name, from_email, to, subject, body, received_at (optional, ISO; default now).
        A request already stored for the same (source, external_id) is returned as it is."""
        attachments = list(attachments or [])
        if len(attachments) > MAX_ATTACHMENTS:
            raise IntakeError(f"at most {MAX_ATTACHMENTS} attachments per request")
        for att in attachments:
            if len(att.content) > MAX_ATTACHMENT_BYTES:
                raise IntakeError(f"attachment {att.filename!r} is larger than "
                                  f"{MAX_ATTACHMENT_BYTES // (1024 * 1024)} MB")
        received = normalise_received(message.get("received_at"))
        for attempt in range(5):
            try:
                return self._store_and_run(message, attachments, received, source, external_id, actor)
            except IntegrityError:
                # Another worker stored the same (source, external_id), or took the same new id, at the
                # same moment. A duplicate returns the stored result; otherwise try the next id.
                if external_id and self.exists(source, external_id):
                    existing = self.find(source, external_id)
                    if existing is None:
                        raise DuplicateInProgress(f"{source} {external_id} is already being processed") from None
                    return existing
                if attempt == 4:
                    raise
        raise AssertionError("unreachable")

    def exists(self, source: str, external_id: str) -> bool:
        """True when the request is stored and has a result, or is still being processed. A stored
        request that never got a result and is older than STALE_AFTER_SECONDS (a crash) does not count:
        the next delivery runs it again."""
        with self.sessions() as s:
            req = s.scalar(select(Request).where(Request.source == source, Request.external_id == external_id))
            return req is not None and (req.result is not None or not self._stale(req))

    @staticmethod
    def _stale(req: Request) -> bool:
        return (utcnow() - req.created_at).total_seconds() > STALE_AFTER_SECONDS

    def recover_stale(self, actor: str = "system") -> list[str]:
        """Run again every stored request that has no result and is older than STALE_AFTER_SECONDS (the
        process died between storing and finishing). Call at start-up. Returns the request ids."""
        with self.sessions() as s:
            ids = [r.id for r in s.scalars(select(Request).where(~Request.result.has())) if self._stale(r)]
        for rid in ids:
            log.warning("request %s was stored without a result: processing it again", rid)
            self._run(rid, actor)
        return ids

    def find(self, source: str, external_id: str) -> PipelineResult | None:
        """The stored result for (source, external_id), or None. Used to skip repeated notifications."""
        with self.sessions() as s:
            req = s.scalar(select(Request).where(Request.source == source, Request.external_id == external_id))
            return req.result if req is not None else None

    def _store_and_run(self, message, attachments, received, source, external_id, actor) -> PipelineResult:
        with self.sessions() as s:
            if external_id:
                dup = s.scalar(select(Request).where(Request.source == source, Request.external_id == external_id))
                if dup is not None:
                    if dup.result is None:
                        if not self._stale(dup):
                            raise DuplicateInProgress(f"{source} {external_id} is already being processed")
                        dup_id = dup.id  # left by a crash: run it again instead of failing for ever
                    else:
                        return dup.result
                    log.warning("request %s was stored without a result: processing it again", dup_id)
                    return self._run(dup_id, actor)
            same = self._same_message(s, source, message.get("internet_message_id"))
            if same is not None:
                # The same email under another source id (Graph ids stored before the switch to immutable
                # ids differ for the same message): never a second request.
                if same.result is None and not self._stale(same):
                    raise DuplicateInProgress(f"{source} message {message.get('internet_message_id')} "
                                              "is already being processed")
                log.info("%s %s: same internetMessageId as request %s, not stored again", source, external_id,
                         same.id)
                if same.result is not None:
                    return same.result
                return self._run(same.id, actor)
            req = Request(
                id=self._next_id(s), source=source, external_id=external_id, received_at=received,
                from_name=str(message.get("from_name") or "")[:255],
                from_email=str(message.get("from_email") or "")[:320],
                to_addr=str(message.get("to") or "")[:320], subject=str(message.get("subject") or ""),
                body=str(message.get("body") or ""),
                message={k: v for k, v in message.items() if k != "attachments"} | {
                    "attachments": [safe_filename(a.filename, i) for i, a in enumerate(attachments)]},
            )
            for i, att in enumerate(attachments):
                req.attachments.append(StoredAttachment(
                    position=i, filename=safe_filename(att.filename, i),
                    content_type=(att.content_type or "application/octet-stream")[:120],
                    size=len(att.content), data=att.content))
            s.add(req)
            s.add(AuditEntry(actor=actor, action="request_received", request_id=req.id,
                             detail={"source": source, "attachments": len(attachments)}))
            s.commit()
            request_id = req.id
        return self._run(request_id, actor)

    @staticmethod
    def _same_message(s: Session, source: str, internet_message_id) -> Request | None:
        """A request of `source` already stored for this RFC 5322 Message-ID (Graph: internetMessageId)."""
        if not internet_message_id or not isinstance(internet_message_id, str):
            return None
        return s.scalar(select(Request).where(
            Request.source == source,
            Request.message["internet_message_id"].as_string() == internet_message_id).limit(1))

    def reprocess(self, request_id: str, actor: str = "system", guard=None) -> PipelineResult:
        """Run the pipeline again. When the request was reopened after the customer replied (the last desk
        decision is "reopened"), the linked replies are taken in first (merge_replies), so the extraction
        reads the original message and the later information together.

        `guard(session)`, when given, runs first in the transaction that stores the result (never during
        the model call) and may raise ActionRefused to drop the result: the desk passes
        Desk.lock_for_reprocess, so a decision taken since the run began wins over the re-run."""
        with self.sessions() as s:
            if s.get(Request, request_id) is None:
                raise KeyError(request_id)
            last = s.scalar(select(Decision.action).where(Decision.request_id == request_id)
                            .order_by(Decision.id.desc()).limit(1))
        if last == REOPENED:
            self.merge_replies(request_id, actor)
        return self._run(request_id, actor, guard)

    def merge_replies(self, request_id: str, actor: str = "system") -> list[str]:
        """Take the customer's linked replies into a reopened request: each reply's text is kept in
        `message["later_replies"]` (email_dict appends it to the body, marked as later information) and
        its attachments are copied after the request's own, renamed when a name is already taken, so
        every citation names one source the citation check can read. Each reply is merged once.
        The original message and the reply's own request are kept as they are. Returns the merged ids."""
        with self.sessions() as s:
            req = s.get(Request, request_id)
            message = dict(req.message or {})
            done = {r.get("id") for r in message.get(LATER_REPLIES) or []}
            replies = []
            for res in s.scalars(select(PipelineResult).where(PipelineResult.link_parent == request_id)):
                link = ((res.record or {}).get("assessment") or {}).get("link") or {}
                if link.get("type") == "reply" and res.request_id not in done:
                    replies.append(res.request)
            if not replies:
                return []
            replies.sort(key=lambda r: (r.received_at, r.id))
            names = {a.filename for a in req.attachments}
            files = list(message.get("attachments") or [a.filename for a in req.attachments])
            later = list(message.get(LATER_REPLIES) or [])
            position = max((a.position for a in req.attachments), default=-1) + 1
            for reply in replies:
                copied = []
                for att in reply.attachments:
                    name = att.filename
                    if name in names:
                        name = safe_filename(f"reply-{reply.id}-{att.filename}", position)
                    n = 2
                    while name in names:  # still taken: number it
                        name = safe_filename(f"reply-{reply.id}-{n}-{att.filename}", position)
                        n += 1
                    names.add(name)
                    req.attachments.append(StoredAttachment(position=position, filename=name,
                                                            content_type=att.content_type, size=att.size,
                                                            data=att.data))
                    files.append(name)
                    copied.append(name)
                    position += 1
                later.append({"id": reply.id, "received_at": reply.received_at, "from_email": reply.from_email,
                              "subject": reply.subject, "body": reply.body, "attachments": copied})
            req.message = {**message, LATER_REPLIES: later, "attachments": files}
            merged = [r.id for r in replies]
            s.add(AuditEntry(actor=actor, action="replies_merged", request_id=request_id,
                             detail={"replies": merged}))
            s.commit()
            return merged

    @staticmethod
    def _load(s: Session, request_id: str) -> tuple[Request, list[StoredAttachment]]:
        """The request and its attachments, fully loaded, so they can be used after the session closes."""
        req = s.get(Request, request_id)
        if req is None:
            raise KeyError(request_id)
        stored = list(req.attachments)
        for att in stored:
            _ = att.data  # load the bytes now
        return req, stored

    def reprice(self, request_id: str, as_of, actor: str = "system") -> PipelineResult:
        """Price the stored extraction again on `as_of` (today), from the rate sheets in use now. The
        extraction is kept (no model call); the citation check and queue rules run again. Raises
        RuntimeError when the rules fail (for example no rate sheets), leaving the stored result as it was."""
        with self.sessions() as s:
            req, stored = self._load(s, request_id)
            if req.result is None:
                raise KeyError(request_id)
            record = dict(req.result.record)
        email, ex = record["email"], record["extraction"]
        with materialise(stored) as files:
            atts = [parse_attachment(p) for p in files]  # never raises: a bad file is an unreadable attachment
        checks = citations.check(ex, email, atts)
        link = (record.get("assessment") or {}).get("link")
        try:
            assessment = rules.assess(ex, checks, email, atts, link, as_of=as_of).to_dict()
        except Exception as e:
            raise RuntimeError(f"pricing or queue rules failed: {type(e).__name__}: {str(e)[:300]}") from e
        with self.sessions() as s:
            res = s.get(PipelineResult, request_id)
            res.record = {**record, "checks": checks, "assessment": assessment, "repriced_on": as_of.isoformat()}
            res.bucket = assessment["bucket"]
            res.link_parent = (assessment.get("link") or {}).get("parent")
            res.processed_at = datetime.now(UTC).replace(tzinfo=None)
            draft = assessment.get("draft") or {}
            s.add(AuditEntry(actor=actor, action="request_repriced", request_id=request_id,
                             detail={"as_of": as_of.isoformat(), "bucket": res.bucket,
                                     "price_eur": draft.get("price_eur"), "valid_until": draft.get("valid_until")}))
            s.commit()
            return res

    def _next_id(self, s: Session) -> str:
        ids = s.scalars(select(Request.id).where(Request.id.like("R%"))).all()
        numbers = [int(i[1:]) for i in ids if i[1:].isdigit()]
        return f"R{(max(numbers) + 1) if numbers else 1:05d}"

    def _run(self, request_id: str, actor: str, guard=None) -> PipelineResult:
        """Run the pipeline and store the result. Whatever goes wrong inside (a damaged attachment, a
        full disk, a bug), the request ends with a visible `pipeline_error` result and is never left
        without one, so it shows on the desk and `reprocess` can run it again."""
        try:
            return self._run_steps(request_id, actor, guard)
        except (KeyError, ActionRefused):
            raise
        except Exception as e:
            log.exception("request %s: pipeline failed", request_id)
            reason = f"processing failed: {type(e).__name__}: {str(e)[:300]}"
            return self._store_failure(request_id, reason, actor, guard)

    def _store_failure(self, request_id: str, reason: str, actor: str, guard=None) -> PipelineResult:
        with self.sessions() as s:
            if guard is not None:
                guard(s)
            req = s.get(Request, request_id)
            email = email_dict(req)
            result = _not_run_result(email, [], reason)
            ex = Extraction.model_validate(result["extraction"]).model_dump()
            ex["email_id"] = request_id
            record = {"email": email, "attachments": [], "extraction": ex, "checks": result["checks"],
                      "assessment": _fallback_assessment(request_id, reason), "ai": None}
            res = req.result or PipelineResult(request_id=request_id)
            res.status, res.error, res.kind, res.record = "pipeline_error", reason, ex.get("kind"), record
            res.bucket = record["assessment"]["bucket"]
            res.link_parent = None
            res.processed_at = utcnow()
            if req.result is None:
                s.add(res)
            s.add(AuditEntry(actor=actor, action="request_processed", request_id=request_id,
                             detail={"status": "pipeline_error", "bucket": res.bucket, "error": reason,
                                     "model": None}))
            s.commit()
            return res

    def _run_steps(self, request_id: str, actor: str, guard=None) -> PipelineResult:
        """Parse, extract, check, link, price and store. No database session is held during the model
        call: the request is read in one session and the result written in another."""
        with self.sessions() as s:
            req, stored = self._load(s, request_id)
            email = email_dict(req)
        status, error = "ok", None
        with materialise(stored) as files:
            atts = [parse_attachment(p) for p in files]
            if self.extractor is None:
                status, error = "extraction_failed", "no LLM provider is configured (QUOTE_DESK_LLM_PROVIDER)"
                result = _not_run_result(email, atts, error)
            else:
                try:
                    result = self.extractor(email, atts, files)
                    if not result.get("final_model"):
                        attempts = result.get("attempts") or []
                        status = "extraction_failed"
                        error = "AI extraction failed: " + (attempts[-1].get("error", "") if attempts else "no attempt")
                except Exception as e:  # missing key or SDK, network: stored and shown, never lost
                    status, error = "extraction_failed", f"{type(e).__name__}: {str(e)[:300]}"
                    result = _not_run_result(email, atts, error)
        ex = Extraction.model_validate(result["extraction"]).model_dump()
        ex["email_id"] = request_id
        checks = citations.check(ex, email, atts)  # re-checked here, never trusted from the extractor
        with self.sessions() as s:
            if guard is not None:
                guard(s)  # takes the request lock and re-checks that no decision came in meanwhile
            req = s.get(Request, request_id)
            return self._store_result(s, req, email, atts, ex, checks, result, status, error, actor)

    def _store_result(self, s: Session, req: Request, email: dict, atts: list, ex: dict, checks: dict,
                      result: dict, status: str, error: str | None, actor: str) -> PipelineResult:
        try:
            link = self._link(s, req.id, email, ex)
            assessment = rules.assess(ex, checks, email, atts, link).to_dict()
        except Exception as e:  # e.g. rate sheets missing or malformed
            status = "pipeline_error"
            error = f"pricing or queue rules failed: {type(e).__name__}: {str(e)[:300]}"
            assessment = _fallback_assessment(req.id, error)
        if status == "extraction_failed":
            # Not the customer's fault: do not draft a "please resend" email; tell the rep instead.
            assessment["clarification"] = None
            assessment["warnings"] = [f"{error}. Fix the configuration, then run the extraction again."] + \
                list(assessment.get("warnings") or [])
        record = {"email": email, "attachments": [a.to_dict() for a in atts], "extraction": ex,
                  "checks": checks, "assessment": assessment, "ai": _ai_summary(result)}
        res = req.result or PipelineResult(request_id=req.id)
        res.status, res.error, res.kind, res.record = status, error, ex.get("kind"), record
        res.bucket = assessment["bucket"]
        res.link_parent = (assessment.get("link") or {}).get("parent")
        res.processed_at = datetime.now(UTC).replace(tzinfo=None)
        if req.result is None:
            s.add(res)
        s.add(AuditEntry(actor=actor, action="request_processed", request_id=req.id,
                         detail={"status": status, "bucket": res.bucket, "error": error,
                                 "model": result.get("final_model")}))
        s.commit()
        return res

    def _link(self, s: Session, request_id: str, email: dict, ex: dict) -> dict | None:
        """Chaser, reply or duplicate: link against the requests already stored (rules.link_emails)."""
        if ex.get("kind") not in rules.LINKED_KINDS:
            return None
        emails, extractions = {request_id: email}, {request_id: ex}
        rows = s.execute(select(Request, PipelineResult).join(PipelineResult)
                         .where(Request.id != request_id, PipelineResult.kind == "quote_request")).all()
        for req, res in rows:
            emails[req.id] = res.record["email"]
            extractions[req.id] = res.record["extraction"]
        return rules.link_emails(emails, extractions).get(request_id)

    # --- demo data ------------------------------------------------------------------------
    def seed_demo(self) -> int:
        """First start in demo mode: load every email of the recorded run in demo/ (no model call).
        Does nothing when the database already holds requests. Returns the number seeded."""
        with self.sessions() as s:
            if s.scalar(select(func.count()).select_from(Request)):
                return 0
            run_file = render.latest_run()
            if run_file is None:
                raise RuntimeError(f"demo mode: no recorded run in {config.RUNS_DIR}")
            run = json.loads(Path(run_file).read_text(encoding="utf-8"))
            emails = render.load_emails()
            links = rules.link_emails(emails, {r["email_id"]: r["extraction"] for r in run["results"]})
            for r in run["results"]:
                email = emails[r["email_id"]]
                paths = [attachment_path(ref) for ref in email["attachments"]]
                atts = [parse_attachment(p) for p in paths]
                ex = Extraction.model_validate(r["extraction"]).model_dump()
                checks = citations.check(ex, email, atts)
                assessment = rules.assess(ex, checks, email, atts, links.get(email["email_id"])).to_dict()
                req = Request(id=email["email_id"], source="demo", external_id=email["email_id"],
                              received_at=email["received_at"], from_name=email.get("from_name") or "",
                              from_email=email.get("from_email") or "", to_addr=email.get("to") or "",
                              subject=email.get("subject") or "", body=email.get("body") or "", message=email)
                for i, p in enumerate(paths):
                    data = p.read_bytes()
                    req.attachments.append(StoredAttachment(position=i, filename=p.name, size=len(data), data=data,
                                                            content_type=_content_type(p.name)))
                req.result = PipelineResult(
                    status="ok", kind=ex.get("kind"), bucket=assessment["bucket"],
                    link_parent=(assessment.get("link") or {}).get("parent"),
                    record={"email": email, "attachments": [a.to_dict() for a in atts], "extraction": ex,
                            "checks": checks, "assessment": assessment, "ai": render._ai_summary(r)})
                s.add(req)
            s.add(AuditEntry(actor="system", action="demo_seeded",
                             detail={"run": Path(run_file).name, "requests": len(run["results"])}))
            s.commit()
            return len(run["results"])


def _content_type(name: str) -> str:
    suffix = Path(name).suffix.lower()
    return {".pdf": "application/pdf",
            ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"}.get(
        suffix, "application/octet-stream")
