"""Rep decisions, enforced on the server: approval rules, the margin floor, sending, TMS, acceptance.

The page's decision log (templates/desk.html, statusOf) is mirrored here, and every rule the page
applies is checked again before anything is stored or sent:

- Nothing is sent without a recorded approval by a logged-in user.
- Prices are computed here with Decimal exactly as pricing.price does (pricing.price_for_margin: price =
  cost / (1 - margin) rounded half up to EUR 5, rounded up instead when the margin left after rounding
  would fall below the requested margin or the floor, whichever is lower; never below cost; below the
  floor when margin < floor; senior review above EUR 10,000). The price the browser shows is never used.
- A quote below the margin floor, above the threshold, or flagged for senior review cannot be
  approved with the normal "approved" action: the rep escalates it ("escalated") and it is approved
  with "senior_approved". A senior approval below the floor needs a note saying why, and is never
  below cost. Only a senior or the admin can give a senior approval (a rep gets 403), and not the person
  who escalated that request, unless no other active senior-capable account exists (the admin counts),
  so an installation with the admin alone works as before. Every senior approval is audit-logged with
  who escalated and who approved, the margin, the floor, the price and the margin left after rounding.
- Outside demo mode a quote past its valid-until date, priced from a rate row whose validity has
  ended, or priced from a rate sheet row that has changed or gone since, cannot be approved or sent:
  the rep re-prices it from the current rates ("repriced", which voids earlier approvals and
  escalations). Demo mode skips this check, as it skips the accept-link expiry, because the demo data
  is dated in the past.
- An approval records a fingerprint of the draft it approved; a quote is not sent on it when the
  draft has been replaced since (re-processing, re-pricing).
- Decisions on one request are serialised: the request row is locked (SELECT ... FOR UPDATE on
  Postgres) and each entry takes the next place in the request's log (`decisions.seq`, unique per
  request), so two decisions made on the same log at the same moment cannot both be stored, on SQLite
  as on Postgres; the second is refused with 409.
- Each email is sent at most once: the decision ("quote_sent", "clarification_sent") and a row in
  `send_claims` (unique per request and kind) are committed together before the sender is called.
  While a claim is `sending`, no other decision is taken on the request. A failed send removes both.
- The recipient must be one plain email address (no lists, display names or line breaks). The rep may
  type another address on a send (`to`); it is validated the same way and recorded in the decision and
  the audit log.
- Accept tokens are stored as hashes (db.hash_token); the stored copy of the quote email has the
  link removed.
"""
from __future__ import annotations

import hashlib
import json
import secrets
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from quote_desk import config, pricing, rules
from quote_desk.addresses import recipient_problem
from quote_desk.connectors.gofreight import QuotationMaybeCreated
from quote_desk.pricing import effective_margin, price_for_margin, round_to_5  # noqa: F401 (round_to_5: API)

from . import quote_email
from .accounts import SENIOR_CAPABLE, other_senior_capable
from .db import (
    Acceptance,
    AuditEntry,
    Decision,
    OutboundEmail,
    PipelineResult,
    Quote,
    Request,
    SendClaim,
    TmsRecord,
    hash_token,
    iso_now,
)
from .ports import EmailSender, TmsRecorder, describe

APPROVALS = ("approved", "senior_approved")
TERMINAL = {"accepted": "accepted", "quote_sent": "pending", "rejected": "rejected",
            "confirmed_not_request": "not_request", "taken_over": "taken_over"}
REOPENED = "reopened"  # a request waiting for the customer's details is opened again once they reply
DESK_ACTIONS = {"approved", "senior_approved", "escalated", "rejected", "taken_over", "confirmed_not_request",
                "clarification_sent", "quote_sent", REOPENED}
MAX_NOTE = 20_000
REPRICED = "repriced"  # written by the server when a stale draft is priced again; voids earlier approvals
LINK_REMOVED = "[link removed from the stored copy: sent to the customer only]"


def today() -> date:
    """The desk's clock for validity checks (the tests pin it)."""
    return date.today()


