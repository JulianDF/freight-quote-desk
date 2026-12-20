import smtplib
from datetime import datetime, timezone

import pytest

from quote_desk.connectors import (ConnectorError, ConnectorNotConfigured, EmailSender, EventReference,
                                   InboundMessage, MailboxReader, TmsRecorder, build_connectors)
from quote_desk.connectors.microsoft_graph import GraphEmailSender
from quote_desk.connectors.simulated import SimulatedEmailSender, SimulatedMailbox, SimulatedTms
from quote_desk.connectors.smtp_email import SmtpEmailSender
from quote_desk.connectors.tms_generic import CompositeTmsRecorder, FileExportRecorder


class FakeSMTP:
    instances = []

    def __init__(self, host, port, timeout=None):
        self.host, self.port, self.calls, self.sent = host, port, [], []
        FakeSMTP.instances.append(self)

    def __enter__(self): return self
    def __exit__(self, *a): return False
    def ehlo(self): self.calls.append("ehlo")
    def starttls(self, context=None): self.calls.append("starttls")
    def login(self, u, p): self.calls.append(("login", u, p))
    def send_message(self, msg): self.sent.append(msg)


def test_smtp_message_and_starttls_order():
    FakeSMTP.instances.clear()
    s = SmtpEmailSender("smtp.example.test", 587, "user", "pw", "Quotes <quotes@desk.test>", smtp_factory=FakeSMTP)
    res = s.send("pat@customer.test", "Your quote", "Price 410 EUR", html="<p>Price 410 EUR</p>",
                 reply_to_external_id="orig-1@customer.test")
    smtp = FakeSMTP.instances[0]
    assert (smtp.host, smtp.port) == ("smtp.example.test", 587)
    assert smtp.calls == ["ehlo", "starttls", "ehlo", ("login", "user", "pw")]  # login only after TLS
    msg = smtp.sent[0]
    assert msg["From"] == "Quotes <quotes@desk.test>" and msg["To"] == "pat@customer.test"
    assert msg["Subject"] == "Your quote" and msg["In-Reply-To"] == "<orig-1@customer.test>"
    assert msg.get_body(("plain",)).get_content().strip() == "Price 410 EUR"
    assert "<p>" in msg.get_body(("html",)).get_content()
    assert res.ok and res.reference == msg["Message-ID"]


def test_smtp_no_login_when_user_empty_and_errors_wrapped():
    FakeSMTP.instances.clear()
    SmtpEmailSender("h", 25, "", "", "a@b.test", smtp_factory=FakeSMTP).send("c@d.test", "s", "b")
    assert not any(isinstance(c, tuple) for c in FakeSMTP.instances[0].calls)

    class Boom(FakeSMTP):
        def send_message(self, msg): raise smtplib.SMTPRecipientsRefused({})
    with pytest.raises(ConnectorError):
        SmtpEmailSender("h", 25, "", "", "a@b.test", smtp_factory=Boom).send("c@d.test", "s", "b")


def test_simulated_round_trip(tmp_path):
    box = SimulatedMailbox()
    msg = InboundMessage("simulated", "m1", "pat@customer.test", "Pat", "Quote", "body",
                         datetime.now(timezone.utc))
    ref = box.deliver(msg)
    assert box.fetch(ref) is msg
    with pytest.raises(ConnectorError):
        box.fetch(EventReference("simulated", "nope"))
    mail = SimulatedEmailSender(tmp_path)
    r = mail.send("pat@customer.test", "Your quote", "text", reply_to_external_id="m1")
    assert r.ok and mail.sent[0]["reply_to_external_id"] == "m1"
    tms = SimulatedTms(tmp_path)
    q = {"quote_id": "Q-1", "price_eur": "410.00"}
    assert tms.record_quote(q).ok and tms.record_quote(q).duplicate
    assert (tmp_path / "sent_emails.jsonl").read_text().count("\n") == 1
    assert (tmp_path / "tms_quotes.jsonl").read_text().count("\n") == 1


def test_empty_env_gives_simulated_connectors():
    cs = build_connectors({})
    assert cs.demo_mode and cs.webhooks == {}
    assert isinstance(cs.readers["simulated"], SimulatedMailbox) and isinstance(cs.readers["simulated"], MailboxReader)
    assert isinstance(cs.email_sender, SimulatedEmailSender) and isinstance(cs.email_sender, EmailSender)
    assert isinstance(cs.tms, SimulatedTms) and isinstance(cs.tms, TmsRecorder)
    blanks = {k: "" for k in ("GRAPH_TENANT_ID", "GRAPH_CLIENT_ID", "GRAPH_CLIENT_SECRET", "GRAPH_MAILBOX",
                              "GRAPH_WEBHOOK_CLIENT_STATE", "WEBFORM_WEBHOOK_SECRET", "TMS_WEBHOOK_URL",
                              "TMS_WEBHOOK_SECRET", "TMS_EXPORT_DIR", "SMTP_HOST", "SMTP_FROM")}
    assert build_connectors(blanks).demo_mode


def test_partial_graph_config_is_refused_and_names_the_missing_variables():
    with pytest.raises(ConnectorNotConfigured) as e:
        build_connectors({"GRAPH_TENANT_ID": "t", "GRAPH_CLIENT_ID": "c"})
    assert all(name in str(e.value) for name in ("GRAPH_CLIENT_SECRET", "GRAPH_MAILBOX", "GRAPH_WEBHOOK_CLIENT_STATE"))


def test_full_config_builds_real_connectors(tmp_path):
    env = {"GRAPH_TENANT_ID": "t", "GRAPH_CLIENT_ID": "c", "GRAPH_CLIENT_SECRET": "s", "GRAPH_MAILBOX": "q@x.test",
           "GRAPH_WEBHOOK_CLIENT_STATE": "st", "WEBFORM_WEBHOOK_SECRET": "w",
           "TMS_WEBHOOK_URL": "https://t.example.test/h", "TMS_WEBHOOK_SECRET": "ts", "TMS_EXPORT_DIR": str(tmp_path)}
    cs = build_connectors(env)
    assert set(cs.webhooks) == {"microsoft_graph", "web_form"} and set(cs.readers) == {"microsoft_graph", "web_form"}
    assert isinstance(cs.email_sender, GraphEmailSender)  # no SMTP set, so Graph sends
    assert isinstance(cs.tms, CompositeTmsRecorder)
    assert not cs.demo_mode and cs.describe()["mailbox"] == "microsoft_graph"
    smtp = build_connectors({**env, "SMTP_HOST": "h", "SMTP_FROM": "a@b.test"})
    assert isinstance(smtp.email_sender, SmtpEmailSender)
    assert isinstance(build_connectors({**env, "TMS_WEBHOOK_URL": "", "TMS_WEBHOOK_SECRET": ""}).tms, FileExportRecorder)


def test_explicit_email_sender_choice_validated():
    with pytest.raises(ConnectorNotConfigured):
        build_connectors({"EMAIL_SENDER": "smtp"})
    with pytest.raises(ConnectorNotConfigured):
        build_connectors({"EMAIL_SENDER": "pigeon"})
    assert isinstance(build_connectors({"EMAIL_SENDER": "simulated", "SMTP_HOST": "h", "SMTP_FROM": "a@b.test"}).email_sender,
                      SimulatedEmailSender)
