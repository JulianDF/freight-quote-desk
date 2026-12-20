"""Start-up checks of the server (called by main.create_app before it serves anything): implicit demo
mode, the default database password, and demo and live data never sharing one database."""
from __future__ import annotations

import logging

from sqlalchemy import delete, func, select
from sqlalchemy.engine import make_url

from quote_desk import config

from . import auth
from .db import Acceptance, AuditEntry, Base, Quote, User
from .db import Request as RequestRow

log = logging.getLogger("quote_desk.app")

DEFAULT_POSTGRES_PASSWORD = "quote_desk"  # docker-compose.yml's default when POSTGRES_PASSWORD is not set
# Variables that belong to this app: any of them set means a real installation is being configured.
APP_VARIABLE_PREFIXES = ("QUOTE_DESK_", "GRAPH_", "WEBFORM_", "SMTP_", "TMS_", "GOFREIGHT_")
APP_VARIABLES = {"EMAIL_SENDER", "ANTHROPIC_API_KEY", "OPENAI_API_KEY"}
# ...except these, which the demo itself may use (docker-compose.yml sets QUOTE_DESK_DATA_DIR by default).
IMPLICIT_DEMO_ALLOWED = {"QUOTE_DESK_DEMO", "QUOTE_DESK_DATA_DIR", "QUOTE_DESK_PORT", "QUOTE_DESK_BRAND_DIR"}
COMPOSE_DATABASE_URL = "postgresql+psycopg://quote_desk:{password}@db:5432/quote_desk"
DEMO_SOURCE = "demo"  # Request.source of the synthetic requests pipeline.seed_demo loads
DEMO_SEEDED_ACTION = "demo_seeded"  # the audit entry seed_demo writes: this database holds the demo


def check_implicit_demo(env, settings: config.AppSettings) -> None:
    """With QUOTE_DESK_DEMO unset and no model provider the app would start in demo mode: login
    admin / admin, every connector simulated. Refuse when any other setting of the app is present (keys,
    secret key, admin user or password, public address, connectors, a database of your own), so a
    forgotten provider never silently turns a real installation into the demo. Only the variables the
    default `docker compose up` sets are allowed."""
    if not settings.demo or (env.get("QUOTE_DESK_DEMO") or "").strip():
        return
    compose_url = COMPOSE_DATABASE_URL.format(password=(env.get("POSTGRES_PASSWORD") or "").strip()
                                              or DEFAULT_POSTGRES_PASSWORD)
    names = []
    for k in sorted(env.keys()):
        if not (k.startswith(APP_VARIABLE_PREFIXES) or k in APP_VARIABLES) or k in IMPLICIT_DEMO_ALLOWED:
            continue
        value = (env.get(k) or "").strip()
        if not value or (k == "QUOTE_DESK_DATABASE_URL" and value == compose_url):
            continue
        names.append(k)
    if names:
        raise auth.StartupRefused(
            "refusing to start: QUOTE_DESK_DEMO is not set and no model provider is configured "
            "(QUOTE_DESK_LLM_PROVIDER is empty), so the app would start in demo mode (login admin / admin, "
            f"everything simulated) and ignore these settings: {', '.join(names)}. Set "
            "QUOTE_DESK_LLM_PROVIDER (and its API key) to run with your settings, or set QUOTE_DESK_DEMO=1 "
            "to run the demo on purpose (see .env.example)")


def check_database_password(settings: config.AppSettings) -> None:
    if settings.demo:
        return
    try:
        password = make_url(settings.database_url).password
    except Exception as e:  # an unparsable URL fails later, when the engine is made, with a clear error
        log.debug("database URL not parsed for the password check: %s", type(e).__name__)
        return
    if password == DEFAULT_POSTGRES_PASSWORD:
        raise auth.StartupRefused('refusing to start outside demo mode with the default database password '
                                  '"quote_desk": set POSTGRES_PASSWORD (Compose) or change the password in '
                                  "QUOTE_DESK_DATABASE_URL")


def check_demo_database(sessions, settings: config.AppSettings) -> int:
    """Keep the demo and real data apart; returns the number of demo requests deleted.

    Demo mode refuses a database that holds real requests (it would serve them with the demo login and
    simulated connectors). Requests typed in while the demo ran (manual intake) are fine in a database the
    demo seeded (it carries the demo_seeded audit entry). Outside demo mode the app refuses a database
    that holds the demo requests or the demo marker, unless QUOTE_DESK_PURGE_DEMO_DATA=1, which deletes
    the demo requests (with everything that refers to them), the user accounts and the marker first."""
    with sessions() as s:
        demo_rows = s.scalar(select(func.count()).select_from(RequestRow).where(RequestRow.source == DEMO_SOURCE))
        other_rows = s.scalar(select(func.count()).select_from(RequestRow).where(RequestRow.source != DEMO_SOURCE))
        marked = s.scalar(select(func.count()).select_from(AuditEntry).where(AuditEntry.action == DEMO_SEEDED_ACTION))
        if settings.demo:
            if other_rows and not marked:
                raise auth.StartupRefused(
                    f"refusing to start in demo mode: the database holds {other_rows} real request(s) "
                    "(not from the demo). Demo mode allows the login admin / admin and simulates every "
                    "connector, so it must not run on a live database: point QUOTE_DESK_DATABASE_URL at "
                    "another database for the demo")
            return 0
        if not demo_rows and not marked:
            return 0
        if not settings.purge_demo_data:
            raise auth.StartupRefused(
                f"refusing to start outside demo mode: the database holds the synthetic demo data "
                f"({demo_rows} demo request(s)). Use an empty database, or set QUOTE_DESK_PURGE_DEMO_DATA=1 "
                "once to delete the demo requests at start-up")
        ids = list(s.scalars(select(RequestRow.id).where(RequestRow.source == DEMO_SOURCE)))
        for start in range(0, len(ids), 500):
            chunk = ids[start:start + 500]
            quote_ids = select(Quote.id).where(Quote.request_id.in_(chunk))
            s.execute(delete(Acceptance).where(Acceptance.quote_id.in_(quote_ids)))
            # every table with a request_id (audit log included), dependants before what they refer to
            for table in reversed(Base.metadata.sorted_tables):
                if "request_id" in table.c:
                    s.execute(delete(table).where(table.c.request_id.in_(chunk)))
            s.execute(delete(RequestRow).where(RequestRow.id.in_(chunk)))
        s.execute(delete(AuditEntry).where(AuditEntry.action == DEMO_SEEDED_ACTION))
        # accounts added while the demo ran (behind the published admin / admin login) must not carry over
        users = s.execute(delete(User)).rowcount or 0
        s.add(AuditEntry(actor="system", action="demo_purged", detail={"requests": len(ids), "users": users}))
        s.commit()
        log.warning("QUOTE_DESK_PURGE_DEMO_DATA: deleted %s demo request(s); %s other request(s) kept",
                    len(ids), other_rows)
        return len(ids)
