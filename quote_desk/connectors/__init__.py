"""Framework-free connectors: mailbox input, web form input, email output and TMS output."""
from .base import (
                   Attachment,
                   ConnectorError,
                   ConnectorNotConfigured,
                   EmailSender,
                   EventReference,
                   InboundMessage,
                   InboundWebhook,
                   MailboxReader,
                   RecordResult,
                   SendResult,
                   TmsRecorder,
                   VerificationResult,
)
from .registry import ConnectorSet, build_connectors

__all__ = [
    "Attachment", "ConnectorError", "ConnectorNotConfigured", "ConnectorSet", "EmailSender",
    "EventReference", "InboundMessage", "InboundWebhook", "MailboxReader", "RecordResult",
    "SendResult", "TmsRecorder", "VerificationResult", "build_connectors",
]
