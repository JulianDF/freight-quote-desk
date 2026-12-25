# Freight quote desk: guide for coding agents and contributors

AI-assisted quoting for freight price requests. The app reads incoming requests (mailbox, web form), extracts the shipment details with AI, prices the quote from the user's rate sheets with fixed rules, drafts the email and waits for a person to approve it. Python 3.11 or newer, FastAPI, SQLAlchemy, Postgres in Docker Compose or SQLite locally.

`README.md` covers what the app does and how to run it. `docs/architecture.md` describes the data model, endpoints, configuration and known limitations; `docs/connectors.md`, `docs/brand-kit.md` and `docs/rate-sheets.md` cover the connectors, the brand kit and the rate sheet import; `docs/live-checks.md` records what has been run against live services.

## Commands

Run from the repository root.

Create the environment and install with the test tools:

    python3 -m venv .venv
    .venv/bin/pip install -c constraints.txt -e ".[dev]"

`constraints.txt` pins the versions of the working environment (taken on Python 3.12; the project needs 3.11 or newer). Live extraction needs one provider extra, `".[anthropic]"` or `".[openai]"`; Postgres needs `".[postgres]"` (`constraints.txt` does not pin psycopg). The command-line tools are also installed as `quote-desk-render`, `quote-desk-extract`, `quote-desk-evaluate` and `quote-desk-import-rates` (`[project.scripts]` in `pyproject.toml`); like `python -m quote_desk...` they read `brand/` and `demo/` next to the package, so they need a checkout or an editable install.

Lint (ruff, configured in `pyproject.toml`; the same command runs in CI):

    .venv/bin/ruff check .