def stale_reasons(draft: dict | None, on: date, book: pricing.RateBook | None = None) -> list[str]:
    """Why a priced draft may no longer be quoted on `on`: its validity has passed, a cost line (or the
    exchange rate) comes from a rate row whose validity has ended, or a rate sheet row the price is based
    on has changed or been removed since pricing. Empty when it is still good (or there is no priced
    draft)."""
    if not draft or draft.get("status") != "priced":
        return []
    reasons = []
    valid_until = draft.get("valid_until")
    if valid_until and date.fromisoformat(valid_until) < on:
        reasons.append(f"the quote was valid until {valid_until}")
    rows = list(draft.get("cost_lines") or [])
    if draft.get("fx"):
        rows.append({**draft["fx"], "label": "exchange rate"})
    expired = [line for line in rows if line.get("valid_to") and date.fromisoformat(str(line["valid_to"])) < on]
    if expired:
        reasons.append("priced from rate rows that have expired: " + "; ".join(
            f"{line.get('sheet')} row {line.get('row')} (valid to {line.get('valid_to')})" for line in expired))
    if draft.get("rates_fingerprint") and draft.get("rate_rows"):
        if pricing.current_rates_fingerprint(draft["rate_rows"], book) != draft["rates_fingerprint"]:
            reasons.append("a rate sheet row this price is based on has changed or been removed since it was "
                           "priced")
    return reasons


def draft_fingerprint(draft: dict | None) -> str | None:
    """A hash of what an approval approves: the priced draft's cost, lines, validity and rates."""
    if not draft:
        return None
    keys = ("service", "status", "cost_eur", "cost_lines", "valid_until", "rates_fingerprint", "fx", "scope")
    blob = json.dumps({k: draft.get(k) for k in keys}, sort_keys=True, default=str, ensure_ascii=False)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


class ActionRefused(Exception):
    def __init__(self, message: str, status: int = 409):
        super().__init__(message)
        self.message, self.status = message, status


@dataclass
class Status:
    processed: bool
    key: str  # processed: accepted, pending, info, resend, not_request, rejected, taken_over; else a bucket
    open_escalation: bool = False
    approval: Decision | None = None  # the approval a quote may be sent on (after any escalation)


def _since_last(log: list[Decision], action: str) -> list[Decision]:
    last = next((i for i in range(len(log) - 1, -1, -1) if log[i].action == action), None)
    return log if last is None else log[last + 1:]


def status_of(bucket: str, log: list[Decision]) -> Status:
    """Python copy of the page's statusOf, on the log in insertion order. Entries before the last
    "reopened" no longer count (the request was opened again after the customer's reply). Approvals and
    escalations before the last "repriced" entry are void: they were given on an earlier price."""
    log = _since_last(log, REOPENED)
    for d in reversed(log):
        if d.action in TERMINAL or d.action == "clarification_sent":
            key = ("resend" if bucket == rules.UNREADABLE else "info") if d.action == "clarification_sent" \
                else TERMINAL[d.action]
            return Status(True, key)
    log = _since_last(log, REPRICED)
    last_esc = next((i for i in range(len(log) - 1, -1, -1) if log[i].action == "escalated"), None)
    last_appr = next((i for i in range(len(log) - 1, -1, -1) if log[i].action in APPROVALS), None)
    open_esc = last_esc is not None and not (
        last_appr is not None and last_appr > last_esc and log[last_appr].action == "senior_approved")
    approval = log[last_appr] if last_appr is not None and (last_esc is None or last_appr > last_esc) else None
    return Status(False, rules.SENIOR if open_esc else bucket, open_esc, approval)


def parse_margin(payload: dict, draft: dict) -> Decimal:
    """The rep's margin: margin_pct (percent, as typed) or margin (fraction); default the draft's."""
    try:
        if payload.get("margin_pct") not in (None, ""):
            m = Decimal(str(payload["margin_pct"]).strip()) / 100
        elif payload.get("margin") not in (None, ""):
            m = Decimal(str(payload["margin"]).strip())
        else:
            m = Decimal(draft["margin"])
    except (InvalidOperation, ValueError):
        raise ActionRefused("margin is not a number", 400) from None
    if not m.is_finite() or not Decimal(0) <= m < Decimal(1):
        raise ActionRefused("margin must be at least 0% and below 100%", 400)
    return m.normalize() if m != 0 else Decimal(0)


