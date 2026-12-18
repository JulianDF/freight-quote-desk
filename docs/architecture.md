# Architecture

How the freight quote desk is put together: the pipeline, the server application, its data model, endpoints, configuration and known limitations. Connector contracts are in `docs/connectors.md`, the brand kit in `docs/brand-kit.md`, the rate sheet import in `docs/rate-sheets.md`.

## How the pieces fit

```
mailbox / web form / manual intake
        │
        ▼
  inbound job ──► pipeline: parse attachments ─► AI extraction ─► citation check ─► link chasers and duplicates ─► queue rules ─► pricing
                                                                                                                          │
                                                                                                                          ▼
                                                                      desk page ◄── database ◄── stored result (record with draft quote)
                                                                          │
                                                   rep decision (approve, edit, escalate, reject, clarify)
                                                                          │
                                                                          ▼
                                                    server rules (margin floor, senior review, validity)
                                                                          │
                                                       email sender (quote with accept link) ─► TMS recorder
```

- `quote_desk/` (no web framework): the pipeline. `parse.py` turns attachments into citable text (Excel cells as `A5=value`, PDF pages, scans as images). `extract.py` calls the model through `providers/` and returns an extraction in which every field carries `value`, `source` and `quote` (`schema.py`). `citations.py` marks each value `confirmed`, `unconfirmed` or `absent`; numeric values must also be readable from their quote. Unconfirmed values are never used. `rules.py` links chasers, replies and duplicates and assigns the queue bucket. `pricing.py` prices from the rate sheets with constants in `config.py`. `brand.py` loads the brand kit.
- Only extraction calls a model. Everything after it is deterministic. The model never sets a price: each cost line names its rate sheet, row and valid dates.
- Queue buckets: `ready`, `missing_info`, `senior_review`, `unreadable`, `not_request`. The first matching rule wins, in this order: linked follow-up, not a request, unreadable, missing information, pricing problem, senior review, ready.
- `quote_desk/app/` (FastAPI): `main.py` (`create_app`, routes, start-up checks), `auth.py` (session login, CSRF), `db.py` (tables), `pipeline.py` (runs the pipeline per stored request), `inbound.py` (durable inbound jobs), `workflow.py` (server-side decision rules, send, accept), `quote_email.py` (quote and clarification emails), `desk.py` (page data), `integrations.py` (connector selection, Graph subscription upkeep), `webhooks.py` (inbound routes), `admin.py` (Branding and Rate sheets screens), `ports.py` (the connector types the app depends on).
- `quote_desk/connectors/`: one module per target system, framework-free. The app passes headers, raw body and query to a connector and acts on the result.
- The desk page is `quote_desk/templates/desk.html`. The server fills it with data from the database. The same template also builds a single offline HTML file from a recorded run (`python -m quote_desk.render`); that offline page additionally shows an Accuracy view (accuracy of the recorded run on the bundled synthetic set, from `demo/runs/*.metrics.json`) and a per-browser review timer. The server desk does not show either.
- `quote_desk/evaluate.py` is an optional command-line tool that scores an extraction run against the expected labels of the synthetic demo set (`demo/ground_truth.jsonl`) and writes the metrics file. It is the only module that reads those labels; the server does not use it.

## Modes

`config.is_demo()`: `QUOTE_DESK_DEMO=1` is demo mode, `QUOTE_DESK_DEMO=0` is not. When the variable is empty, demo mode is on when no LLM provider is set (`QUOTE_DESK_LLM_PROVIDER`). That implicit demo mode is refused (`main.check_implicit_demo`) when any connector variable (`GRAPH_*`, `WEBFORM_WEBHOOK_SECRET`, `EMAIL_SENDER`, `SMTP_*`, `TMS_*`) or `QUOTE_DESK_ADMIN_PASSWORD` is set: the app stops with a message naming those variables and the two choices, `QUOTE_DESK_DEMO=1` for the demo or `QUOTE_DESK_LLM_PROVIDER` to run for real. Every page (desk, login, accept, admin screens) shows a demo banner in demo mode.

