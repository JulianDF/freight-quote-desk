# Freight quote desk: guide for coding agents and contributors

AI-assisted quoting for freight price requests. The app reads incoming requests (mailbox, web form), extracts the shipment details with AI, prices the quote from the user's rate sheets with fixed rules, drafts the email and waits for a person to approve it. Python 3.11 or newer, FastAPI, SQLAlchemy, Postgres in Docker Compose or SQLite locally.

`README.md` covers what the app does and how to run it. `docs/architecture.md` describes the data model, endpoints, configuration and known limitations; `docs/connectors.md`, `docs/brand-kit.md` and `docs/rate-sheets.md` cover the connectors, the brand kit and the rate sheet import; `docs/live-checks.md` records what has been run against live services.

## Commands

Run from the repository root.

Create the environment and install with the test tools:

    python3 -m venv .venv
    .venv/bin/pip install -e ".[dev]"

Live extraction needs one provider extra, `".[anthropic]"` or `".[openai]"`; Postgres needs `".[postgres]"`.

Run all tests (no API key and no network needed; unset the keys so no test can reach a live provider):

    env -u OPENAI_API_KEY -u ANTHROPIC_API_KEY .venv/bin/python -m pytest

Run one test file, or one test:

    .venv/bin/python -m pytest tests/test_pricing.py
    .venv/bin/python -m pytest tests/test_rules.py::test_page_uses_the_brand_kit

Run the server locally (demo mode with a SQLite file in `var/` when nothing is set; settings come from the process environment, see `.env.example`), then open http://localhost:8000 (demo login `admin` / `admin`):

    .venv/bin/uvicorn quote_desk.app.main:create_app --factory --port 8000

Run with Docker Compose (app and Postgres, demo mode with no `.env`, published on 127.0.0.1 port 8000 or `QUOTE_DESK_PORT`):

    docker compose up

Build the offline single-file page (`out/quote-desk.html`) from the latest recorded run in the data folder, from a given run, or from the hand-written fixtures (`--out PATH` changes the output file):

    .venv/bin/python -m quote_desk.render
    .venv/bin/python -m quote_desk.render --run demo/runs/20260928-175421_all-v3.json
    .venv/bin/python -m quote_desk.render --fixtures

Import an Excel rate sheet workbook (`--dry-run` validates only, `--inspect` lists the sheets, `--replace` overwrites; exit code 0 ok, 1 validation errors, 2 rejected file; see `docs/rate-sheets.md`):

    .venv/bin/python -m quote_desk.rate_sheet_import rates.xlsx --out data/rate_sheets --dry-run
    .venv/bin/python -m quote_desk.rate_sheet_import rates.xlsx --out data/rate_sheets

Run batch extraction over the inbox in the data folder (needs `QUOTE_DESK_LLM_PROVIDER`; with `fake` it is offline, with `anthropic` or `openai` it makes paid calls):

    .venv/bin/python -m quote_desk.extract --all --name myrun
    .venv/bin/python -m quote_desk.extract --ids E0004,E0013 --name myrun   # or --ids @file; --no-cache skips the cache

Score a run against the expected labels of the synthetic demo set (subcommands `sample-ids`, `metrics RUN`, `sample RUN [--model M]`, `score RUN [--model M]`; `metrics` writes `<run>.metrics.json` next to the run):

    .venv/bin/python -m quote_desk.evaluate metrics demo/runs/20260928-175421_all-v3.json

## Architecture in brief

- Pipeline, in order: attachment parsing (`parse.py`), AI extraction (`extract.py`, through `providers/`), citation check (`citations.py`), linking of chasers, replies and duplicates (`rules.link_emails`), queue assessment (`rules.assess`), pricing (`pricing.price`). Only extraction calls a model.
- Every extracted field carries `value`, `source` ("body", or an attachment name optionally followed by `!<cell>` or ` p.<n>`) and `quote` (`schema.py`). `citations.check` marks each value `confirmed`, `unconfirmed` or `absent`; unconfirmed values are never used downstream.
- Queue buckets: `ready`, `missing_info`, `senior_review`, `unreadable`, `not_request`. First match wins (`rules._assess`): linked follow-up, not a request, unreadable, missing information, pricing problem, senior review, ready.
- Providers (`quote_desk/providers/`): a `Provider` protocol with one structured-output call. `QUOTE_DESK_LLM_PROVIDER` (`anthropic`, `openai`, `fake`) selects it; per-provider defaults are in `config.LLM_DEFAULTS`. SDKs are imported only when a provider is built. `tests/conftest.py` pins the provider to `openai` with fake clients for the test session.
- Brand kit (`brand.py`): company name, sign-offs and colours come from `brand.json` in the brand folder (`QUOTE_DESK_BRAND_DIR`, default `brand/default/`), or from the kit saved on the Branding screen; never from code.
- Server (`quote_desk/app/`): `main.py` (`create_app`, routes, start-up checks), `auth.py`, `db.py`, `pipeline.py`, `inbound.py`, `workflow.py`, `quote_email.py`, `desk.py`, `integrations.py`, `webhooks.py`, `admin.py`, `ports.py`. Details in `docs/architecture.md`.
- Connectors (`quote_desk/connectors/`): one module per target system; `registry.build_connectors(env)` turns environment variables into a connector set, with simulated connectors when the variables are empty.
- Demo mode (`config.is_demo()`): `QUOTE_DESK_DEMO=1`, or the variable empty and no provider set. With an empty database the app loads the recorded run and inbox from `demo/` and calls no model.

## Conventions

- The model never sets a price. Prices come from the rate sheets and the rules in `pricing.py`, with constants in `config.py`. Each cost line names its rate sheet, row and valid dates.
- Approval, the margin floor, the senior-review threshold and quote validity are enforced on the server (`workflow.py`) with Decimal arithmetic. The browser's price is never used.
- Connectors have no web framework dependency: the app passes headers, raw body and query and acts on the result. They are tested against mocks and stubs (`httpx.MockTransport`); tests never use the network.
- Configuration comes from environment variables. `.env.example` lists every variable with an empty value; never commit a real `.env`.
- The fictional demo company's name appears only in `demo/` and `brand/default/`. `tests/test_repo_hygiene.py` checks this, and that committed files carry no local absolute paths.
- Only `quote_desk/evaluate.py` reads the expected labels (`ground_truth.jsonl`); `tests/test_guardrails.py` checks this.
- Do not claim that a connector or model provider was tested against a live service unless it was. `docs/live-checks.md` records what has been run live; record any new live check there.
- When behaviour changes, add or update a test.