@dataclass
class Repriced:
    margin: Decimal
    price: Decimal
    below_floor: bool
    over_threshold: bool
    floor: Decimal
    cost: Decimal = Decimal(0)
    effective: Decimal | None = None  # 1 - cost / price, after rounding


def reprice(draft: dict, margin: Decimal) -> Repriced:
    """pricing.price's margin step on the stored draft's cost (the cost lines the rep saw)."""
    service = draft["service"]
    cost = Decimal(draft["cost_eur"])
    floor = config.MARGIN_FLOOR[service]
    price = price_for_margin(cost, margin, floor)
    return Repriced(margin, price, margin < floor, price > config.SENIOR_REVIEW_ABOVE_EUR, floor, cost,
                    effective_margin(cost, price))


def _pct(x: Decimal) -> str:
    return f"{(x * 100).normalize():f}%"


class Desk:
    def __init__(self, email_sender: EmailSender, tms_recorder: TmsRecorder, public_url: str, demo: bool,
                 admin_user: str | None = None):
        # admin_user: the environment admin's name (counts as a senior-capable account for the separation
        # of duties); None when not known, then the acting admin is taken to be the only one
        self.admin_user = admin_user
        self.email_sender = email_sender
        self.tms = tms_recorder
        self.public_url = public_url.rstrip("/")
        self.demo = demo

    def stale(self, draft: dict | None) -> list[str]:
        """stale_reasons on today's date; never in demo mode (the demo data is dated in the past)."""
        return [] if self.demo else stale_reasons(draft, today())

    def _refuse_stale(self, draft: dict | None) -> None:
        reasons = self.stale(draft)
        if reasons:
            raise ActionRefused("this quote can no longer be approved or sent: " + "; ".join(reasons)
                                + ". Re-price it from the current rates first.")

    def accept_url(self, token: str) -> str:
        return f"{self.public_url}/accept/{token}"

    @staticmethod
    def recipient(record: dict) -> dict:
        """The customer's address as the desk would send to it, and why it cannot be used, for the page."""
        to = (record.get("email") or {}).get("from_email") or ""
        problem = recipient_problem(to)
        return {"to": to, "valid": problem is None, "problem": problem}

    # --- decisions ------------------------------------------------------------------------
    @staticmethod
    def _lock(s: Session, request_id: str) -> Request | None:
        """The request, locked for this transaction on Postgres (SELECT ... FOR UPDATE), so decisions on
        it run one after the other. SQLite has no row locks: there `decisions.seq` is the guard."""
        return s.get(Request, request_id, with_for_update=True)

    def lock_for_reprocess(self, s: Session, request_id: str) -> None:
        """Called by the pipeline in the transaction that stores a re-run's result, before it reads or
        writes anything, so that exactly one of a decision and a re-run wins. The (possibly long)
        extraction runs before this, outside any lock or transaction; a re-run that loses is refused
        with a 409 and its result is dropped, the stored record stays as the rep saw it.

        Postgres: the request row is locked (the lock `apply` takes), then the log is checked again.
        SQLite has no row locks: a no-op UPDATE takes the database's single write lock for this
        transaction (a decision committing at the same moment finishes first), then the log is checked.
        The other direction is `_commit`: a decision refuses to commit on a record that was replaced
        since it read it (`apply` notes the record's `processed_at`)."""
        if s.get_bind().dialect.name == "sqlite":
            s.execute(update(Request).where(Request.id == request_id).values(id=request_id))
        self._lock(s, request_id)
        reason = self.reprocess_refusal(s, request_id)
        if reason is not None:
            raise ActionRefused(reason)

    @staticmethod
    def _sending(s: Session, request_id: str) -> SendClaim | None:
        return s.scalar(select(SendClaim).where(SendClaim.request_id == request_id, SendClaim.state == "sending"))

    @staticmethod
    def _commit(s: Session, what: str = "decision") -> None:
        seen = s.info.get("seen_result")
        if seen is not None:  # the decision rests on the record `apply` read: refuse if a re-run replaced it
            request_id, processed_at = seen
            with s.no_autoflush:  # the decision is stored by the commit below, where a clash is caught
                replaced = not s.execute(update(PipelineResult).where(
                    PipelineResult.request_id == request_id, PipelineResult.processed_at == processed_at)
                    .values(processed_at=processed_at)).rowcount
            if replaced:
                s.rollback()
                raise ActionRefused("the request was processed again at the same moment: reload the request "
                                    "and decide again")
        try:
            s.commit()
        except IntegrityError:
            s.rollback()
            raise ActionRefused(f"another {what} was recorded on this request at the same moment: reload the "
                                "request and decide again") from None

    @staticmethod
    def _linked_reply(s: Session, request_id: str) -> str | None:
        for res in s.scalars(select(PipelineResult).where(PipelineResult.link_parent == request_id)):
            link = ((res.record or {}).get("assessment") or {}).get("link") or {}
            if link.get("type") == "reply":
                return res.request_id
        return None

    def reprocess_refusal(self, s: Session, request_id: str) -> str | None:
        """Why the pipeline may not run again on this request now; None when it may: before any decision,
        or right after the request was reopened (nothing decided since)."""
        log = self.log(s, request_id)
        if not log or log[-1].action == REOPENED:
            return None
        return "a rep has already decided on this request"

    def record_repriced(self, s: Session, request_id: str, draft: dict, user: str, on: date) -> Decision:
        """Store the "repriced" entry for a draft just priced again, under the same lock and log place
        (`seq`) as every desk decision, so a decision taken meanwhile is not silently ordered around it."""
        self._lock(s, request_id)
        entry = Decision(request_id=request_id, action=REPRICED, by_user=user, price_eur=draft.get("price_eur"),
                         margin=draft.get("margin"), note=f"re-priced on {on.isoformat()}",
                         seq=len(self.log(s, request_id)) + 1)
        s.add(entry)
        self._commit(s)
        return entry

    def apply(self, s: Session, request_id: str, payload: dict, user: str, role: str = "admin") -> dict:
        action = str(payload.get("action") or "")
        if action not in DESK_ACTIONS:
            raise ActionRefused(f"unknown action {action!r}", 400)
        if action == "senior_approved" and role not in SENIOR_CAPABLE:
            raise ActionRefused("senior approval needs a senior or admin account", 403)
        req = self._lock(s, request_id)
        if req is None or req.result is None:
            raise ActionRefused("request not found", 404)
        if self._sending(s, request_id) is not None:
            raise ActionRefused("an email for this request is being sent (or an earlier attempt was "
                                "interrupted): reload the request, and check the sent mail before doing "
                                "anything else")
        record = req.result.record
        s.info["seen_result"] = (request_id, req.result.processed_at)  # checked in _commit
        a = record["assessment"]
        draft = a.get("draft")
        priced = bool(draft) and draft.get("status") == "priced"
        log = self.log(s, request_id)
        st = status_of(a["bucket"], log)
        note = payload.get("note")
        note = None if note is None else str(note)[:MAX_NOTE]
        review = payload.get("review_seconds")
        review = int(review) if isinstance(review, (int, float)) and 0 <= review < 10 ** 7 else None
        entry = Decision(request_id=request_id, action=action, by_user=user, note=note, review_seconds=review,
                         seq=len(log) + 1)
        extra: dict = {}
        extra_audit: dict = {}

        if action == REOPENED:
            if not (st.processed and st.key in ("info", "resend")):
                raise ActionRefused("only a request waiting for the customer's details can be reopened")
            reply = self._linked_reply(s, request_id)
            if reply is None:
                raise ActionRefused("no reply from the customer is linked to this request yet")
            extra_audit = {"reply": reply}
            return self._record(s, entry, user, extra, extra_audit)
        if st.processed:
            raise ActionRefused("this request is already processed")

        if action in ("approved", "senior_approved", "escalated"):
            if not priced:
                raise ActionRefused("there is no priced draft to approve")
            r = reprice(draft, parse_margin(payload, draft))
            entry.margin, entry.price_eur, entry.engine_margin = str(r.margin), str(r.price), draft["margin"]
            entry.effective_margin = None if r.effective is None else str(r.effective)
            extra_audit = {"floor": str(r.floor), "below_floor": r.below_floor, "over_threshold": r.over_threshold,
                           "cost_eur": str(r.cost), "effective_margin": entry.effective_margin}
            if action in APPROVALS:
                self._refuse_stale(draft)
                if r.price <= 0 or r.price < r.cost:
                    raise ActionRefused(f"price EUR {r.price} is below the cost EUR {r.cost}: never quoted")
                entry.draft_fingerprint = draft_fingerprint(draft)
            if action == "approved":
                if st.key == rules.SENIOR:
                    raise ActionRefused("this quote is in senior review: it needs a senior approval")
                if r.below_floor:
                    raise ActionRefused(f"margin {_pct(r.margin)} is below the {_pct(r.floor)} floor: "
                                        "request senior approval instead")
                if r.over_threshold:
                    raise ActionRefused(f"quote EUR {r.price} is above EUR {config.SENIOR_REVIEW_ABOVE_EUR:,}: "
                                        "request senior approval instead")
            elif action == "senior_approved":
                if st.key != rules.SENIOR:
                    raise ActionRefused("senior approval is only for quotes in senior review: approve it normally")
                esc = next((d for d in reversed(_since_last(_since_last(log, REOPENED), REPRICED))
                            if d.action == "escalated"), None)
                extra_audit["escalated_by"] = esc.by_user if esc else None
                if esc is not None and esc.by_user.casefold() == user.casefold():
                    if other_senior_capable(s, user, self.admin_user):
                        raise ActionRefused("you sent this quote for senior approval: another senior or the "
                                            "admin has to approve it", 403)
                    extra_audit["separation_waived"] = "no other active senior-capable account"
                if r.below_floor:
                    if not (note and note.strip()):
                        raise ActionRefused(f"margin {_pct(r.margin)} is below the {_pct(r.floor)} floor: a "
                                            "senior approval below the floor needs a note saying why", 400)
                    extra_audit["below_floor_override"] = True
            else:  # escalated
                if st.key == rules.SENIOR:
                    raise ActionRefused("this quote is already in senior review")
        elif action == "rejected":
            if a["bucket"] == rules.NOT_REQUEST:
                raise ActionRefused("not a request: confirm it instead of rejecting it")
        elif action == "taken_over":
            if st.key != rules.SENIOR or priced:
                raise ActionRefused("only a senior-review request without a price can be taken over")
        elif action == "confirmed_not_request":
            if a["bucket"] != rules.NOT_REQUEST:
                raise ActionRefused("only requests in the not-a-request queue can be confirmed as such")
        elif action == "clarification_sent":
            c = a.get("clarification")
            if not c:
                raise ActionRefused("there is no clarification email for this request")
            body = note if note and note.strip() else rules.current_clarification(c)["body"]
            entry.note = body
            to = self._recipient(payload, c.get("to") or "", extra_audit)
            entry.recipient = to
            reopens = sum(1 for d in log if d.action == REOPENED)
            extra["outbound"] = self._send(s, entry, "clarification", to, c["subject"], body, user,
                                           self.reply_reference(req), claim_key=f"clarification:{reopens}")
        elif action == "quote_sent":
            if st.approval is None:
                raise ActionRefused("approve the quote first: nothing is sent without a recorded approval")
            self._refuse_stale(draft)
            if st.approval.draft_fingerprint and st.approval.draft_fingerprint != draft_fingerprint(draft):
                raise ActionRefused("the priced draft has changed since it was approved (re-processed or "
                                    "re-priced): check the new price and approve it again")
            entry.margin, entry.price_eur = st.approval.margin, st.approval.price_eur
            to = self._recipient(payload, (record.get("email") or {}).get("from_email") or "", extra_audit)
            entry.recipient = to
            extra.update(self._send_quote(s, req, record, st.approval, user, entry, to))

        return self._record(s, entry, user, extra, extra_audit)

    def _record(self, s: Session, entry: Decision, user: str, extra: dict, extra_audit: dict) -> dict:
        s.add(entry)
        s.add(AuditEntry(actor=user, action=f"decision:{entry.action}", request_id=entry.request_id,
                         detail={k: v for k, v in (("margin", entry.margin), ("price_eur", entry.price_eur),
                                                   ("engine_margin", entry.engine_margin), ("note", entry.note),
                                                   ("to", entry.recipient))
                                 if v is not None} | extra_audit))
        self._commit(s)
        return {"entry": entry.to_page(), "decisions": [d.to_page() for d in self.log(s, entry.request_id)], **extra}

    @staticmethod
    def _recipient(payload: dict, default: str, audit: dict) -> str:
        """The address to send to: the rep's `to` when given (validated), else the customer's."""
        typed = payload.get("to")
        to = default if typed in (None, "") else str(typed).strip()
        problem = recipient_problem(to)
        if problem:
            hint = "" if typed not in (None, "") else ": type the customer's address in the To field"
            raise ActionRefused(f"cannot send: {problem}{hint}", 400)  # an input error, not a conflict
        if to != default:
            audit["recipient_override"] = {"from": default, "to": to}
        return to

    @staticmethod
    def log(s: Session, request_id: str) -> list[Decision]:
        return list(s.scalars(select(Decision).where(Decision.request_id == request_id).order_by(Decision.id)))

    # --- sending ----------------------------------------------------------------------------
    def reply_reference(self, req: Request) -> str | None:
        """What to pass as reply_to_external_id, so the email answers the original message where the
        source and the sender support it. Microsoft Graph replies need the Graph message id of a message
        in the same mailbox; SMTP needs the original RFC 5322 Message-ID. Web form and manual requests
        have no message to reply to, so a real sender sends a new email. Simulated and other senders get
        the request's external id, as before."""
        kind = type(self.email_sender).__name__
        message = req.message or {}
        if kind == "GraphEmailSender":
            return req.external_id if req.source == "microsoft_graph" else None
        if kind == "SmtpEmailSender":
            return message.get("internet_message_id") or None
        return req.external_id

    def _send(self, s: Session, entry: Decision, kind: str, to: str, subject: str, body: str, user: str,
              reply_to: str | None, *, claim_key: str, stored_body: str | None = None) -> dict:
        """Commit the decision and the send claim together, then send. A second send of the same email,
        or any other decision taken on the same log meanwhile, fails on a unique constraint (claim or
        decision seq) in any process and is refused instead of sending twice. `stored_body` is what is
        kept of the email (the quote email without its accept link)."""
        problem = recipient_problem(to)
        if problem:
            raise ActionRefused(f"cannot send: {problem}", 400)
        request_id = entry.request_id
        claim = SendClaim(request_id=request_id, kind=kind, key=claim_key, by_user=user, state="sending")
        s.add(entry)
        s.add(claim)
        self._commit(s, f"{kind} email or decision")
        try:
            res = self.email_sender.send(to, subject, body, reply_to_external_id=reply_to)
            ok, ref, detail = bool(res.ok), res.reference, res.detail
        except Exception as e:  # connector failure: recorded, shown to the rep, nothing marked as sent
            ok, ref, detail = False, None, f"{type(e).__name__}: {str(e)[:300]}"
        out = OutboundEmail(request_id=request_id, kind=kind, to_addr=to, subject=subject,
                            body=body if stored_body is None else stored_body,
                            state="sent" if ok else "failed", sender=describe(self.email_sender),
                            reference=ref, detail=detail, by_user=user)
        s.add(out)
        s.add(AuditEntry(actor=user, action=f"email_{out.state}", request_id=request_id,
                         detail={"kind": kind, "to": to, "sender": out.sender, "reference": ref, "detail": detail}))
        if not ok:
            s.delete(claim)  # nothing went out: the rep may send again
            s.delete(entry)  # ... and the decision does not stand
            s.commit()  # keep the failed attempt and its audit entry
            raise ActionRefused(f"the email could not be sent: {detail}", 502)
        claim.state = "sent"
        s.flush()
        return out.to_page()

    def _send_quote(self, s: Session, req: Request, record: dict, approval: Decision, user: str,
                    entry: Decision, to: str) -> dict:
        token = secrets.token_urlsafe(32)
        url = self.accept_url(token)
        mail = quote_email.build_quote_email(record, approval.price_eur, url)
        stored = mail["body"].replace(url, self.accept_url(LINK_REMOVED))
        out = self._send(s, entry, "quote", to, mail["subject"], mail["body"], user, self.reply_reference(req),
                         claim_key="quote", stored_body=stored)
        draft = record["assessment"]["draft"]
        quote = Quote(request_id=req.id, quote_ref=quote_email.quote_ref(req.id), token_hash=hash_token(token),
                      price_eur=approval.price_eur, cost_eur=draft["cost_eur"], margin=approval.margin,
                      valid_until=draft.get("valid_until"), language=mail["language"], facts=mail["facts"],
                      approved_by=approval.by_user, approved_at=approval.at,
                      email_id=s.scalars(select(OutboundEmail.id).where(OutboundEmail.request_id == req.id)
                                         .order_by(OutboundEmail.id.desc())).first())
        quote.token = token  # only in memory: the response shows the link once
        s.add(quote)
        s.flush()
        tms = self._record_tms(s, req, record, quote, url, user)
        return {"outbound": out, "quote": self.quote_view(quote), "tms": tms}

    def tms_payload(self, req: Request, record: dict, quote: Quote, accept_url: str | None) -> dict:
        ex, draft, checks = record["extraction"], record["assessment"]["draft"], record.get("checks") or {}
        val = lambda n: quote_email.usable(ex, checks, n)  # noqa: E731  (confirmed values only)
        return {
            "quote_id": quote.quote_ref, "request_id": req.id,
            "customer": {"name": req.from_name, "email": req.from_email},
            "service": draft["service"],
            "origin": val("origin_city") or val("port_of_loading"), "destination": val("destination_city"),
            "pickup_date": val("pickup_date"), "currency": "EUR", "cost_eur": quote.cost_eur,
            "price_eur": quote.price_eur, "margin": quote.margin, "valid_until": quote.valid_until,
            "approved_by": quote.approved_by, "approved_at": quote.approved_at, "accept_url": accept_url,
            "cost_lines": [{k: line.get(k) for k in ("label", "amount_eur", "sheet", "row", "valid_from",
                                                      "valid_to", "basis")} for line in draft["cost_lines"]],
            # cargo and ports as extracted and confirmed by the citation check (null when not stated or not
            # confirmed); used by the GoFreight connector. `priced_ports` are the ports the price was made
            # for (ocean quotes; the engine chooses the discharge port when the request does not state one),
            # each {"code", "name"} or null.
            "shipment": {"port_of_loading": val("port_of_loading"), "port_of_discharge": val("port_of_discharge"),
                         "priced_port_of_loading": (draft.get("ports") or {}).get("port_of_loading"),
                         "priced_port_of_discharge": (draft.get("ports") or {}).get("port_of_discharge"),
                         "incoterm": val("incoterm"), "pieces": val("pieces"), "weight_kg": val("gross_weight_kg"),
                         "volume_cbm": val("volume_cbm"),
                         "containers": [{"type": c.get("type"), "count": c.get("count")}
                                        for c in val("containers") or [] if isinstance(c, dict)]},
        }

    def _record_tms(self, s: Session, req: Request, record: dict, quote: Quote, url: str | None, user: str) -> dict:
        payload = self.tms_payload(req, record, quote, url)
        maybe = False
        try:
            res = self.tms.record_quote(payload)
            ok, ref, detail = bool(res.ok), res.reference, res.detail
            skipped = bool(getattr(res, "skipped", False))  # the TMS does not take this service; not an error
        except Exception as e:  # the quote is already sent: keep going, record the failure for follow-up
            ok, ref, detail, skipped = False, None, f"{type(e).__name__}: {str(e)[:500]}", False
            maybe = isinstance(e, QuotationMaybeCreated)  # no definite answer: the record may exist
        rec = TmsRecord(request_id=req.id, quote_id=quote.id, recorder=describe(self.tms), ok=ok, reference=ref,
                        skipped=skipped, detail=detail, maybe_created=maybe,
                        payload={k: v for k, v in payload.items() if k != "accept_url"})
        s.add(rec)
        action = "tms_skipped" if skipped else "tms_recorded" if ok else "tms_failed"
        s.add(AuditEntry(actor=user, action=action, request_id=req.id,
                         detail={"recorder": rec.recorder, "reference": ref, "detail": detail}))
        return {"ok": ok, "recorder": rec.recorder, "reference": ref, "detail": detail, "skipped": skipped,
                "maybe_created": maybe}

    def retry_tms(self, s: Session, request_id: str, user: str, confirmed: bool = False) -> dict:
        """Record the request's sent quote in the TMS again after a failed or skipped attempt (a skipped quote can be
        retried once a fallback target is configured). The accept link is not stored (only its hash), so
        a retried record has `accept_url` null; the customer's email has the link."""
        req = s.get(Request, request_id)
        if req is None or req.result is None:
            raise ActionRefused("request not found", 404)
        quote = s.scalar(select(Quote).where(Quote.request_id == request_id).order_by(Quote.id.desc()))
        if quote is None:
            raise ActionRefused("no quote has been sent for this request")
        last = s.scalar(select(TmsRecord).where(TmsRecord.quote_id == quote.id).order_by(TmsRecord.id.desc()))
        if last is not None and last.ok and not last.skipped:
            raise ActionRefused("this quote is already recorded in the TMS")
        if last is not None and last.maybe_created and not confirmed:
            raise ActionRefused("the TMS gave no definite answer last time, so the record may already exist: "
                                f"check the TMS first ({last.detail}), then confirm the retry")
        result = self._record_tms(s, req, req.result.record, quote, None, user)
        s.commit()
        return {"tms": result}

    def quote_view(self, quote: Quote | None) -> dict | None:
        """The sent quote for the page. `accept_url` is known only in the response to the send (the token
        is stored as a hash); afterwards it is null and the link is only in the customer's email."""
        if quote is None:
            return None
        token = getattr(quote, "token", None)
        return {"ref": quote.quote_ref, "accept_url": self.accept_url(token) if token else None,
                "price": quote.price_eur, "accepted_at": quote.acceptance.at if quote.acceptance else None}

    # --- customer acceptance ------------------------------------------------------------------
    @staticmethod
    def find_quote(s: Session, token: str) -> Quote | None:
        """The quote for a presented accept token, looked up by its hash (the token is never stored)."""
        if not token or len(token) > 100:
            return None
        quote = s.scalar(select(Quote).where(Quote.token_hash == hash_token(token)))
        if quote is not None:
            quote.token = token  # in memory only, for the accept page's form
        return quote

    def expired(self, quote: Quote) -> bool:
        """Past its valid-until date (on the desk's clock). Not checked in demo mode: the demo data is
        dated in the past."""
        return (not self.demo) and bool(quote.valid_until) and date.fromisoformat(quote.valid_until) < today()

    def accept(self, s: Session, quote: Quote, ip: str | None, user_agent: str | None) -> bool:
        """Record the acceptance once. Returns False when it was already accepted or has expired, also
        when two acceptances arrive at the same moment (the second fails on the unique constraint)."""
        if quote.acceptance is not None or self.expired(quote):
            return False
        req = self._lock(s, quote.request_id)
        log = self.log(s, quote.request_id)
        st = status_of(req.result.bucket, log)
        if st.key != "pending":
            return False
        s.add(Acceptance(quote_id=quote.id, ip=(ip or "")[:64], user_agent=(user_agent or "")[:400]))
        s.add(Decision(request_id=quote.request_id, action="accepted", by_user="customer",
                       price_eur=quote.price_eur, margin=quote.margin, seq=len(log) + 1))
        s.add(AuditEntry(actor="customer", action="quote_accepted", request_id=quote.request_id,
                         detail={"quote": quote.quote_ref, "price_eur": quote.price_eur, "ip": ip}))
        try:
            s.commit()
        except IntegrityError:
            s.rollback()
            return False
        return True


__all__ = ["ActionRefused", "Desk", "Status", "status_of", "reprice", "parse_margin", "iso_now",
           "recipient_problem", "stale_reasons", "draft_fingerprint"]