- Demo mode: on first start with an empty database, the app loads the 300 requests of the recorded run in `demo/runs/` with their attachments, and recomputes the citation checks, links, queue rules and prices with the demo rate sheets. No model is called. Every connector is simulated, whatever connector variables are set (their names, never their values, are listed in `/api/status` under `ignored_in_demo_mode`). The webhook routes refuse every request. The login is `admin` / `admin` unless `QUOTE_DESK_ADMIN_PASSWORD` is set, and the login screen shows the default only while it is in use. All demo data is synthetic (see `demo/README.md`).
- Outside demo mode: nothing from `demo/` is read. Rate sheets come from `QUOTE_DESK_DATA_DIR/rate_sheets` (default `./data`). The app refuses to start if `QUOTE_DESK_SECRET_KEY` is empty or shorter than 32 characters, if the database URL is the Compose default with the password `quote_desk`, if `QUOTE_DESK_ADMIN_PASSWORD` is empty or `admin`, if the data folder is inside `demo/`, or if the connector variables are inconsistent (for example `EMAIL_SENDER=smtp` without `SMTP_HOST`). It does start without rate sheets, so they can be imported on the Rate sheets screen; until then new requests are stored with status `pipeline_error` and the desk shows a banner.

### Writable folder

`config.app_state_dir()`: outside demo mode the data folder; in demo mode `QUOTE_DESK_DATA_DIR` when set, else `var/` (never inside `demo/`). It holds the saved brand kit (`brand/`) and, outside demo mode, the rate sheets. `docker-compose.yml` sets `QUOTE_DESK_DATA_DIR=/app/data`, the `app-data` volume, so both survive a restart.

## Data model (SQLAlchemy 2, `quote_desk/app/db.py`)

Postgres in Docker Compose, a SQLite file for a plain local run and for the tests (`QUOTE_DESK_DATABASE_URL`).

| Table | Holds |
| --- | --- |
| `requests` | One inbound request: id (`E0004` for demo emails, `R00001` for new ones), source (`demo`, `manual`, or a connector name), external id (unique per source, for de-duplication), received time, sender, subject, body, the raw message as JSON |
| `attachments` | The attachment bytes, file name, type and size, so a request can be parsed again |
| `pipeline_results` | Per request: status (`ok`, `extraction_failed`, `pipeline_error`) and error text, kind, bucket, the earlier request it links to, and `record` (JSON with the email, parsed attachment views, extraction with citations, citation checks, assessment with reasons and the priced draft with its cost lines, and the AI attempt summary) |
| `decisions` | The rep decision log: action, margin and price (decimal strings, computed on the server), the draft's margin beside the rep's, note, review seconds, user, time |
| `outbound_emails` | Every quote or clarification email sent or attempted: recipient, subject, body, state (`sent`, `failed`), which sender, provider reference |
| `quotes` | A sent quote: reference, unguessable accept token, price, cost, margin, valid-until date, language, the facts shown to the customer, who approved it and when |
| `acceptances` | At most one per quote: time, client address, user agent |
| `tms_records` | Each quote handed to the TMS recorder: recorder, ok, skipped (the TMS does not take this service, nothing recorded), reference, detail, payload |
| `leases` | A short lease per background job (the Graph subscription upkeep), with the job's last outcome |
| `inbound_jobs` | One row per inbound message to fetch and process (Graph notifications, catch-up finds, web form submissions): source, external id (unique per source), payload, state (`pending`, `running`, `done`, `failed`), attempts, next attempt time, lease, last error, the stored request id |
| `send_claims` | One row per email that is being or was sent: request, kind (`quote`, `clarification`), key (the approval id for a quote), state (`sending`, `sent`). Unique on the three, so a second send of the same email is refused in every process |
| `audit_log` | Logins (and failed logins), logouts, intake, processing, every decision, sends, TMS records, acceptances, demo seeding |

Tables are created at start-up with `create_all`. There is no migration tool yet; instead `db.create_tables` also adds columns that were introduced later (the list `ADDED_COLUMNS`, now `tms_records.skipped`) to an existing database with `ALTER TABLE ... ADD COLUMN` when they are missing, on SQLite and Postgres alike. Anything beyond adding a column needs a real tool; Alembic is the obvious choice once a released version must be upgraded in place. Money is stored as decimal strings, never floats.

## Endpoints

Public: `GET /healthz`, `GET|POST /login`, `GET|POST /accept/{token}`, `GET /brand/logo/{slot}`, and the webhooks `POST /webhooks/microsoft-graph` and `POST /webhooks/web-form`, which check their own secrets (see below). Everything else needs a logged-in session; POST requests also need the session's CSRF token in the `X-CSRF-Token` header. Without a session, `/api/...` and non-GET requests get 401, pages redirect to `/login`.

