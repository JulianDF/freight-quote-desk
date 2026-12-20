"""Shared helpers for the server application tests (imported by tests/test_app*.py; holds no tests).

Every app is built with an explicit environment mapping, a SQLite file in tmp_path, the fake model
provider or none, and the simulated outputs. No network, no key.
"""
from __future__ import annotations

import json
import re
import shutil
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from quote_desk import config
from quote_desk.app.main import create_app
from quote_desk.app.ports import RecordResult, SendResult

DEMO_ENV = {"QUOTE_DESK_DEMO": "1"}
LIVE_SECRET = "test-secret-key-0123456789abcdef"
LIVE_PASSWORD = "a-long-test-password"

# A neutral request (no company names), with what a model would return for it.
MESSAGE = {
    "from_name": "Test Buyer", "from_email": "buyer@example.com", "subject": "Quote request Frankfurt - Rotterdam",
    "received_at": "2026-09-07 07:42",
    "body": "Hello,\n\nplease quote:\n\nPick-up: 60311 Frankfurt\nDelivery: Rotterdam (NL)\n"
            "Ready for pick-up: September 15\nFull truck (13.6 ldm)\nGross weight: 8.6 t\n\nThanks",
}
_EMPTY = {"value": None, "source": None, "quote": None}
EXTRACTION = {
    "email_id": "x", "kind": "quote_request", "language": "en", "service": "ftl",
    "origin_city": {"value": "Frankfurt", "source": "body", "quote": "Pick-up: 60311 Frankfurt"},
    "destination_city": {"value": "Rotterdam", "source": "body", "quote": "Delivery: Rotterdam (NL)"},
    "destination_country": {"value": "NL", "source": "body", "quote": "Rotterdam (NL)"},
    "pickup_date": {"value": "2026-09-15", "source": "body", "quote": "Ready for pick-up: September 15"},
    "gross_weight_kg": {"value": 8600.0, "source": "body", "quote": "Gross weight: 8.6 t"},
    "loading_metres": {"value": 13.6, "source": "body", "quote": "Full truck (13.6 ldm)"},
}


class RecordingSender:
    name = "recording"
    simulated = True

    def __init__(self):
        self.sent = []

    def send(self, to, subject, body_text, *, reply_to_external_id=None, html=None):
        self.sent.append({"to": to, "subject": subject, "body": body_text})
        return SendResult(ok=True, reference=f"msg-{len(self.sent)}")


class RecordingTms:
    name = "recording-tms"
    simulated = True

    def __init__(self):
        self.quotes = []

    def record_quote(self, quote):
        self.quotes.append(quote)
        return RecordResult(ok=True, reference=f"tms-{quote['quote_id']}")


def env_for(tmp_path: Path, name: str = "db", **extra) -> dict:
    return {"QUOTE_DESK_DATABASE_URL": f"sqlite:///{tmp_path / (name + '.sqlite3')}", **extra}


def live_env(tmp_path: Path, **extra) -> dict:
    data = tmp_path / "data"
    if not (data / "rate_sheets").exists():
        shutil.copytree(config.DEMO_DIR / "rate_sheets", data / "rate_sheets")  # stands in for the user's sheets
    extra.setdefault("QUOTE_DESK_PUBLIC_URL", "http://localhost:8000")  # required outside demo mode
    # Outside demo mode simulated outputs must be chosen explicitly (integrations.unintended_simulation):
    # opt in, unless the test configures a real sender or TMS target itself.
    if not any(k.startswith(("SMTP_", "GRAPH_", "EMAIL_SENDER")) for k in extra):
        extra["EMAIL_SENDER"] = "simulated"
    if not any(k.startswith(("TMS_", "GOFREIGHT_")) for k in extra):
        extra["TMS_PROVIDER"] = "simulated"
    return env_for(tmp_path, "live", QUOTE_DESK_DEMO="0", QUOTE_DESK_SECRET_KEY=LIVE_SECRET,
                   QUOTE_DESK_ADMIN_PASSWORD=LIVE_PASSWORD, QUOTE_DESK_DATA_DIR=str(data), **extra)


@pytest.fixture(autouse=True)
def restore_data_dir():
    """create_app points the pipeline at its data folder; put the demo folder back for the other tests."""
    original = config.DATA_DIR
    yield
    config.use_data_dir(original)


@pytest.fixture(scope="session")
def seeded_db(tmp_path_factory) -> Path:
    """A demo database seeded once (300 requests); each test works on its own copy."""
    folder = tmp_path_factory.mktemp("seeded")
    original = config.DATA_DIR
    try:
        app = create_app(environ=env_for(folder, "seed", **DEMO_ENV))
        app.state.engine.dispose()  # closes the last connection, so SQLite folds its WAL into the file
    finally:
        config.use_data_dir(original)
    return folder / "seed.sqlite3"


def demo_client(tmp_path: Path, seeded_db: Path, **kwargs) -> TestClient:
    target = tmp_path / "demo.sqlite3"
    shutil.copy(seeded_db, target)
    app = create_app(environ={"QUOTE_DESK_DATABASE_URL": f"sqlite:///{target}", **DEMO_ENV}, **kwargs)
    return TestClient(app)


def login(client: TestClient, user: str = "admin", password: str = "admin"):
    page = client.get("/login")
    csrf = re.search(r'name="csrf" value="([^"]+)"', page.text).group(1)
    return client.post("/login", data={"username": user, "password": password, "csrf": csrf}, follow_redirects=False)


def csrf(client: TestClient) -> str:
    return client.get("/api/desk").json()["meta"]["server"]["csrf"]


def act(client: TestClient, request_id: str, token: str, **payload):
    return client.post(f"/api/requests/{request_id}/actions", json=payload, headers={"X-CSRF-Token": token})


def first_in_bucket(client: TestClient, bucket: str, service: str | None = None) -> dict:
    for row in client.get("/api/requests", params={"bucket": bucket}).json()["requests"]:
        if "@" not in row["from_email"]:  # the desk refuses to send to an invalid address
            continue
        rec = client.get(f"/api/requests/{row['id']}").json()
        draft = rec["assessment"]["draft"]
        if service is None or (draft and draft["service"] == service):
            return rec
    raise AssertionError(f"no {bucket} request for {service}")


def payload_of(html: str) -> dict:
    return json.loads(re.search(r'<script id="desk-data" type="application/json">(.*?)</script>', html, re.S).group(1))