Run all tests (no API key and no network needed. The test session also strips the provider keys, keeps the developer's `.env` out and redirects the extraction cache to a temporary folder, so tests do not write to `cache/`; keep unsetting the keys anyway, so nothing can reach a live provider if that guard is ever broken):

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

Import an Excel rate sheet workbook (`--dry-run` validates only, `--inspect` lists the sheets, `--replace` overwrites; exit code 0 ok, 1 validation errors (a header-only workbook too), 2 rejected file or invalid mapping or arguments; see `docs/rate-sheets.md`):

    .venv/bin/python -m quote_desk.rate_sheet_import rates.xlsx --out data/rate_sheets --dry-run
    .venv/bin/python -m quote_desk.rate_sheet_import rates.xlsx --out data/rate_sheets

Run batch extraction over the inbox in the data folder (needs `QUOTE_DESK_LLM_PROVIDER`; with `fake` it is offline, with `anthropic` or `openai` it makes paid calls):

    .venv/bin/python -m quote_desk.extract --all --name myrun
    .venv/bin/python -m quote_desk.extract --ids E0004,E0013 --name myrun   # or --ids @file; --no-cache skips the cache

Score a run against the expected labels of the synthetic demo set (subcommands `sample-ids`, `metrics RUN`, `sample RUN [--model M]`, `score RUN [--model M]`; `metrics` writes `<run>.metrics.json` next to the run):

    .venv/bin/python -m quote_desk.evaluate metrics demo/runs/20260928-175421_all-v3.json

## Architecture in brief

- Pipeline, in order: attachment parsing (`parse.py`), AI extraction (`extract.py`, through `providers/`), citation check (`citations.py`), linking of chasers, replies and duplicates (`rules.link_emails`), queue assessment (`rules.assess`), pricing (`pricing.price`). Only extraction calls a model.
- Every extracted field carries `value`, `source` ("body", or an attachment name optionally followed by `!<cell>` or ` p.<n>`) and `quote` (`schema.py`). `citations.check` marks each value `confirmed`, `unconfirmed` or `absent`; unconfirmed values are never used downstream. Quoted reply history, attachment names and parser markers are not citable, and a quote must be found in the source the field names. The check does not prove the quote is the right one, and a scan cannot yield a confirmed field. Email and attachments reach the model inside per-request delimited tags, as untrusted input.
- Queue buckets: `ready`, `missing_info`, `senior_review`, `unreadable`, `not_request`. First match wins (`rules._assess`): possible prompt injection (senior review); linked follow-up (not a request); not a request (senior review instead when origin, destination and cargo are confirmed); unreadable; service conflict (senior review); missing information, including a quantity the pricing engine refuses; senior review (dangerous goods, which fail closed on a deterministic en/de/it scan, out of gauge, pricing flags, or an otherwise ready request with an unreadable or scanned attachment); ready. Linking needs the same sender or company domain (free-mail excluded), a 60-day window, and uses In-Reply-To/References headers and our own `Q-<id>` references; a chaser from another sender is linked but flagged.
- Providers (`quote_desk/providers/`): a `Provider` protocol with one structured-output call. `QUOTE_DESK_LLM_PROVIDER` (`anthropic`, `openai`, `fake`) selects it; per-provider defaults are in `config.LLM_DEFAULTS`. SDKs are imported only when a provider is built. `tests/conftest.py` pins the provider to `openai` with fake clients for the test session. Errors are classified: a bad key or unknown model stops extraction without escalation, transient errors get bounded retries, a refusal, truncated output or a schema failure escalates to the fallback model. Input size, timeouts and output caps are constants in `config.py`.
- Brand kit (`brand.py`): company name, sign-offs and colours come from `brand.json` in the brand folder (`QUOTE_DESK_BRAND_DIR`, default `brand/default/`), or from the kit saved on the Branding screen; never from code.
- Server (`quote_desk/app/`): `main.py` (the `create_app` factory: configuration checks, objects, middleware), `startup.py` (start-up checks, demo and live data kept apart), `security.py` (security headers with a CSP script nonce, login and CSRF guard, body limit), `context.py`, `routes_public.py` (`/healthz`, login, accept page), `routes_desk.py` (desk page and `/api/...`), `routes_users.py` and `accounts.py` (the Users screen, password hashing, account rules, roles), `auth.py`, `db.py`, `pipeline.py`, `inbound.py`, `workflow.py`, `quote_email.py`, `desk.py`, `integrations.py`, `webhooks.py`, `admin.py`, `ports.py`; `quote_desk/addresses.py` is the one-plain-address check. Details in `docs/architecture.md`.
- Connectors (`quote_desk/connectors/`): one module per target system; `registry.build_connectors(env)` turns environment variables into a connector set, with simulated connectors when the variables are empty.
- Demo mode (`config.is_demo()`): `QUOTE_DESK_DEMO=1`, or the variable empty and no provider set; the implicit form is refused when any other app setting is present. With an empty database the app loads the recorded run and inbox from `demo/` and calls no model. Demo and live data never share a database (see `docs/architecture.md`, Modes). Outside demo mode the app needs a secret key of 32 characters or more, an admin password of 12 or more, an https `QUOTE_DESK_PUBLIC_URL`, and an explicit `EMAIL_SENDER=simulated` / `TMS_PROVIDER=simulated` if a simulated sender or TMS is wanted.

## Conventions

- The model never sets a price. Prices come from the rate sheets and the rules in `pricing.py`, with constants in `config.py`. Each cost line names its rate sheet, row and valid dates.
- Approval, the margin floor, the senior-review threshold and quote validity are enforced on the server (`workflow.py`) with Decimal arithmetic. The browser's price is never used. A price is never below cost, and rounding never takes the margin below the floor. Decisions are serialised per request, and each email is claimed in the database before it is sent.
- Accounts: the admin from the environment is the bootstrap account and is never stored; other accounts (`senior`, `rep`) are rows in `users`, added by the admin. Roles are enforced on the server: administration paths are refused for non-admins before the route runs (`security.ADMIN_PATHS`), a rep cannot give a senior approval, and a senior approval is refused for the person who escalated the request while another active senior-capable account exists (`workflow.Desk.apply`, `accounts.other_senior_capable`). The page only hides what a role cannot do. A new admin-only route goes under one of the `ADMIN_PATHS` prefixes; a new audit action is admin-only until its name is added to `security.DESK_AUDIT_PREFIXES`. The login limiter has no key for a name alone (`auth.login_keys`). Every audit entry carries the real user name.
- A change to what the documents state (limits, exit codes, endpoints, variables) goes into the matching document in the same change; `.env.example` and the code must name the same variables.
- Connectors have no web framework dependency: the app passes headers, raw body and query and acts on the result. Their tests use `httpx.MockTransport` and never use the network.
- Configuration comes from environment variables. `.env.example` lists every variable with an empty value; never commit a real `.env`.
- The fictional demo company's name appears only in `demo/` and `brand/default/`. `tests/test_repo_hygiene.py` checks this, and that committed files carry no local absolute paths.
- Only `quote_desk/evaluate.py` reads the expected labels (`ground_truth.jsonl`); `tests/test_guardrails.py` checks this.
- Record what was verified and how (date, set-up, data, result) in `docs/live-checks.md`. Label synthetic data as synthetic wherever results are reported, and never claim testing that did not happen. Public docs describe what was verified; track open checks outside the repository.
- When behaviour changes, add or update a test.