| Method and path | Purpose |
| --- | --- |
| `GET /` | The desk page (`templates/desk.html`, brand kit applied, data from the database) |
| `POST /logout` | End the session |
| `GET /api/desk` | The page's data as JSON (meta, records, decision log) |
| `GET /api/requests?bucket=` | Request list with bucket and pipeline status |
| `GET /api/requests/{id}` | One record with its decisions, quote and sent emails |
| `POST /api/requests` | JSON intake for manual testing: `from_name`, `from_email`, `to`, `subject`, `body`, `received_at` (ISO, optional), `external_id` (optional), `attachments` [`filename`, `content_base64`, `content_type`]. Runs the pipeline and returns id, status, bucket, rule |
| `POST /api/requests/{id}/reprocess` | Run the pipeline again (only before any decision) |
| `POST /api/requests/{id}/reprice` | Price the stored extraction again from the current rate sheets as of today (outside demo mode, only when the quote is stale, see below). Recorded as a `repriced` decision; approvals before it no longer count |
| `POST /api/requests/{id}/actions` | A decision: `action` (approved, senior_approved, escalated, rejected, taken_over, confirmed_not_request, clarification_sent, quote_sent), `margin_pct` (as typed) or `margin`, `note`, `review_seconds` |
| `GET /api/requests/{id}/attachments/{n}` | The original attachment file |
| `GET /api/requests/{id}/attachments/{n}/pages/{p}.png` | A PDF page as an image |
| `POST /api/requests/{id}/tms-retry` | Record the sent quote in the TMS again after a failed attempt (409 when already recorded; a failed or skipped record can be retried) |
| `GET /api/audit?request_id=&limit=` | Audit log, newest first |
| `GET /api/status` | Mode, bucket counts, which connectors are active (names only: `connectors`, `inputs`, `email_sender`, `tms_recorder`, `simulated`), `ignored_in_demo_mode`, `graph_subscription` (managed or why not, last outcome), `rate_sheets` (files found, problems, services without rates), `inbound_jobs` (counts per state and the last failed jobs) |
| `GET /admin/branding`, `GET|POST /api/brand`, `POST /api/brand/reset` | Branding screen (see `docs/brand-kit.md`) |
| `GET /admin/rate-sheets`, `GET /api/rate-sheets`, `POST /api/rate-sheets/check`, `POST /api/rate-sheets/import` | Rate sheets screen (see `docs/rate-sheets.md`) |

The desk header links to both admin screens. The request view has a Delivery panel listing every email attempt (sent or not sent, with the error) and every TMS record, with a retry button when the last TMS record failed or was skipped. A skipped record reads "Not recorded in the TMS" followed by the reason.

## Inbound webhooks (`quote_desk/app/webhooks.py`)

