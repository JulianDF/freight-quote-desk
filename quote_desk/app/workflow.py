"""Rep decisions, enforced on the server: approval rules, the margin floor, sending, TMS, acceptance.

The page's decision log (templates/desk.html, statusOf) is mirrored here, and every rule the page
applies is checked again before anything is stored or sent:

- Nothing is sent without a recorded approval by a logged-in user.
- Prices are computed here with Decimal exactly as pricing.price does (price = cost / (1 - margin),
  rounded half up to EUR 5; below the floor when margin < floor; senior review above EUR 10,000).
  The price the browser shows is never used.
- A quote below the margin floor, above the threshold, or flagged for senior review cannot be
  approved with the normal "approved" action: the rep escalates it ("escalated") and it is approved
  with "senior_approved". With one login the same person can escalate and give the senior approval;
  every senior approval is audit-logged with the margin, the floor and the price.
- Outside demo mode a quote past its valid-until date, or priced from a rate row whose validity has
  ended, cannot be approved or sent: the rep re-prices it from the current rates ("repriced", which
  voids earlier approvals and escalations). Demo mode skips this check, as it skips the accept-link
  expiry, because the demo data is dated in the past.
- Each email is sent at most once: a row in `send_claims` (unique per request, kind and approval) is
  committed before the sender is called, so parallel requests or several workers cannot send twice.
"""
from __future__ import annotations

import secrets
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from quote_desk import config, rules
from quote_desk.pricing import round_to_5

from . import quote_email
from .db import Acceptance, AuditEntry, Decision, OutboundEmail, Quote, Request, SendClaim, TmsRecord, iso_now
from .ports import EmailSender, TmsRecorder, describe

APPROVALS = ("approved", "senior_approved")
TERMINAL = {"accepted": "accepted", "quote_sent": "pending", "rejected": "rejected",
            "confirmed_not_request": "not_request", "taken_over": "taken_over"}
DESK_ACTIONS = {"approved", "senior_approved", "escalated", "rejected", "taken_over", "confirmed_not_request",
                "clarification_sent", "quote_sent"}
MAX_NOTE = 20_000
REPRICED = "repriced"  # written by the server when a stale draft is priced again; voids earlier approvals


def today() -> date:
    """The desk's clock for validity checks (the tests pin it)."""
    return date.today()


def stale_reasons(draft: dict | None, on: date) -> list[str]:
    """Why a priced draft may no longer be quoted on `on`: its validity has passed, or a cost line comes
    from a rate row whose validity has ended. Empty when it is still good (or there is no priced draft)."""
    if not draft or draft.get("status") != "priced":
        return []
    reasons = []
    valid_until = draft.get("valid_until")
    if valid_until and date.fromisoformat(valid_until) < on:
        reasons.append(f"the quote was valid until {valid_until}")
    expired = [line for line in draft.get("cost_lines") or []
               if line.get("valid_to") and date.fromisoformat(str(line["valid_to"])) < on]
    if expired:
        reasons.append("priced from rate rows that have expired: " + "; ".join(
            f"{line.get('sheet')} row {line.get('row')} (valid to {line.get('valid_to')})" for line in expired))
    return reasons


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


def status_of(bucket: str, log: list[Decision]) -> Status:
    """Python copy of the page's statusOf, on the log in insertion order. Approvals and escalations
    before the last "repriced" entry are void: they were given on an earlier price."""
    for d in reversed(log):
        if d.action in TERMINAL or d.action == "clarification_sent":
            key = ("resend" if bucket == rules.UNREADABLE else "info") if d.action == "clarification_sent" \
                else TERMINAL[d.action]
            return Status(True, key)
    last_reprice = next((i for i in range(len(log) - 1, -1, -1) if log[i].action == REPRICED), None)
    if last_reprice is not None:
        log = log[last_reprice + 1:]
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


