# Freight quote desk

AI-assisted quoting for freight price requests. It reads incoming requests, extracts the shipment details with AI, prices the quote from your rate sheets with fixed rules, drafts the email and waits for a person to approve it.

AI sorts, links and extracts. Fixed rules price deterministically. A person confirms fields and approves every quote.

## The problem

Spot-quote requests reach a freight forwarder by email, web form and phone, and each waits until a rep has time. They arrive in a shared mailbox, in personal inboxes and through a web form. The rep retypes the cargo details, finds a rate in Excel sheets, calculates on paper, retypes the quote into the transport management system (TMS) and sends it.

## What it does

One queue, rules for prices, a person approves.

- Sorts every request into one queue: ready to approve, missing information, senior review, unreadable, not a request.
- AI reads the email and its attachments (Excel packing lists, PDFs, scans) and extracts origin, destination, weight, volume, cargo type and dates. Each field cites where it came from (the body, or an attachment and cell or page, with the quoted text). A value whose quote cannot be found in the source is not used.
- Fixed rules price the quote from the current rate sheets. Each cost line names its rate sheet, row and valid dates. The model never sets a price.
- A drafted quote email, or a clarification email in the customer's language, is prepared for the rep.
- A rep approves, edits or rejects every quote. The server recomputes the price from the margin; it does not trust the browser. Quotes below the margin floor, and unusual shipments, go to senior review.
- The approved quote is sent to the customer with an accept link, and recorded in a transport management system: GoFreight for ocean quotes, or a generic webhook or file export.
- Every decision, send and login is written to an audit log.

## How it connects

The connectors are in `quote_desk/connectors/`. A connector is off when its variables are empty, and the simulated connector is used instead. Details of each contract are in `docs/connectors.md`.

| Side | System | Connector type | What travels | Enabled by |
| --- | --- | --- | --- | --- |
| Input | Shared mailbox on Microsoft 365 | Webhook (Microsoft Graph change notification) | New-mail notification, then the message and its attachments are fetched | `GRAPH_TENANT_ID`, `GRAPH_CLIENT_ID`, `GRAPH_CLIENT_SECRET`, `GRAPH_MAILBOX`, `GRAPH_WEBHOOK_CLIENT_STATE` (all five), and a public HTTPS `QUOTE_DESK_PUBLIC_URL` so the subscription can be created |
| Input | Web form on your website | Signed JSON webhook, `POST /webhooks/web-form` | Form submission with optional attachments | `WEBFORM_WEBHOOK_SECRET`, optional `WEBFORM_REPLAY_WINDOW_SECONDS` |
| Input | Rate sheets, Excel workbooks | File import (Rate sheets screen or command line) | Current rates, with sheet and row kept for citing | none; imported by an admin |
| Output | Transport management system: GoFreight | REST API, `POST /api/v1/quotations` | Approved ocean quote (FCL, LCL) as a GoFreight quotation with its cost lines | `GOFREIGHT_API_TOKEN`, `GOFREIGHT_OFFICE_REF` or `GOFREIGHT_QUOTED_BY_USERNAME`, other `GOFREIGHT_*` optional; `TMS_PROVIDER` |
| Output | Transport management system: any | Generic signed webhook and/or file export (JSON per quote plus two CSV files) | Approved quote with its cost lines | `TMS_WEBHOOK_URL` and `TMS_WEBHOOK_SECRET`, and/or `TMS_EXPORT_DIR`; `TMS_PROVIDER` |
| Output | Customer | Email, sent on approval, with the accept link | The quote | `EMAIL_SENDER` (`smtp`, `graph` or `simulated`), `SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`, `SMTP_PASSWORD`, `SMTP_FROM`; or the Microsoft Graph variables above |

GoFreight is the one vendor-specific TMS connector. It was written against GoFreight's public API documentation and tested against a local mock built from it; it has not been run against GoFreight. GoFreight's documented quotation API covers ocean import and export only, so road and other quotes are not sent there: when the generic webhook or file export is also configured, those quotes go to it instead. Any other TMS is reached through the generic signed webhook or the file export, read by the TMS itself or an integrator in front of it. `TMS_PROVIDER` selects the targets (empty: every configured one; or a list such as `gofreight,file`).

The model provider for extraction is chosen in configuration with your own key: `QUOTE_DESK_LLM_PROVIDER` (`anthropic`, `openai` or `fake`), `QUOTE_DESK_LLM_MODEL`, and `ANTHROPIC_API_KEY` or `OPENAI_API_KEY`.

Real webhooks need a public HTTPS address. Microsoft Graph does not deliver to a non-public or non-HTTPS endpoint, and your website's form handler must be able to reach the app. Locally, use a tunnel. On a server, use a domain with a certificate (a reverse proxy with HTTPS in front of the app). Both webhook routes refuse requests until their secret is set, and check a signature or a shared `clientState` on every request.