- `POST /webhooks/microsoft-graph`: with `?validationToken=` the token is echoed as `text/plain` with status 200 (Graph's subscription handshake). Otherwise `GraphWebhook.verify` checks the `clientState` of every notification (401 on a mismatch, 400 when the body is not a notification collection), and the route writes one `inbound_jobs` row per new message id before it answers 202 (ids already stored or queued are skipped). A background task then runs the due jobs: fetch with `GraphMailbox.fetch`, run `Pipeline.process_request` with `source="microsoft_graph"` and the Graph message id as `external_id`, and only then mark the id as seen in the webhook's memory. The unique constraint on `(source, external_id)` in `requests` catches two workers storing the same message at the same moment. Body limit 1 MB.
- `POST /webhooks/web-form`: `WebFormWebhook.verify` checks the HMAC signature over timestamp and raw body and the replay window (401), and that the body is a JSON object (400). A submission id already stored answers 200 `{"status": "duplicate"}`; bad attachments answer 400; a submission already queued also answers 200 duplicate; otherwise the submission is written to `inbound_jobs` and the route answers 202 `{"status": "accepted", "id": ...}`, and the job runs in a background task. Body limit 25 MB, read with the limit enforced while streaming.
- Both answer 503 when their secret is not configured, which is always the case in demo mode. Neither needs a session or a CSRF token.
- Attachments the pipeline cannot store (over 15 MB, more than 20, or skipped by the Graph connector) are left out and named at the end of the request body, so the rep sees it.
- Jobs (`quote_desk/app/inbound.py`): a job is claimed with one conditional `UPDATE` (pending and due, or running with an expired 10 minute lease), so two processes never run the same job. A failed fetch or pipeline error is retried with backoff (30 s, doubling, at most 1 hour) up to 8 attempts, then marked `failed` and shown in `/api/status`. A request that cannot be stored for a lasting reason (an intake error, such as an empty message) fails at once. When the app has webhook inputs and is not in demo mode, its lifespan runs the due jobs every 15 seconds, so jobs left by a stopped process resume after a restart.
- Catch-up (`InboundJobs.catch_up`): with the Graph mailbox configured, at start-up (and after each subscription create or renewal, when the keeper runs) the app lists inbox messages received since one hour before the newest stored Graph request (24 hours back when there is none, never more than 7 days) with `GraphMailbox.list_since`, and queues the ids it has not stored or queued. This finds mail whose notification never arrived or was answered while the app was down.

## Microsoft Graph subscription upkeep (`quote_desk/app/integrations.py`)

When Graph is configured and `QUOTE_DESK_PUBLIC_URL` is an `https://` address, the app's lifespan runs `GraphSubscriptionKeeper`: at start-up it calls `GraphClient.ensure_subscription` for `<public url>/webhooks/microsoft-graph` (renew the matching subscription, or create one), then every 30 minutes it renews once the last success is older than 24 hours (the subscription lasts about 6.9 days), and retries after a failure. A row in `leases` makes sure only one process calls Graph at a time; the outcome (subscription id, expiry, last error) is stored with the lease so `/api/status` shows it in every process. Failures are logged as warnings and the app keeps serving. Without the public URL, or with an `http://` one, nothing is attempted and `/api/status` says why.

## Rules enforced on the server (`quote_desk/app/workflow.py`)

- The status of a request is derived from its decision log exactly as the page's `statusOf` does.
- `approved` needs a priced draft, a request that is not in senior review (from the rules or after an escalation), a margin at or above the floor and a price at or below EUR 10,000. Otherwise the rep uses `escalated`, and the quote is approved with `senior_approved`.
- Prices are computed in Python with Decimal: `round_to_5(cost / (1 - margin))`, margin in `[0, 1)`, below the floor when `margin < floor`, as in `pricing.price`. The browser's price is ignored.
- Outside demo mode, a quote is stale when today is after its `valid_until`, or when any cost line comes from a rate row whose `valid_to` has passed. A stale quote cannot be approved or sent (409 with the reason); the request view shows why and offers "Re-price from current rates" (`POST /api/requests/{id}/reprice`). Demo mode skips this, because the demo data is dated in the past.
- Every `approved`, `senior_approved` and `escalated` decision is audited with the margin, price, floor, whether it is below the floor and whether it is over the senior-review threshold.
- `quote_sent` needs an approval recorded after any escalation (and after the last re-pricing). It builds the email in the customer's language (`quote_email.py`, the same wording as the page preview), creates the quote with a token of 32 random bytes, claims the send in `send_claims` (a second click, or another worker, gets 409), sends through the `EmailSender`, then records the quote through the `TmsRecorder`. A failed send is stored as failed, the claim is removed and nothing is marked sent. If the process stops after the email left but before the record was written, the claim stays in `sending` and the desk refuses to send that email again; check the sent mail and decide by hand. A failed TMS call after a successful send is stored and shown to the rep.
- An email is refused when the customer address has no `@`.
- The accept page works once. It is not checked for expiry in demo mode, because the demo data is dated in the past.

## Ports and connectors

The app and the connectors share one set of types: `quote_desk/app/ports.py` re-exports `EmailSender`, `TmsRecorder`, `SendResult` and `RecordResult` from `quote_desk/connectors/base.py`, and the simulated sender and TMS from `quote_desk/connectors/simulated.py` (`SimulatedTmsRecorder` is `SimulatedTms`). `ports.describe()` gives a short, secret-free name per connector (`simulated`, `smtp`, `microsoft_graph`, `tms_webhook`, `tms_file_export`).

At start-up `create_app` calls `integrations.select_connectors(environment, demo)`: `build_connectors(environment)` outside demo mode, the simulated set in demo mode. `create_app(connectors=..., email_sender=..., tms_recorder=...)` lets the tests pass their own. The page labels sends as simulated when the sender has `simulated = True` or a class name starting with `Simulated`.

On send (`quote_desk/app/workflow.py`):

- The quote or clarification email goes through the selected `EmailSender`. `Desk.reply_reference` decides what is passed as `reply_to_external_id`: with the Graph sender, the Graph message id when the request came from Graph (the email is sent as a reply in the same thread), nothing otherwise (a new email); with SMTP, the original `internetMessageId` when there is one (`In-Reply-To` and `References`); simulated and other senders get the request's external id.
- A failed send (an exception or `ok=False`) is stored in `outbound_emails` as `failed` with the error, audited, shown in the Delivery panel and as an error to the rep (502). No decision, quote or TMS record is written, so the approval stands and the rep can send again.
- After a successful send the quote goes to the `TmsRecorder` with the payload in `docs/connectors.md`. A TMS failure is stored in `tms_records` with `ok` false, shown to the rep, and retried with `POST /api/requests/{id}/tms-retry`. A quote the TMS does not cover (GoFreight with a road quote and no fallback target) is stored with `skipped` true, shown as not recorded, and can be retried the same way after a target is configured. The quote stays sent: the customer already has it.

## Configuration

All settings come from environment variables; `.env.example` lists every one with empty values and a comment. The server reads the process environment only.

- Server: `QUOTE_DESK_DEMO`, `QUOTE_DESK_DATABASE_URL`, `QUOTE_DESK_DATA_DIR` (data folder, and in demo mode the writable folder), `QUOTE_DESK_BRAND_DIR`, `QUOTE_DESK_SECRET_KEY`, `QUOTE_DESK_ADMIN_USER`, `QUOTE_DESK_ADMIN_PASSWORD`, `QUOTE_DESK_PUBLIC_URL` (also the base of the Graph notification URL), `QUOTE_DESK_COOKIE_SECURE`, `QUOTE_DESK_PORT` and `POSTGRES_PASSWORD` (Compose only).
- Extraction: `QUOTE_DESK_LLM_PROVIDER` (`anthropic`, `openai`, `fake`), `QUOTE_DESK_LLM_MODEL`, `QUOTE_DESK_LLM_FALLBACK_MODEL` (`none` turns escalation off), `QUOTE_DESK_LLM_EFFORT`, and the provider's key, `ANTHROPIC_API_KEY` or `OPENAI_API_KEY`. Per-provider defaults are in `config.LLM_DEFAULTS`.
- Connectors: `GRAPH_*`, `WEBFORM_*`, `EMAIL_SENDER`, `SMTP_*`, `TMS_*`, `DEMO_STATE_DIR`; see `docs/connectors.md`.
- Pricing constants (margins, floor, senior-review threshold, quote validity) are in `quote_desk/config.py`.

## Known limitations

- None of the connectors has been run against a live service (Microsoft 365 tenant, SMTP server, website, TMS); their wiring is tested against mocks and stubs only. Of the model providers, only the Anthropic provider has been checked against the live API, on a small sample of the synthetic emails; the OpenAI provider has not. `docs/live-checks.md` records what was run.
- Inbound jobs run in the web process (no separate queue worker). Mail older than the catch-up window, mail moved out of the inbox before it was fetched, and lifecycle notifications (`reauthorizationRequired`, `missed`) are not handled. A job that failed 8 times is not retried automatically.
- One user and one login. With one account, that person acts as the senior reviewer: senior approval is its own audited action, allowed only for requests in senior review, and the same login can escalate and then give it.
- The login rate limit is kept in memory per process and counts failures per client address and per user name, so wrong passwords for the admin user lock that user out for five minutes from every address. Run one worker, or put a shared limiter in front.
- Logout clears the cookie only. The session stores a fingerprint of the admin password, so changing the password (or the secret key) ends every session; otherwise a copied cookie stays valid for up to 12 hours.
- Blocking work (extraction, sends, TMS calls, rate-sheet import, brand-kit save, login checks) runs in the thread pool, not on the event loop. Extraction runs without a database session open.
- In demo mode without `QUOTE_DESK_SECRET_KEY` a random key is made at start, so sessions end when the app restarts.
- The page loads all requests at once and does not refresh itself; new requests appear on reload.
- The review timer and the Accuracy view exist only in the offline page (`python -m quote_desk.render`); the server desk does not show them.
- No migration tool (see above).