def reprice(draft: dict, margin: Decimal) -> Repriced:
    """pricing.price's margin step on the stored draft's cost (the cost lines the rep saw)."""
    service = draft["service"]
    cost = Decimal(draft["cost_eur"])
    floor = config.MARGIN_FLOOR[service]
    if margin == Decimal(draft["margin"]):
        price = Decimal(draft["price_eur"])
    else:
        price = round_to_5(cost / (1 - margin))
    return Repriced(margin, price, margin < floor, price > config.SENIOR_REVIEW_ABOVE_EUR, floor)


def _pct(x: Decimal) -> str:
    return f"{(x * 100).normalize():f}%"


class Desk:
    def __init__(self, email_sender: EmailSender, tms_recorder: TmsRecorder, public_url: str, demo: bool):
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

    # --- decisions ------------------------------------------------------------------------
    def apply(self, s: Session, request_id: str, payload: dict, user: str) -> dict:
        action = str(payload.get("action") or "")
        if action not in DESK_ACTIONS:
            raise ActionRefused(f"unknown action {action!r}", 400)
        req = s.get(Request, request_id)
        if req is None or req.result is None:
            raise ActionRefused("request not found", 404)
        record = req.result.record
        a = record["assessment"]
        draft = a.get("draft")
        priced = bool(draft) and draft.get("status") == "priced"
        log = self.log(s, request_id)
        st = status_of(a["bucket"], log)
        if st.processed:
            raise ActionRefused("this request is already processed")
        note = payload.get("note")
        note = None if note is None else str(note)[:MAX_NOTE]
        review = payload.get("review_seconds")
        review = int(review) if isinstance(review, (int, float)) and 0 <= review < 10 ** 7 else None
        entry = Decision(request_id=request_id, action=action, by_user=user, note=note, review_seconds=review)
        extra: dict = {}
        extra_audit: dict = {}

        if action in ("approved", "senior_approved", "escalated"):
            if not priced:
                raise ActionRefused("there is no priced draft to approve")
            r = reprice(draft, parse_margin(payload, draft))
            entry.margin, entry.price_eur, entry.engine_margin = str(r.margin), str(r.price), draft["margin"]
            extra_audit = {"floor": str(r.floor), "below_floor": r.below_floor, "over_threshold": r.over_threshold}
            if action in APPROVALS:
                self._refuse_stale(draft)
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
            extra["outbound"] = self._send(s, request_id, "clarification", c.get("to") or "", c["subject"], body,
                                           user, self.reply_reference(req), claim_key="clarification")
        elif action == "quote_sent":
            if st.approval is None:
                raise ActionRefused("approve the quote first: nothing is sent without a recorded approval")
            self._refuse_stale(draft)
            extra.update(self._send_quote(s, req, record, st.approval, user))
            entry.margin, entry.price_eur = st.approval.margin, st.approval.price_eur

        s.add(entry)
        s.add(AuditEntry(actor=user, action=f"decision:{action}", request_id=request_id,
                         detail={k: v for k, v in (("margin", entry.margin), ("price_eur", entry.price_eur),
                                                   ("engine_margin", entry.engine_margin), ("note", note))
                                 if v is not None} | extra_audit))
        s.commit()
        return {"entry": entry.to_page(), "decisions": [d.to_page() for d in self.log(s, request_id)], **extra}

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

    def _claim(self, s: Session, request_id: str, kind: str, key: str, user: str) -> SendClaim:
        """Commit the send claim before anything is sent. A second claim for the same email fails on
        the unique constraint, in any process: that request is refused instead of sending twice."""
        claim = SendClaim(request_id=request_id, kind=kind, key=key, by_user=user, state="sending")
        s.add(claim)
        try:
            s.commit()
        except IntegrityError:
            s.rollback()
            raise ActionRefused(f"this {kind} email is already being sent or was sent: reload the request. "
                                "If an earlier attempt was interrupted, check the sent mail before doing "
                                "anything else.") from None
        return claim

    def _send(self, s: Session, request_id: str, kind: str, to: str, subject: str, body: str, user: str,
              reply_to: str | None, *, claim_key: str) -> dict:
        if "@" not in (to or ""):
            raise ActionRefused(f"the customer's address {to!r} is not a valid email address")
        claim = self._claim(s, request_id, kind, claim_key, user)
        try:
            res = self.email_sender.send(to, subject, body, reply_to_external_id=reply_to)
            ok, ref, detail = bool(res.ok), res.reference, res.detail
        except Exception as e:  # connector failure: recorded, shown to the rep, nothing marked as sent
            ok, ref, detail = False, None, f"{type(e).__name__}: {str(e)[:300]}"
        out = OutboundEmail(request_id=request_id, kind=kind, to_addr=to, subject=subject, body=body,
                            state="sent" if ok else "failed", sender=describe(self.email_sender),
                            reference=ref, detail=detail, by_user=user)
        s.add(out)
        s.add(AuditEntry(actor=user, action=f"email_{out.state}", request_id=request_id,
                         detail={"kind": kind, "to": to, "sender": out.sender, "reference": ref, "detail": detail}))
        if not ok:
            s.delete(claim)  # nothing went out: the rep may send again
            s.commit()  # keep the failed attempt and its audit entry
            raise ActionRefused(f"the email could not be sent: {detail}", 502)
        claim.state = "sent"
        s.flush()
        return out.to_page()

    def _send_quote(self, s: Session, req: Request, record: dict, approval: Decision, user: str) -> dict:
        token = secrets.token_urlsafe(32)
        url = self.accept_url(token)
        mail = quote_email.build_quote_email(record, approval.price_eur, url)
        out = self._send(s, req.id, "quote", mail["to"], mail["subject"], mail["body"], user, self.reply_reference(req),
                         claim_key=str(approval.id))
        draft = record["assessment"]["draft"]
        quote = Quote(request_id=req.id, quote_ref=quote_email.quote_ref(req.id), token=token,
                      price_eur=approval.price_eur, cost_eur=draft["cost_eur"], margin=approval.margin,
                      valid_until=draft.get("valid_until"), language=mail["language"], facts=mail["facts"],
                      approved_by=approval.by_user, approved_at=approval.at,
                      email_id=s.scalars(select(OutboundEmail.id).where(OutboundEmail.request_id == req.id)
                                         .order_by(OutboundEmail.id.desc())).first())
        s.add(quote)
        s.flush()
        tms = self._record_tms(s, req, record, quote, url, user)
        return {"outbound": out, "quote": self.quote_view(quote), "tms": tms}

    def tms_payload(self, req: Request, record: dict, quote: Quote, accept_url: str) -> dict:
        ex, draft = record["extraction"], record["assessment"]["draft"]
        val = lambda n: (ex.get(n) or {}).get("value")  # noqa: E731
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
            # cargo and ports as extracted (null when not stated); used by the GoFreight connector.
            # `priced_ports` are the ports the price was made for (ocean quotes; the engine chooses the
            # discharge port when the request does not state one), each {"code", "name"} or null.
            "shipment": {"port_of_loading": val("port_of_loading"), "port_of_discharge": val("port_of_discharge"),
                         "priced_port_of_loading": (draft.get("ports") or {}).get("port_of_loading"),
                         "priced_port_of_discharge": (draft.get("ports") or {}).get("port_of_discharge"),
                         "incoterm": val("incoterm"), "pieces": val("pieces"), "weight_kg": val("gross_weight_kg"),
                         "volume_cbm": val("volume_cbm"),
                         "containers": [{"type": c.get("type"), "count": c.get("count")}
                                        for c in val("containers") or [] if isinstance(c, dict)]},
        }

    def _record_tms(self, s: Session, req: Request, record: dict, quote: Quote, url: str, user: str) -> dict:
        payload = self.tms_payload(req, record, quote, url)
        try:
            res = self.tms.record_quote(payload)
            ok, ref, detail = bool(res.ok), res.reference, res.detail
            skipped = bool(getattr(res, "skipped", False))  # the TMS does not take this service; not an error
        except Exception as e:  # the quote is already sent: keep going, record the failure for follow-up
            ok, ref, detail, skipped = False, None, f"{type(e).__name__}: {str(e)[:300]}", False
        rec = TmsRecord(request_id=req.id, quote_id=quote.id, recorder=describe(self.tms), ok=ok, reference=ref,
                        skipped=skipped, detail=detail, payload={k: v for k, v in payload.items() if k != "accept_url"})
        s.add(rec)
        action = "tms_skipped" if skipped else "tms_recorded" if ok else "tms_failed"
        s.add(AuditEntry(actor=user, action=action, request_id=req.id,
                         detail={"recorder": rec.recorder, "reference": ref, "detail": detail}))
        return {"ok": ok, "recorder": rec.recorder, "reference": ref, "detail": detail, "skipped": skipped}

    def retry_tms(self, s: Session, request_id: str, user: str) -> dict:
        """Record the request's sent quote in the TMS again after a failed or skipped attempt (a skipped quote can be
        retried once a fallback target is configured)."""
        req = s.get(Request, request_id)
        if req is None or req.result is None:
            raise ActionRefused("request not found", 404)
        quote = s.scalar(select(Quote).where(Quote.request_id == request_id).order_by(Quote.id.desc()))
        if quote is None:
            raise ActionRefused("no quote has been sent for this request")
        last = s.scalar(select(TmsRecord).where(TmsRecord.quote_id == quote.id).order_by(TmsRecord.id.desc()))
        if last is not None and last.ok and not last.skipped:
            raise ActionRefused("this quote is already recorded in the TMS")
        result = self._record_tms(s, req, req.result.record, quote, self.accept_url(quote.token), user)
        s.commit()
        return {"tms": result}

    def quote_view(self, quote: Quote | None) -> dict | None:
        if quote is None:
            return None
        return {"ref": quote.quote_ref, "accept_url": self.accept_url(quote.token), "price": quote.price_eur,
                "accepted_at": quote.acceptance.at if quote.acceptance else None}

    # --- customer acceptance ------------------------------------------------------------------
    @staticmethod
    def find_quote(s: Session, token: str) -> Quote | None:
        if not token or len(token) > 100:
            return None
        quote = s.scalar(select(Quote).where(Quote.token == token))
        # compare in constant time as well, so the lookup leaks nothing about near matches
        return quote if quote is not None and secrets.compare_digest(quote.token, token) else None

    def expired(self, quote: Quote) -> bool:
        """Past its valid-until date. Not checked in demo mode: the demo data is dated in the past."""
        return (not self.demo) and bool(quote.valid_until) and date.fromisoformat(quote.valid_until) < date.today()

    def accept(self, s: Session, quote: Quote, ip: str | None, user_agent: str | None) -> bool:
        """Record the acceptance once. Returns False when it was already accepted or has expired."""
        if quote.acceptance is not None or self.expired(quote):
            return False
        log = self.log(s, quote.request_id)
        req = s.get(Request, quote.request_id)
        st = status_of(req.result.bucket, log)
        if st.key != "pending":
            return False
        s.add(Acceptance(quote_id=quote.id, ip=(ip or "")[:64], user_agent=(user_agent or "")[:400]))
        s.add(Decision(request_id=quote.request_id, action="accepted", by_user="customer",
                       price_eur=quote.price_eur, margin=quote.margin))
        s.add(AuditEntry(actor="customer", action="quote_accepted", request_id=quote.request_id,
                         detail={"quote": quote.quote_ref, "price_eur": quote.price_eur, "ip": ip}))
        s.commit()
        return True


__all__ = ["ActionRefused", "Desk", "Status", "status_of", "reprice", "parse_margin", "iso_now"]