## How to run it

You need Docker with Compose.

    docker compose up

Then open http://localhost:8000 (the port can be changed with `QUOTE_DESK_PORT`). The app is published on 127.0.0.1 only. With no settings it starts in demo mode with a Postgres container, and the login screen shows the demo login: user `admin`, password `admin`. This login works in demo mode only.

### Leaving demo mode

Copy `.env.example` to `.env` (it is git-ignored; Compose passes it to the app) and set at least:

- `QUOTE_DESK_DEMO=0`, or set `QUOTE_DESK_LLM_PROVIDER` and leave `QUOTE_DESK_DEMO` empty (demo mode is then off). If `QUOTE_DESK_DEMO` is empty and no provider is set, but a connector variable or `QUOTE_DESK_ADMIN_PASSWORD` is set, the app refuses to start and names what it found, instead of silently starting the demo: set `QUOTE_DESK_DEMO=1` to run the demo on purpose, or set the provider.
- `QUOTE_DESK_SECRET_KEY`: a random value of at least 32 characters that signs the session cookie.
- `POSTGRES_PASSWORD` (with Compose): outside demo mode the app refuses to start with the Compose default database password.
- `QUOTE_DESK_ADMIN_PASSWORD`: your password, and optionally `QUOTE_DESK_ADMIN_USER`. The app refuses to start outside demo mode with an empty password or the password `admin`.
- `QUOTE_DESK_LLM_PROVIDER` and the matching API key, for live extraction.
- `QUOTE_DESK_PUBLIC_URL`: the address customers and webhooks reach (used in accept links).

Outside demo mode nothing from `demo/` is read. Import your rate sheets on the Rate sheets screen before requests can be priced; until then new requests are stored with an error and the desk shows a banner. Your data and the saved brand kit are kept in the `app-data` volume. The app also refuses to start when inconsistent connector settings are given, or when the data folder is inside `demo/`.

### Without Docker

Python 3.11 or newer.

    python3 -m venv .venv
    .venv/bin/pip install -e ".[anthropic]"    # or ".[openai]"; add ".[postgres]" for Postgres
    .venv/bin/uvicorn quote_desk.app.main:create_app --factory --port 8000

With no settings this is demo mode with a SQLite file in `var/`. Set `QUOTE_DESK_DATABASE_URL` to use another database. Settings are read from the process environment (`.env.example` lists them all).

## Configuration

All settings are environment variables. `.env.example` lists every one with a comment, and every value may stay empty. The main groups:

- Mode and security: `QUOTE_DESK_DEMO`, `QUOTE_DESK_SECRET_KEY`, `QUOTE_DESK_ADMIN_USER`, `QUOTE_DESK_ADMIN_PASSWORD`, `QUOTE_DESK_COOKIE_SECURE`, `QUOTE_DESK_PUBLIC_URL`. Changing the secret key or the admin password ends every session. Outside demo mode the session cookie is sent over HTTPS only; for a local test over plain `http://localhost` set `QUOTE_DESK_COOKIE_SECURE=0`, otherwise the login appears to do nothing.
- Storage: `QUOTE_DESK_DATABASE_URL`, `QUOTE_DESK_DATA_DIR`, `POSTGRES_PASSWORD` (Compose), `QUOTE_DESK_PORT` (Compose).
- Extraction: `QUOTE_DESK_LLM_PROVIDER`, `QUOTE_DESK_LLM_MODEL`, `QUOTE_DESK_LLM_FALLBACK_MODEL`, `QUOTE_DESK_LLM_EFFORT`, `ANTHROPIC_API_KEY`, `OPENAI_API_KEY`.
- Connectors: `GRAPH_*`, `WEBFORM_*`, `EMAIL_SENDER`, `SMTP_*` (including `SMTP_SECURITY`: `starttls`, or `ssl` for implicit TLS on port 465), `TMS_PROVIDER`, `TMS_*` and `GOFREIGHT_*` (see the table above and `docs/connectors.md`).

Demo mode with the default login is meant for a local trial: Compose publishes the app on 127.0.0.1 only, and every page shows a "Demo mode" banner.

Never commit a real `.env`.

## Demo mode

Demo mode needs no keys. On the first start with an empty database it loads bundled synthetic requests (with attachments) and rate sheets for a fictional forwarder from `demo/`, and prices them with the bundled rates. No model is called. Every connector is simulated whatever connector variables are set, sent emails and TMS records are kept in the database (and optionally in `DEMO_STATE_DIR`), and the webhook routes refuse every request. The data is invented; do not use it as real rates. `demo/README.md` describes the folder.

## Branding

