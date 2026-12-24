# Freight Quote Desk

Freight forwarders can turn an email or web request into a quote for review. AI extracts shipment details, fixed rules calculate prices from Excel rate sheets, and a rep approves each quote. The model never sets a price.

[Watch the walkthrough](https://julianfeder.me/work/freight-quote-desk/) · [Run locally](#how-to-run-it) · [Testing](#development-and-tests) · [Deployment limits](#limitations)

[![Freight Quote Desk walkthrough preview](https://julianfeder.me/media/freight-walkthrough.jpg)](https://julianfeder.me/work/freight-quote-desk/)

## Business problem

Spot-quote requests reach a freight forwarder by email, web form and phone, and each waits until a rep has time. They arrive in a shared mailbox, in personal inboxes and through a web form. The rep retypes the cargo details, finds a rate in Excel sheets, calculates on paper, retypes the quote into the transport management system (TMS) and sends it.

## Workflow and integrations

```mermaid
flowchart TD
  A[Microsoft 365 mailbox or web form] --> B[AI extracts fields and cites sources]
  B --> C[Citation check]
  C --> D{Queue rules}
  D -->|Details complete| E[Automatic pricing]
  R[Excel rate sheets] --> E
  D -->|Missing information| M[Rep sends clarification email]
  M -.->|Customer reply, rep reopens| B
  E --> G[Rep approves, edits, escalates or rejects]
  G -->|Escalated or flagged for review| S[Senior approves or rejects]
  G -->|Approved| H[Email quote to customer]
  S -->|Approved| H
  H --> T[TMS: GoFreight for ocean quotes, or generic webhook or file export]
```

The diagram shows the main path. Requests that cannot be read, or are not quote requests, go to their own queues.

### Design decisions

The model only reads. Fixed rules price the quote, and each cost line points to a rate row, so the rep can trace the calculation. Each extracted field cites its source, and a value whose quoted text cannot be found there is not used. That check does not show the text describes the right shipment, so a person approves every quote before it is sent. When required details are missing, the desk drafts a clarification email for the rep to send.

### Validation

- **Recorded run, 300 synthetic emails** (`gpt-6-luna`, fallback `gpt-6-sol`, prompt `v3`). On the held-out half (150 emails not used to adjust the instructions), all 123 requests were fully correct on citation-confirmed values, and the queue matched the label on 150 of 150. The emails are templated and written by the same author as the prompts, so this is a regression check, not accuracy on a real inbox. See [how to read these numbers](demo/README.md#how-to-read-these-numbers).
- **Current prompt `v5`, 8 synthetic emails** (Anthropic `claude-haiku-5-5`, through the running server). Compared with the recorded run, one field differed on one email. This small sample exercises the integration and does not measure accuracy. See [live checks](docs/live-checks.md#anthropic-provider-through-the-running-server-2026-12-20).

### My role

I made all the product decisions and devised the business logic. The engineering was done with coding agents, and I tested and reviewed the result.

## What it does

One queue, rules for prices, a person approves.

- Sorts every request into one queue: ready to approve, missing information, senior review, unreadable, not a request.
- AI reads the email and its attachments (Excel packing lists, PDFs, scans) and extracts origin, destination, weight, volume, cargo type and dates. Each field cites where it came from (the body, or an attachment and cell or page, with the quoted text). A value whose quote cannot be found in the source it names is not used. The check shows the text is there, not that it is the right text (see Limitations).
- Fixed rules price the quote from the current rate sheets. Each cost line names its rate sheet, row and valid dates. The model never sets a price.
- A drafted quote email, or a clarification email in the customer's language, is prepared for the rep.
- A rep approves, edits or rejects every quote. The server recomputes the price from the margin; it does not trust the browser. Quotes below the margin floor, dangerous goods, unusual shipments and emails that look like they address the AI go to senior review.
- The approved quote is sent to the customer with an accept link, and recorded in a transport management system: GoFreight for ocean quotes, or a generic webhook or file export.
- Every decision, send, login and user change is written to an audit log, under the name of the person who acted.

## How it connects

The connectors are in `quote_desk/connectors/`. A connector is off when its variables are empty, and the simulated connector is used instead. Details of each contract are in `docs/connectors.md`.

| Side | System | Connector type | What travels | Enabled by |
| --- | --- | --- | --- | --- |
| Input | Shared mailbox on Microsoft 365 | Webhook (Microsoft Graph change notification) | New-mail notification, then the message and its attachments are fetched | `GRAPH_TENANT_ID`, `GRAPH_CLIENT_ID`, `GRAPH_CLIENT_SECRET`, `GRAPH_MAILBOX`, `GRAPH_WEBHOOK_CLIENT_STATE` (all five), and a public HTTPS `QUOTE_DESK_PUBLIC_URL` so the subscription can be created |
| Input | Web form on your website | Signed JSON webhook, `POST /webhooks/web-form` | Form submission with optional attachments | `WEBFORM_WEBHOOK_SECRET`, optional `WEBFORM_REPLAY_WINDOW_SECONDS` and `WEBFORM_MAX_BODY_BYTES` |
| Input | Rate sheets, Excel workbooks | File import (Rate sheets screen or command line) | Current rates, with sheet and row kept for citing | none; imported by an admin |
| Output | Transport management system: GoFreight | REST API, `POST /api/v1/quotations` | Approved ocean quote (FCL, LCL) as a GoFreight quotation with its cost lines | `GOFREIGHT_API_TOKEN`, `GOFREIGHT_OFFICE_REF` or `GOFREIGHT_QUOTED_BY_USERNAME`, other `GOFREIGHT_*` optional; `TMS_PROVIDER` |
| Output | Transport management system: any | Generic signed webhook and/or file export (JSON per quote plus two CSV files) | Approved quote with its cost lines | `TMS_WEBHOOK_URL` (https) and `TMS_WEBHOOK_SECRET`, and/or `TMS_EXPORT_DIR`; `TMS_PROVIDER` |
| Output | Customer | Email, sent on approval, with the accept link | The quote | `EMAIL_SENDER` (`smtp`, `graph` or `simulated`), `SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`, `SMTP_PASSWORD`, `SMTP_FROM`; or the Microsoft Graph variables above |

GoFreight is the one vendor-specific TMS connector. It is written against GoFreight's public OpenAPI document (see `docs/connectors.md`). GoFreight's documented quotation API covers ocean import and export only, so road and other quotes are not sent there: when the generic webhook or file export is also configured, those quotes go to it instead. Any other TMS is reached through the generic signed webhook or the file export, read by the TMS itself or an integrator in front of it. `TMS_PROVIDER` selects the targets (empty: every configured one; or a list such as `gofreight,file`).

The model provider for extraction is chosen in configuration with your own key: `QUOTE_DESK_LLM_PROVIDER` (`anthropic`, `openai` or `fake`), `QUOTE_DESK_LLM_MODEL`, and `ANTHROPIC_API_KEY` or `OPENAI_API_KEY`.

Real webhooks need a public HTTPS address. Microsoft Graph does not deliver to a non-public or non-HTTPS endpoint, and your website's form handler must be able to reach the app. Locally, use a tunnel. On a server, use a domain with a certificate (a reverse proxy with HTTPS in front of the app). Both webhook routes refuse requests until their secret is set, and check a signature or a shared `clientState` on every request. A connector variable that is set only in part, or a `GRAPH_`, `SMTP_`, `TMS_`, `GOFREIGHT_` or `WEBFORM_` name the app does not know, stops the start instead of leaving a connector silently simulated.

## How to run it

You need Docker with Compose.

    docker compose up

Then open http://localhost:8000 (the port can be changed with `QUOTE_DESK_PORT`). The app is published on 127.0.0.1 only. With no settings it starts in demo mode with a Postgres container, and the login screen shows the demo login: user `admin`, password `admin`. This login works in demo mode only.

### Leaving demo mode

1. Copy `.env.example` to `.env` (it is git-ignored; Compose passes it to the app) and set at least:
   - `QUOTE_DESK_LLM_PROVIDER` (`anthropic` or `openai`) and the matching API key, for live extraction. Or set `QUOTE_DESK_DEMO=0` explicitly. Leaving both empty keeps the demo on, and the app then refuses to start when any other setting of the app is present (any `QUOTE_DESK_*`, `GRAPH_*`, `WEBFORM_*`, `SMTP_*`, `TMS_*`, `GOFREIGHT_*` or `EMAIL_SENDER` variable, or an API key) instead of silently running the demo: set `QUOTE_DESK_DEMO=1` to run the demo on purpose, or set the provider.
   - `QUOTE_DESK_SECRET_KEY`: a random value of at least 32 characters that signs the session cookie.
   - `QUOTE_DESK_ADMIN_PASSWORD`: your password, at least 12 characters and not `admin`; optionally `QUOTE_DESK_ADMIN_USER`. This admin account exists only in the environment. Add your team's accounts in the app, on the Users screen.
   - `QUOTE_DESK_PUBLIC_URL`: the `https://` address customers and webhooks reach (used in accept links). Plain `http://` is accepted for `localhost` only.
   - `POSTGRES_PASSWORD` (with Compose): outside demo mode the app refuses to start with the Compose default database password.
   - Your connectors, or a deliberate choice not to have them: with no email sender set, the app refuses to start unless `EMAIL_SENDER=simulated`; with no TMS target set, unless `TMS_PROVIDER=simulated`. Simulated quotes are marked sent but never leave the server.
2. If the database has been used in demo mode (for example Compose's `db-data` volume after a plain `docker compose up`), the app refuses to start outside demo mode, because it holds the synthetic demo requests. Either set `QUOTE_DESK_PURGE_DEMO_DATA=1` once: the demo requests, with everything that refers to them, are deleted at start-up (other requests are kept); then empty the variable again. Or start from an empty database: `docker compose down -v` deletes the `db-data` and `app-data` volumes, including anything saved in them. Use an empty database for the demo as well if you ever run it again: demo mode refuses a database that holds real requests.
3. `docker compose up`. If the browser login seems to do nothing over plain `http://localhost`, set `QUOTE_DESK_COOKIE_SECURE=0` for that local test only (the session cookie is HTTPS-only outside demo mode).
4. Import your rate sheets on the Rate sheets screen before requests can be priced; until then new requests are stored with an error and the desk shows a banner.

Outside demo mode nothing from `demo/` is read. Your data and the saved brand kit are kept in the `app-data` volume; the brand kit saved while in demo mode is kept apart (`demo-state`) and is not used. The app also refuses to start when the data folder is inside `demo/`. Behind a reverse proxy, set `FORWARDED_ALLOW_IPS` to the proxy's address so the login limit and the audit log see client addresses (uvicorn runs with `--proxy-headers`).

### Without Docker

Python 3.11 or newer.

    python3 -m venv .venv
    .venv/bin/pip install -c constraints.txt -e ".[anthropic]"    # or ".[openai]"; add ".[postgres]" for Postgres
    .venv/bin/uvicorn quote_desk.app.main:create_app --factory --port 8000

With no settings this is demo mode with a SQLite file in `var/`. Set `QUOTE_DESK_DATABASE_URL` to use another database. Settings are read from the process environment (`.env.example` lists them all).

## Configuration

All settings are environment variables. `.env.example` lists every one with a comment, and every value may stay empty. The main groups:

- Mode and security: `QUOTE_DESK_DEMO`, `QUOTE_DESK_SECRET_KEY`, `QUOTE_DESK_ADMIN_USER`, `QUOTE_DESK_ADMIN_PASSWORD`, `QUOTE_DESK_COOKIE_SECURE`, `QUOTE_DESK_PUBLIC_URL`, `QUOTE_DESK_PURGE_DEMO_DATA`, `FORWARDED_ALLOW_IPS`. Changing the secret key or the admin password ends every session. Outside demo mode the session cookie is sent over HTTPS only; for a local test over plain `http://localhost` set `QUOTE_DESK_COOKIE_SECURE=0`, otherwise the login appears to do nothing.
- Storage: `QUOTE_DESK_DATABASE_URL`, `QUOTE_DESK_DATA_DIR`, `POSTGRES_PASSWORD` (Compose), `QUOTE_DESK_PORT` (Compose).
- Extraction: `QUOTE_DESK_LLM_PROVIDER`, `QUOTE_DESK_LLM_MODEL`, `QUOTE_DESK_LLM_FALLBACK_MODEL`, `QUOTE_DESK_LLM_EFFORT`, `ANTHROPIC_API_KEY`, `OPENAI_API_KEY`.
- Connectors: `GRAPH_*`, `WEBFORM_*`, `EMAIL_SENDER` (`smtp`, `graph` or `simulated`), `SMTP_*` (including `SMTP_SECURITY`: `starttls`, or `ssl` for implicit TLS on port 465), `TMS_PROVIDER`, `TMS_*` and `GOFREIGHT_*` (see the table above and `docs/connectors.md`).

Demo mode with the default login is meant for a local trial: Compose publishes the app on 127.0.0.1 only, and every page shows a "Demo mode" banner. The default login `admin` / `admin` is refused outside demo mode.

Never commit a real `.env`.

## Demo mode

Demo mode needs no keys. On the first start with an empty database it loads bundled synthetic requests (with attachments) and rate sheets for a fictional forwarder from `demo/`, and prices them with the bundled rates. No model is called. Every connector is simulated whatever connector variables are set, sent emails and TMS records are kept in the database (and optionally in `DEMO_STATE_DIR`), and the webhook routes refuse every request. The data is invented; do not use it as real rates. `demo/README.md` describes the folder. The brand kit saved in demo mode goes to a separate `demo-state` folder.

## Branding

The front end is white-label. The default brand kit (`brand/default/`) is an example kit to replace with your own. Replace it on the Branding screen (linked from the desk header): display names, email sign-offs, the colour palette for the light and dark themes, and a light and a dark logo. Logos must be PNG, JPEG, WebP or SVG, up to 512 KB; SVG files are sanitised against an allow-list and logos are served only as images. The saved kit is stored in the data folder and survives restarts. Details are in `docs/brand-kit.md`.

## Rate sheets

You keep your rates in an Excel workbook (`.xlsx`, one sheet per type: groupage, full truck load, sea FCL, sea LCL, surcharges and fees, distances) and import it on the Rate sheets screen, or from the command line:

    python -m quote_desk.rate_sheet_import rates.xlsx --out data/rate_sheets --dry-run   # validate only
    python -m quote_desk.rate_sheet_import rates.xlsx --out data/rate_sheets             # validate and write

Every row is validated and nothing is written while any error exists (zero or implausible rates, overlapping or gapped bands and formulas or Excel errors in cells are errors; unmapped headers, hidden rows and outliers are warnings). The files are written as one staged swap under a lock, with a backup of every file they replace. Each cost line in a quote then cites the workbook, sheet, Excel row and valid dates. Macro-enabled and password-protected workbooks are rejected. The layout, validation rules and column names are in `docs/rate-sheets.md`. In demo mode checking works but importing is refused.

## Development and tests

    python3 -m venv .venv
    .venv/bin/pip install -c constraints.txt -e ".[dev]"
    env -u OPENAI_API_KEY -u ANTHROPIC_API_KEY .venv/bin/python -m pytest

`constraints.txt` pins the versions of the working environment (taken on Python 3.12; the code needs 3.11 or newer). The tests need no API key and use no network. They also strip the provider keys, keep a local `.env` out and write their extraction cache to a temporary folder, so they do not touch `cache/`; unsetting the keys as above is still the recommended habit. Lint with `.venv/bin/ruff check .` (configured in `pyproject.toml`).

The command-line tools are installed as `quote-desk-render`, `quote-desk-extract`, `quote-desk-evaluate` and `quote-desk-import-rates`, and still run as `python -m quote_desk.<module>`. The offline single-file page is built with `python -m quote_desk.render`; it also shows the accuracy of the recorded extraction run on the bundled synthetic set. The architecture, data model and endpoints are described in `docs/architecture.md`.

A GitHub Actions workflow (`.github/workflows/tests.yml`) defines jobs for the tests (Python 3.11 and 3.12, with coverage), ruff, a start-up check against Postgres, a Docker image build and `pip-audit`; `.github/dependabot.yml` proposes updates.

## Limitations

Security controls, the tests that exercise them, and how to report a vulnerability are in [SECURITY.md](SECURITY.md).

- The Microsoft Graph, web form, SMTP and TMS connectors follow the vendors' public API documentation; see `docs/connectors.md` for the endpoints and settings each uses. The Anthropic provider was checked against the live API on small samples of the synthetic emails, most recently on 2026-12-20 with the current prompt through the running server (8 emails); the OpenAI provider's only live use is the recorded demo run of 2026-09-28, made with an older prompt. `docs/live-checks.md` records what was run.
- GoFreight is the only vendor-specific TMS connector, for ocean FCL and LCL quotes only. Other systems such as CargoWise or Magaya are reached through the generic signed webhook or the file export only. The accept link of a quote (`accept_url`) is sent to the TMS webhook and written to the file export; this is deliberate but sensitive, because anyone who can read those can accept the quote.
- Phone requests are not covered. There is no phone entry path.
- Gmail is not supported as a mailbox. Microsoft 365 through Microsoft Graph is the only mailbox connector.
- Accounts and roles. The admin from the environment is the first account; the admin adds the others on the Users screen (user name, password of at least 12 characters, role `senior` or `rep`). A rep works the queue and can send a quote for senior approval; a senior can also give senior approval (at any margin, below the floor only with a note); the admin can do everything and alone manages users, branding and rate sheets. A senior approval is refused when the approver is the person who escalated that request, unless no other active senior or admin account exists, so an installation with the admin alone keeps working. Every senior approval is written to the audit log with who escalated and who approved, the margin, the floor, whether it was below the floor, and the price. There is no self-registration, email flow, password recovery or second factor; the admin resets a password. Accounts made while the demo runs are removed when a demo database is purged for live use.
- The citation check proves that the quoted text exists in the source the field names, and that the value can be read from it. It does not prove that the quote is the right one: a model that cites a real but wrong line (another shipment in the thread, a net instead of a gross weight) is caught only by the rep. A scanned page cannot yield a confirmed field, because its text exists only in the model's image input. Dangerous goods fail closed on a keyword scan (English, German, Italian) as well as the AI's answer, which sends doubtful requests to senior review but will miss unusual wording. Text addressed to the AI is flagged and sent to senior review, and the email reaches the model as delimited untrusted input, but prompt injection is reduced, not excluded.
- The accuracy figures come from a synthetic, templated set written by the same author as the prompts, so they are a regression check, not an estimate for a real inbox (`demo/README.md`, "How to read these numbers").
- The rate limits (login, webhook routes) are kept in memory per process: with several workers each has its own budget, and behind a proxy that hides client addresses all clients share one address. A login is limited per client address and per address and user name pair (5 wrong passwords for one name from one address block that pair for five minutes); no address can lock a name for the others. A guesser using many addresses is slowed per address, not locked out globally, so passwords must be 12 characters or more.
- Concurrency control: the file locks of the rate sheet import and the brand kit save use `fcntl` and work on POSIX systems only. A request row is locked with `SELECT ... FOR UPDATE` on Postgres only; on SQLite the unique constraints on the decision order and on the send claim are what keep two decisions or two sends apart. A re-run (`reprocess`) takes the lock when it stores its result and checks again that no decision exists; a decision taken while the extraction ran wins and the re-run answers 409 (its model call is wasted).
- Microsoft Graph: each notification is stored as a job before it is answered and retried with backoff; at start-up and after each subscription renewal the app lists inbox messages received since about one hour before the newest stored one (at most 7 days back, at most 500 pages) and queues those it does not have. A failed job is queued again by that catch-up up to 3 times; after that it stays failed and is listed in `/api/status`. Mail older than the window, mail moved out of the inbox before it was read, and lifecycle notifications (`reauthorizationRequired`, `missed`) are not handled. The same email under two source ids is dropped by its `internetMessageId`, but that check is not a database constraint, so two copies processed at the same instant could both be stored.
- A send is claimed in the database before the email goes out, so a quote or clarification is sent at most once even with several workers. If the process stops between the send and the record, the claim stays and the desk refuses to send that email again; check the sent mail and record the outcome by hand. A GoFreight create that ended without a definite answer is never retried automatically either; the rep confirms the retry after checking GoFreight.
- Outside demo mode a quote whose validity date has passed, or that was priced from a rate row whose validity has ended or that has changed since, cannot be approved or sent; the rep re-prices it from the current rates. Demo mode skips this check (and the accept-link expiry) because the demo data is dated in the past.
- Logout clears the browser's cookie only. A copied session cookie stays valid for up to 12 hours unless the secret key or the password is changed.
- Accept links carry their token in the URL path, so the token appears in web server access logs. The token can only accept that one quote, once. It is stored only as a hash, so the link cannot be shown again after the send.
- No database migration tool: later-added columns are added at start-up, nothing more.
- The package data does not include `brand/` or `demo/`: run from a checkout (or the Docker image), not from a built wheel. The command-line scripts need the same.
- Restricting the Microsoft Graph app registration to a single mailbox is an Exchange Online setting that this project does not configure.
- The desk page loads all requests at once and does not refresh itself.

## Licence

Free to download, run and modify for noncommercial use. Commercial use needs written permission: ask through [julianfeder.me](https://julianfeder.me). Modify it only in a fork, and credit Julian Feder with a link to this repository. The full terms are in [`LICENSE`](LICENSE). This is a source-available licence, not an open source one.
