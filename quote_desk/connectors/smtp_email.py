"""Outbound email through SMTP, standard library only: STARTTLS (port 587) or implicit TLS (port 465).

Variables: SMTP_HOST, SMTP_PORT (default 587), SMTP_USER, SMTP_PASSWORD, SMTP_FROM, and SMTP_SECURITY
(starttls or ssl; default ssl when SMTP_PORT is 465, otherwise starttls).
SMTP_USER and SMTP_PASSWORD may be empty for a relay that does not require login.
Once the server has accepted the message, an error while closing the connection is ignored, so a
sent email is never reported as failed.
"""
from __future__ import annotations

import logging
import smtplib
import ssl
from collections.abc import Mapping
from email.message import EmailMessage
from email.utils import formatdate, make_msgid

from .base import ConnectorError, ConnectorNotConfigured, SendResult, clean, single_address

log = logging.getLogger("quote_desk.smtp")


SECURITY_MODES = ("starttls", "ssl")


class SmtpEmailSender:
    def __init__(self, host: str, port: int, user: str, password: str, sender: str, *,
                 smtp_factory=None, timeout: float = 30.0, security: str | None = None) -> None:
        if not (host and sender):
            raise ConnectorNotConfigured("SMTP_HOST and SMTP_FROM must be set")
        security = (security or ("ssl" if port == 465 else "starttls")).lower()
        if security not in SECURITY_MODES:
            raise ConnectorNotConfigured("SMTP_SECURITY must be starttls or ssl")
        self.host, self.port, self.user, self.password, self.sender = host, port, user, password, sender
        self.security = security
        self._factory = smtp_factory or (smtplib.SMTP_SSL if security == "ssl" else smtplib.SMTP)
        self._timeout = timeout

    def build_message(self, to: str, subject: str, body_text: str, *,
                      reply_to_external_id: str | None = None, html: str | None = None) -> EmailMessage:
        msg = EmailMessage()
        msg["From"], msg["To"], msg["Subject"] = self.sender, to, subject
        msg["Date"] = formatdate(localtime=False)
        msg["Message-ID"] = make_msgid(domain=self.sender.rsplit("@", 1)[-1].strip("> ") or None)
        if reply_to_external_id:
            # For SMTP the external id is the original RFC 5322 Message-ID, when the caller has it.
            ref = reply_to_external_id if reply_to_external_id.startswith("<") else f"<{reply_to_external_id}>"
            msg["In-Reply-To"] = ref
            msg["References"] = ref
        msg.set_content(body_text)
        if html:
            msg.add_alternative(html, subtype="html")
        return msg

    def send(self, to: str, subject: str, body_text: str, *,
             reply_to_external_id: str | None = None, html: str | None = None) -> SendResult:
        to = single_address(to)  # one recipient only: no list, display name or header injection
        try:
            msg = self.build_message(to, subject, body_text, reply_to_external_id=reply_to_external_id, html=html)
        except ValueError as exc:  # e.g. a line break in the subject
            raise ConnectorError(f"email could not be built: {exc}") from exc
        smtp = None
        try:
            if self.security == "ssl":
                smtp = self._factory(self.host, self.port, timeout=self._timeout,
                                     context=ssl.create_default_context())
                smtp.ehlo()
            else:
                smtp = self._factory(self.host, self.port, timeout=self._timeout)
                smtp.ehlo()
                smtp.starttls(context=ssl.create_default_context())
                smtp.ehlo()
            if self.user:
                smtp.login(self.user, self.password)
            smtp.send_message(msg)
        except (smtplib.SMTPException, OSError) as exc:
            _close(smtp)
            raise ConnectorError(f"SMTP send failed: {exc.__class__.__name__}") from exc
        _close(smtp)  # the message is accepted: a failure while saying goodbye does not undo that
        return SendResult(ok=True, reference=msg["Message-ID"], detail=f"sent via {self.host}:{self.port}")


def _close(smtp) -> None:
    if smtp is None:
        return
    try:
        smtp.quit()
    except Exception as exc:
        log.debug("SMTP QUIT failed after the message was accepted: %s: %s", type(exc).__name__, exc)
        try:
            smtp.close()
        except Exception as exc2:
            log.debug("SMTP close failed: %s: %s", type(exc2).__name__, exc2)


def from_env(env: Mapping[str, str]) -> SmtpEmailSender | None:
    host, sender = clean(env, "SMTP_HOST"), clean(env, "SMTP_FROM")
    if not (host and sender):
        others = [k for k in ("SMTP_PORT", "SMTP_USER", "SMTP_PASSWORD", "SMTP_SECURITY") if clean(env, k)]
        if host or sender or others:
            missing = [k for k, v in (("SMTP_HOST", host), ("SMTP_FROM", sender)) if not v]
            raise ConnectorNotConfigured(f"SMTP settings are incomplete: {' and '.join(missing)} must be set "
                                         "(or clear every SMTP_* variable)")
        return None
    port = clean(env, "SMTP_PORT")
    try:
        number = int(port) if port else 587
    except ValueError as exc:
        raise ConnectorNotConfigured("SMTP_PORT must be a number") from exc
    return SmtpEmailSender(host, number, clean(env, "SMTP_USER"),
                           env.get("SMTP_PASSWORD") or "", sender, security=clean(env, "SMTP_SECURITY") or None)