The front end is white-label. The default brand kit (`brand/default/`) is an example kit to replace with your own. Replace it on the Branding screen (linked from the desk header): display names, email sign-offs, the colour palette for the light and dark themes, and a light and a dark logo. Logos must be PNG, JPEG, WebP or SVG, up to 512 KB; SVG files are sanitised against an allow-list and logos are served only as images. The saved kit is stored in the data folder and survives restarts. Details are in `docs/brand-kit.md`.

## Rate sheets

You keep your rates in an Excel workbook (`.xlsx`, one sheet per type: groupage, full truck load, sea FCL, sea LCL, surcharges and fees, distances) and import it on the Rate sheets screen, or from the command line:

    python -m quote_desk.rate_sheet_import rates.xlsx --out data/rate_sheets --dry-run   # validate only
    python -m quote_desk.rate_sheet_import rates.xlsx --out data/rate_sheets             # validate and write

Every row is validated and nothing is written while any error exists. Each cost line in a quote then cites the workbook, sheet, Excel row and valid dates. Macro-enabled and password-protected workbooks are rejected. The layout, validation rules and column names are in `docs/rate-sheets.md`. In demo mode checking works but importing is refused.

## Development and tests

    python3.12 -m venv .venv
    .venv/bin/pip install -e ".[dev]"
    env -u OPENAI_API_KEY -u ANTHROPIC_API_KEY .venv/bin/python -m pytest

The tests need no API key and use no network. A GitHub Actions workflow (`.github/workflows/tests.yml`) runs them on every push and pull request. The offline single-file page can still be built without the server with `python -m quote_desk.render`; it also shows the accuracy of the recorded extraction run on the bundled synthetic set. The architecture, data model and endpoints are described in `docs/architecture.md`.

## Limitations

- No connector has been run against a live service. The Microsoft Graph, web form, SMTP and TMS code follows public documentation and is exercised only through local mocks and stubs. Of the model providers, only the Anthropic provider has been checked against the live API, on a small sample of the synthetic emails; the OpenAI provider has not. `docs/live-checks.md` records what was run.
- GoFreight is the only vendor-specific TMS connector, for ocean FCL and LCL quotes only, and it has not been run against GoFreight. Other systems such as CargoWise or Magaya are reached through the generic signed webhook or the file export only.
- Phone requests are not covered. There is no phone entry path.
- Gmail is not supported as a mailbox. Microsoft 365 through Microsoft Graph is the only mailbox connector.
- One user login. With one account, that person acts as the senior reviewer: there is no separate senior-reviewer role. The margin floor and the senior-review threshold stop a normal approval, and the same login can escalate and then approve as senior at any margin. Every senior approval is written to the audit log with the margin, the floor, whether it was below the floor, and the price.
- The citation check proves that the quoted text exists in the email or attachment. For numbers (weight, volume, loading metres, pieces, dimensions, container counts) it also checks that the value can be read from that quote (allowing tonnes to kilograms, metres to centimetres and both decimal conventions); otherwise the field is unconfirmed and the request is not ready to approve. It does not check that the quote is the right one: a model that cites a real but wrong line (another shipment in the thread, a net instead of a gross weight), or a yes/no field such as dangerous goods, is caught only by the rep. Prompt-injected text in an email can steer the extraction within these limits.
- Microsoft Graph: each notification is stored as a job before it is answered and retried with backoff; at start-up and after each subscription renewal the app lists inbox messages received since about one hour before the newest stored one (at most 7 days back) and queues those it does not have. Mail older than that window, mail moved out of the inbox before it was read, and lifecycle notifications (`reauthorizationRequired`, `missed`) are not handled. A job that fails 8 times is marked failed and listed in `/api/status`; it is not retried again automatically.
- A send is claimed in the database before the email goes out, so a quote or clarification is sent at most once even with several workers. If the process stops between the send and the record, the claim stays and the desk refuses to send that email again; check the sent mail and record the outcome by hand.
- Outside demo mode a quote whose validity date has passed, or that was priced from a rate row whose validity has ended, cannot be approved or sent; the rep re-prices it from the current rates. Demo mode skips this check (and the accept-link expiry) because the demo data is dated in the past.
- Outside demo mode, with no email sender configured, "Send" uses the simulated sender: the desk shows a banner and labels sends as simulated, but it does not refuse them.
- Logout clears the browser's cookie only. A copied session cookie stays valid for up to 12 hours unless the secret key or the password is changed.
- No database migration tool. The login rate limit is kept in memory per process and counts failures per client address and per user name, so five wrong passwords for the admin user lock that user out for five minutes from every address; behind a proxy that hides client addresses, all clients share one address.
- Accept links carry their token in the URL path, so the token appears in web server access logs. The token can only accept that one quote, once.
- The package data does not include `brand/` or `demo/`: run from a checkout (or the Docker image), not from a built wheel.
- Restricting the Microsoft Graph app registration to a single mailbox is an Exchange Online setting that this project does not configure.
- The desk page loads all requests at once and does not refresh itself.

## Licence

MIT. See `LICENSE`.
