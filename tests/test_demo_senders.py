"""Every bundled demo email must have a sender the desk can reply to."""
from __future__ import annotations

import json
from pathlib import Path

from quote_desk.addresses import recipient_problem

INBOX = Path(__file__).resolve().parents[1] / "demo" / "inbox" / "emails.jsonl"


def test_every_demo_sender_is_a_valid_address():
    emails = [json.loads(line) for line in INBOX.read_text(encoding="utf-8").splitlines() if line]
    assert len(emails) == 300
    problems = {e["email_id"]: p for e in emails if (p := recipient_problem(e["from_email"]))}
    assert problems == {}
