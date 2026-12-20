# Connectors

Status: all connectors in `quote_desk/connectors/` were tested against local mock servers and stubs only. None of them has been run against a live Microsoft 365 tenant, SMTP server, website or transport management system (GoFreight included).

The package has no web framework dependency. The web app mounts the routes, passes headers, raw body and query string to a connector, and acts on the result object. Configuration is read from a mapping (default `os.environ`), and any empty variable means that connector is off. When the Microsoft Graph, email or TMS variables are empty, `build_connectors(env)` returns simulated connectors.

## How the app uses them

`quote_desk/app/integrations.py` and `quote_desk/app/webhooks.py` (details in docs/architecture.md):

- At start-up the app calls `build_connectors` on its environment. In demo mode it always uses the simulated set, whatever is set. Inconsistent settings (for example `EMAIL_SENDER=smtp` without `SMTP_HOST`, a partly set variable group, or a misspelt variable name) stop the start with a message. Outside demo mode a simulated email sender or TMS is refused unless it was chosen on purpose with `EMAIL_SENDER=simulated` or `TMS_PROVIDER=simulated`, so a missing variable cannot turn into a quote that is marked sent but never leaves the server.
- The app's ports are these types: `quote_desk/app/ports.py` re-exports `EmailSender`, `TmsRecorder`, `SendResult` and `RecordResult` from `base.py`.
- Routes: `POST /webhooks/microsoft-graph` (Graph handshake and notifications; each new message id is written to the `inbound_jobs` table before the 202 answer, then fetched and processed with retries, de-duplicated on the Graph message id in the database) and `POST /webhooks/web-form` (signature headers checked before the body is read, then signature and replay check on the raw body, the submission written to `inbound_jobs`, then processed). Both answer 503 when their secret is not set. Each route limits the body size while reading it (1 MiB for Graph notifications; see "Web form input" for the form), and limits requests per minute and in flight per client address (429 with `Retry-After`; Graph 600 a minute and 16 in flight, the form 120 and 4). The limit is in process memory and not shared between worker processes, so it blunts a flood but does not replace a limit at the reverse proxy. Behind a reverse proxy the address the app sees is the proxy's, so all clients then share one budget.
- Graph subscription: created or renewed at start-up when `QUOTE_DESK_PUBLIC_URL` is an `https://` address; then the app checks every 30 minutes and renews once the last success is older than 24 hours (a subscription lasts 10,000 minutes, about 6.9 days). The notification URL is `<QUOTE_DESK_PUBLIC_URL>/webhooks/microsoft-graph`.
- Catch-up: at start-up and after each subscription create or renewal, the app lists inbox messages received since one hour before the newest stored Graph request (24 hours back when there is none, at most 7 days) with `GraphMailbox.list_since` and queues those it has not stored. This covers notifications lost while the app was down.
- Sending: quotes and clarification emails go through the selected email sender (as a Graph reply in the original thread for mail that came from Graph; with SMTP, `In-Reply-To` the original Message-ID), and each sent quote goes to the TMS recorder with the payload below. Failures are stored, shown to the rep and retryable.
- `/api/status` names the active connectors; it never shows a value of any variable.

## Overview

| Module | Direction | Connects to | Variables |
| --- | --- | --- | --- |
| `microsoft_graph.py` | input and output | Microsoft 365 shared mailbox through Microsoft Graph v1.0 | `GRAPH_TENANT_ID`, `GRAPH_CLIENT_ID`, `GRAPH_CLIENT_SECRET`, `GRAPH_MAILBOX`, `GRAPH_WEBHOOK_CLIENT_STATE` |
| `web_form.py` | input | The website's quote form, as a signed JSON webhook | `WEBFORM_WEBHOOK_SECRET`, optional `WEBFORM_REPLAY_WINDOW_SECONDS` |
| `tms_generic.py` | output | A signed webhook and/or a folder of export files | `TMS_WEBHOOK_URL`, `TMS_WEBHOOK_SECRET`, `TMS_EXPORT_DIR` |
| `gofreight.py` | output | GoFreight TMS, quotation API (ocean FCL and LCL only) | `GOFREIGHT_API_TOKEN`, `GOFREIGHT_OFFICE_REF` or `GOFREIGHT_QUOTED_BY_USERNAME`, optional `GOFREIGHT_*` (see the GoFreight section) |
| `smtp_email.py` | output | Any SMTP server with STARTTLS or implicit TLS | `SMTP_HOST`, `SMTP_PORT` (default 587), `SMTP_SECURITY`, `SMTP_USER`, `SMTP_PASSWORD`, `SMTP_FROM` |
| `simulated.py` | both | Nothing (in memory, optional JSON Lines files) | optional `DEMO_STATE_DIR` |

Registry rules (`registry.py`):

- Graph is real only when all five `GRAPH_*` variables are set. When none is set the mailbox is simulated. A partly set group is a start-up error naming the missing variables, never a silent simulation. The same holds for `TMS_WEBHOOK_URL` and `TMS_WEBHOOK_SECRET` (both or neither), for `SMTP_*` (`SMTP_HOST` and `SMTP_FROM` are both required once any `SMTP_*` variable is set), for any `GOFREIGHT_*` variable set without `GOFREIGHT_API_TOKEN`, and for `WEBFORM_REPLAY_WINDOW_SECONDS` without `WEBFORM_WEBHOOK_SECRET`.
- A variable name that starts with `GRAPH_`, `SMTP_`, `TMS_`, `GOFREIGHT_` or `WEBFORM_` but is not one of the connector's variables (usually a typo such as `GRAPH_CLIENT_SECERT`) is refused at start-up; the message names the variable, never its value.
- The web form webhook is registered only when `WEBFORM_WEBHOOK_SECRET` is set. A request is never accepted without a valid signature.
- Email sender: `EMAIL_SENDER` (`smtp`, `graph` or `simulated`) forces a choice and raises if its variables are empty. When unset: SMTP if `SMTP_HOST` and `SMTP_FROM` are set, else Graph if configured, else simulated. `EMAIL_SENDER=simulated` is the explicit choice to send nothing, which outside demo mode the app requires before it will run with a simulated sender.
- TMS (`build_tms`): `TMS_PROVIDER` is empty or a comma-separated list of `gofreight`, `webhook` and `file`. Empty means every target whose variables are set (`GOFREIGHT_API_TOKEN`; both `TMS_WEBHOOK_URL` and `TMS_WEBHOOK_SECRET`; `TMS_EXPORT_DIR`). `TMS_PROVIDER=simulated` (alone) is the explicit choice to record quotes nowhere, which outside demo mode the app requires before it will run with a simulated TMS. A list means exactly those targets, and a listed target whose variables are empty, or an unknown name, stops the start with a message; variables of targets not listed are ignored. Without GoFreight, the webhook and the export folder can both be on; the quote is then recorded to each, and one error names any target that failed (as before `TMS_PROVIDER` existed). With GoFreight, a `FallbackTmsRecorder` sends each quote to GoFreight first; a quote GoFreight does not take (any service other than FCL and LCL) goes to the webhook and/or file export when configured, and otherwise comes back as skipped. Ocean quotes recorded in GoFreight are not also sent to the generic targets. With no target, the TMS is simulated. In demo mode the app never builds any of them.

Public webhooks (Graph notifications, the web form) need a public HTTPS address. Locally use a tunnel; on a server use a domain with a certificate. Microsoft Graph does not deliver to a non-public or non-HTTPS endpoint.

## Microsoft Graph (mailbox input and email output)

What it does:

- Gets an app-only token from `https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token` (client credentials, scope `https://graph.microsoft.com/.default`) and caches it until shortly before `expires_in`. On HTTP 401 it fetches a new token once and retries. Every request carries `Prefer: IdType="ImmutableId"`, so a message keeps its id when it moves folders. A GET is retried up to three times on 429, 502, 503 and 504, and a write (POST, PATCH, DELETE) on 429 and 503 only, waiting `Retry-After` (capped at 60 seconds, exponential fallback when the header is absent). An absolute URL (an `@odata.nextLink`) is followed only when it has the same scheme, host and port as the Graph base address, so a poisoned link never receives the token.
- `GraphClient.create_subscription`, `renew_subscription`, `delete_subscription`, `list_subscriptions`, `ensure_subscription`: manage a subscription on `users/{GRAPH_MAILBOX}/mailFolders('inbox')/messages` with `changeType` `created`, an HTTPS `notificationUrl`, the `clientState` secret (required here, at most 128 characters) and `latestSupportedTlsVersion` `v1_2`. The expiry is capped at 10,080 minutes, the documented maximum for Outlook messages; the default is 10,000. The app calls `ensure_subscription` at start-up and then checks every 30 minutes, renewing once the last success is older than 24 hours (see "How the app uses them"). `ensure_subscription` renews a matching subscription, and creates a new one if there is none or the renewal fails. Graph never returns a subscription's `clientState`, so the app keeps a short fingerprint of the one it created the subscription with (`client_state_fingerprint`, stored with the upkeep lease). When `GRAPH_WEBHOOK_CLIENT_STATE` has been rotated, or the stored fingerprint is missing (the first run after an upgrade), the matching subscription is deleted and created once more, so the secret on the notifications is the one the app checks. Notifications whose `clientState` does not match are refused with 401 and counted (`/api/status` shows the count and time of the last one, never the value).
- `GraphWebhook.verify`: if the query has `validationToken`, answers the handshake with status 200, content type `text/plain` and the token as the body (the framework must pass the query already URL-decoded). Otherwise it checks that every notification in `value` carries the configured `clientState`, with a constant-time compare, and returns 202. A mismatch returns 401, as does a notification for a subscription id other than the ones registered with `expect_subscription` (the app registers the id of the subscription it manages; once any id is registered, others are refused). A body that is not a non-empty `value` list of objects returns 400. Respond within 3 seconds and do the fetching afterwards.
- `GraphWebhook.parse`: returns one `EventReference` per message id and skips lifecycle notifications and non-`created` changes. Repeated ids within one payload are dropped, and so are ids passed to `GraphWebhook.mark_seen` (bounded memory). The app calls `mark_seen` only after the message is stored, so a notification for a message that failed to fetch is not skipped when Graph redelivers it. The app also deduplicates on `InboundMessage.external_id` in its database, because the in-memory set is lost on restart.
- `GraphMailbox.fetch`: `GET users/{mailbox}/messages/{id}` with `$select` and `Prefer: outlook.body-content-type="text"`, then `GET .../attachments`, following `@odata.nextLink`. The `$select` includes `internetMessageHeaders`; `In-Reply-To` and `References` from it go to `raw["inReplyTo"]` and `raw["references"]` so a customer's reply can be linked to the request it answers. File attachments are decoded from `contentBytes`; if the list omits `contentBytes` the single attachment is fetched. Inline attachments (signature images) and non-file attachments (item and reference attachments) are skipped, and so is any attachment over 20 MiB or one that would take the message past 60 MiB in total (checked on the reported size and again before decoding). Skipped names are in `raw["skipped_attachments"]`, and the app lists them at the end of the request body.
- `GraphMailbox.list_since(since)`: `GET users/{mailbox}/mailFolders/inbox/messages` with `$filter=receivedDateTime ge <UTC time>` (an unquoted DateTimeOffset, for example `2026-09-07T00:00:00Z`), `$orderby=receivedDateTime asc` (Graph requires a property in `$orderby` to also appear in `$filter`, in the same order, or it answers `InefficientFilter`), `$select=id,receivedDateTime` and `$top=100` (Graph allows 1 to 1000; the default is 10). It follows `@odata.nextLink` (same host only), up to 500 pages by default, and returns the message ids oldest first. When the listing stops at the page cap the result has `truncated` set and a warning is logged; the newest messages are the ones left out, because the listing is oldest first. `inbox` is the documented well-known folder name. `Mail.Read` covers it (`Mail.ReadBasic.All` is the least privileged permission for listing).
- `GraphEmailSender.send`: `POST users/{mailbox}/sendMail` with `saveToSentItems` true, or, when `reply_to_external_id` is given, `POST users/{mailbox}/messages/{id}/reply` with `message.body` and `message.toRecipients` (Graph rejects `comment` and `body` together). If `html` is given it is sent as the HTML body and the plain text is not sent, because the JSON message has a single body. Graph returns 202 with no message id, so `SendResult.reference` is `None`. The recipient must be one plain address: a list, a display name, angle brackets, spaces or control characters raise `ConnectorError` before anything is sent.

What the other side must be configured with:

1. An app registration in Microsoft Entra ID (single tenant is enough). Create a client secret and put the tenant id, application (client) id and secret value in `GRAPH_TENANT_ID`, `GRAPH_CLIENT_ID`, `GRAPH_CLIENT_SECRET`.
2. Application permissions (not delegated) for Microsoft Graph, with admin consent: `Mail.Read` (read the message and attachments, and create subscriptions on messages) and `Mail.Send` (sendMail and reply). Microsoft documents `Mail.Read` as the least privileged application permission for subscribing to messages and listing attachments, and `Mail.Send` for sendMail and reply.
3. `GRAPH_MAILBOX` is the address or user id of the shared mailbox that receives requests. Microsoft's documentation says to use the application permission to subscribe to a folder or mailbox of any user in the tenant, and not the `.Shared` Outlook sharing permissions. Application permissions apply to every mailbox in the tenant by default. To limit the app to this one mailbox, an Exchange Online administrator can add an application access policy or RBAC for Applications scope. That step is not part of this package and its Exchange documentation was not read for this work.
4. `GRAPH_WEBHOOK_CLIENT_STATE`: a random secret you invent (at most 128 characters), used when creating the subscription and checked on every notification.
5. A public HTTPS address for the app in `QUOTE_DESK_PUBLIC_URL`; Graph posts to `<that address>/webhooks/microsoft-graph`.

Subscription create request (as sent):

```json
{
  "changeType": "created",
  "notificationUrl": "https://desk.example.com/webhooks/microsoft-graph",
  "resource": "users/quotes@example.com/mailFolders('inbox')/messages",
  "expirationDateTime": "2026-12-08T12:00:00.0000000Z",
  "clientState": "<GRAPH_WEBHOOK_CLIENT_STATE>",
  "latestSupportedTlsVersion": "v1_2"
}
```

Renewal is `PATCH /subscriptions/{id}` with `{"expirationDateTime": "..."}`; deletion is `DELETE /subscriptions/{id}`.

## Web form input

The site's form handler (or a small relay) posts JSON to `POST /webhooks/web-form`. Our own contract, no vendor involved. The app limits the body to 16 MiB by default (`WEBFORM_MAX_BODY_BYTES` sets another limit; a value that is not a positive whole number is ignored with a warning), checked on `Content-Length` and while reading, and answers 413 above it. It answers 202 `{"status": "accepted", "id": ...}`, or 200 `{"status": "duplicate"}` for an id already stored; a payload that fails the checks below, or an attachment that cannot be decoded, gets 400.

Headers: `X-Timestamp` (unix seconds) and `X-Signature-256: sha256=<hex>`, where hex is HMAC-SHA256 with `WEBFORM_WEBHOOK_SECRET` over the ASCII timestamp, a dot, and the raw request body bytes: `HMAC(secret, "<timestamp>.<raw body>")`. The timestamp is part of the signed string so a captured request cannot be replayed with a new timestamp. The timestamp must be ASCII digits only (at most 12 of them). Requests older or newer than the replay window (default 300 seconds, `WEBFORM_REPLAY_WINDOW_SECONDS` may be 1 to 86,400) are rejected. The headers are checked first, before the body is read: a missing or malformed header, a signature that is not `sha256=` and 64 hex characters, or a timestamp outside the window gives 401 without reading the body. If the secret is empty every request is rejected (status 503); an invalid signature gives 401. Requests per minute and in flight per client address are limited (see "How the app uses them"); behind a proxy the address is the proxy's.

Body:

```json
{
  "id": "form-77",
  "name": "Pat Example",
  "email": "pat@customer.example",
  "subject": "optional",
  "message": "Please quote 4 pallets Hamburg to Milan",
  "submitted_at": "2026-12-01T09:00:00Z",
  "fields": {"origin": "Hamburg", "destination": "Milan", "weight_kg": 1200},
  "attachments": [{"name": "list.csv", "media_type": "text/csv", "content_base64": "..."}]
}
```

Only `message` and `email` matter for usefulness; everything else is optional. The payload is validated before it is accepted: `id`, `name`, `subject`, `message` and `submitted_at` must be strings (at most 128, 200, 300, 100,000 and 64 characters); `email` must be at most 254 characters and, when present, one plain address (no list, display name, angle brackets, spaces or control characters), because it becomes the recipient of the quote; `fields` is an object of at most 50 entries with keys up to 100 characters and text, number, boolean or null values up to 2,000 characters; `attachments` is a list of objects. `fields` entries are appended to the body text as `key: value` lines. At most 10 attachments of 10 MB each (decoded), with valid base64. `id` is the deduplication key; without it a hash of the body is used. The reference carries the payload, so `WebFormReader.fetch` makes no network call.

## Generic TMS output

Our own contract. Systems such as CargoWise or Magaya can be fed through an integrator that receives the webhook or reads the files. The only vendor-specific TMS connector is GoFreight (next section).

Known gap: `accept_url` is the customer's accept link, and it is still sent to the TMS: it is in the webhook body and the JSON file, and in the `accept_url` column of `quote_headers.csv`. This is deliberate (a TMS user can see the same link the customer has), but it is sensitive, because anyone who can read the webhook receiver's logs or the export folder can accept the quote as the customer. Protect both like the mailbox, and use an `https://` webhook receiver. The app does not store the link in its own database (only a hash), so a retried record (`tms-retry`) carries `accept_url` null. The GoFreight connector never sends it.

Quote dict passed to `record_quote` (only `quote_id` is required; extra keys pass through to JSON; Decimal and date values are serialised as strings). The app sends exactly these keys. `shipment` holds the extracted cargo and ports (each null when the request did not state it) and, for ocean quotes, `priced_port_of_loading` and `priced_port_of_discharge`: the ports the pricing engine priced from, each `{"code": "NLRTM", "name": "Rotterdam"}` taken from the rate sheet row (null for road quotes). They differ from the extracted ports when the request did not state them and the engine chose the discharge port. The GoFreight connector uses `shipment`, and the generic webhook and JSON file carry it unchanged (the CSV files do not). For rate sheets imported from a workbook, `sheet` and `row` name the workbook sheet and Excel row (for example `"FTL (rates.xlsx)"`, row 12); for CSV rate sheets, the file and its row.

```json
{
  "quote_id": "Q-1001", "request_id": "r1",
  "customer": {"name": "Pat Example", "email": "pat@customer.example"},
  "service": "groupage", "origin": "Hamburg", "destination": "Milan", "pickup_date": "2026-12-10",
  "currency": "EUR", "cost_eur": "300.00", "price_eur": "410.00", "margin": "0.27",
  "valid_until": "2026-12-31", "approved_by": "rep1", "approved_at": "2026-12-01T10:00:00Z",
  "accept_url": "https://desk.example.com/accept/abc",
  "cost_lines": [{"label": "Freight", "amount_eur": "250.00", "sheet": "road.xlsx", "row": 12,
                  "valid_from": "2026-01-01", "valid_to": "2026-12-31", "basis": "per 100 kg"}],
  "shipment": {"port_of_loading": null, "port_of_discharge": null,
               "priced_port_of_loading": null, "priced_port_of_discharge": null, "incoterm": "FCA", "pieces": 4,
               "weight_kg": 1200.0, "volume_cbm": 5.2, "containers": []}
}
```

Webhook: `POST TMS_WEBHOOK_URL`, body `{"schema_version": "1", "event": "quote.approved", "quote": {...}}` as compact JSON with sorted keys. Headers: `Content-Type: application/json`, `Idempotency-Key: quote-<quote_id>`, `X-Timestamp`, `X-Signature-256` (same scheme as the web form, secret `TMS_WEBHOOK_SECRET`). `TMS_WEBHOOK_URL` must be an `https://` address; `http://` is accepted only for `localhost`, `127.0.0.1` and `::1`, because the payload carries the customer's email, prices and the accept link. Retries: up to 4 attempts with waits of 1, 2 and 4 seconds on 408, 429, 5xx and on timeouts or connection errors; each retry has a fresh timestamp and signature but the same body and idempotency key. Other 4xx responses are not retried and raise `ConnectorError`, except 409, which counts as already recorded. The receiver should verify the signature, check the timestamp window and use the idempotency key to ignore repeats.

CSV cells that start with `=`, `+`, `-`, `@`, a tab or a carriage return get a leading apostrophe, so a spreadsheet opens them as text and not as a formula (customer names and subjects come from email). The JSON file keeps the values unchanged.

File export (`TMS_EXPORT_DIR`): per approved quote `<quote_id>.json` (same envelope as the webhook body, indented), plus two CSV files appended to, with a header row on first write. In the file name, characters other than letters, digits, dot, underscore and hyphen become `_` and a leading dot is replaced; when the name changed, a short hash of the original id is appended (for example `a_b-<10 hex characters>`), so two different ids never share files. The files are:

- `quote_headers.csv`: `quote_id, request_id, customer_name, customer_email, service, origin, destination, pickup_date, currency, cost_eur, price_eur, margin, valid_until, approved_by, approved_at, accept_url, exported_at`
- `quote_cost_lines.csv`: `quote_id, line_no, label, amount_eur, sheet, row, valid_from, valid_to, basis`

Order of writes: the cost-line rows first, then the header row, and the JSON file last, written through a temporary file and renamed. The JSON file is the commit marker: when it exists the quote counts as exported and recording it again leaves the files unchanged and returns `duplicate=True`. If an attempt was interrupted after the CSV rows, the retry sees the quote id in the CSV files, does not append the rows again and writes the JSON file. A thread lock and, where `fcntl` exists (POSIX), a file lock (`.export.lock` in the folder) serialise writers; on other systems keep one writer per folder.

## GoFreight TMS output

Status: written against GoFreight's public OpenAPI document (https://api.gofreight.com/bundle-prod.yaml, `info.version` v261218-0500, retrieved 2026-12-18) and tested against a local mock built from that document only (`tests/test_connectors_gofreight.py`, with `httpx.MockTransport`; every quotation body the connector sends is validated against the documented request schema). It has not been run against GoFreight, its staging server or any GoFreight account.

What the specification says:

- Servers: production `https://api.core.gofreight.co`, staging `https://api-stage.core.gofreight.co`. (The document itself is served from `api.gofreight.com`.)
- Authentication: an API key in the `X-GATEWAY-TOKEN` header. The document says to contact GoFreight customer support to apply for a key.
- `POST /api/v1/quotations` (CreateAQuotation) answers 201 with `{"ref": "..."}`. Documented error responses: 400 (malformed request), 401 (key missing or invalid), 403 (no permission), 500. No error body schema, no 409, 422 or 429, no rate limits and no `Retry-After` are documented.
- Required body fields: `office_ref` (digits), `transportation_mode`, `quotation_date` (YYYY-MM-DD), `ship_mode`, `description`, `is_valid`, `remark`, `quoted_by_ref` (digits). `ship_mode`, `description`, `remark`, `quoted_by_ref` and `quotation_date` are nullable.
- `transportation_mode` enum: `OI` (ocean import) and `OE` (ocean export) only. `ship_mode` enum: FCL, LCL, FAK, BLK, AIR, TK, but with only ocean transportation modes an air or road quotation cannot be expressed.
- `quotation_no` (1 to 32 characters) is optional and auto-generated when not given.
- `items` (line items): each needs `port_of_loading_ref`, `port_of_discharge_ref`, `carrier_ref`, `currency_ref`, `price_data`, `validity_date_from`, `validity_date_to`, `transit_time`, `estimated_arrival_date`, `estimated_departure_date`, `estimated_completion_date`, `via_ref`; all but `price_data` are nullable. Ports and places are UN/LOCODEs (5 characters). `price_data` is a list of `{quantity, rate, cost}` as decimal strings.
- `charge_groups`: each has `description` (1 to 128 characters), `location_ref` and `charge_items`. A charge item needs `currency_ref` and `use_separate_rate`; it has `billing_code_ref`, `description`, `carrier_ref`, `unit` (an enum, `LPS` is lump sum), `all_price_data {quantity, rate, cost}`, `separate_price_data` and `remark`.
- Idempotency: no idempotency key or header is documented. There is no list or search of quotations (only `GET /api/v1/quotations/{ref}` by GoFreight's own ref, and `PATCH` of the remark), so the connector cannot look up an existing quotation by our reference before creating one.
- Lookups documented and used: `GET /api/v1/users/username/{username}` (user ref and default office), `GET /api/v1/currency-codes?office_ref=` (currency ref by ISO code), `GET /api/v1/trade-partners?name=&type[]=CS&is_active=true` (exact-name filter; type CS is customer). Documented but not usable for our data: `GET /api/v1/locations` filters by UN/LOCODE or country, not by name; `GET /api/v1/offices` has no filter.
- The document states its licence as Apache 2.0 (`info.license`).

Mapping from the quote dict (`GoFreightTmsRecorder.build_body`):

| GoFreight field | Value |
| --- | --- |
| `office_ref` | `GOFREIGHT_OFFICE_REF`, or the default office of `GOFREIGHT_QUOTED_BY_USERNAME` |
| `quoted_by_ref` | `GOFREIGHT_QUOTED_BY_REF`, or the ref of `GOFREIGHT_QUOTED_BY_USERNAME`, else null |
| `transportation_mode` | `GOFREIGHT_TRANSPORTATION_MODE`, default `OI`. The desk's ocean prices include destination terminal charges, import customs clearance and delivery inland, which is the import side; set `OE` if you quote exports |
| `ship_mode` | `FCL` or `LCL` from `service` |
| `quotation_no` | the desk's quote id (for example `Q-E0004`), left out when longer than 32 characters (GoFreight then numbers it) |
| `quotation_date`, `validity_date_from` | date of `approved_at` (UTC) |
| `validity_date_to` | `valid_until` |
| `is_valid` | true |
| `description` | for example `Ocean FCL Shanghai to Milan (1 x 40HC)` |
| `remark` | desk quote id, customer name and email, sell, cost and margin, approver and time. The accept link is not sent |
| `incoterms` | `shipment.incoterm` when it is one of the documented values, otherwise left out |
| `package`, `weight_kg`, `measurement_cbm` | `shipment.pieces`, `shipment.weight_kg`, `shipment.volume_cbm` when known; `package_unit_ref` only when `GOFREIGHT_PACKAGE_UNIT_REF` is set |
| `customer_ref` | from the mapping file by email address or `@domain`; else the trade partner lookup by exact customer name, used only when exactly one active customer matches; else left out |
| `items[0]` | one line item: `port_of_loading_ref` from `shipment.port_of_loading`, else `origin`, else the priced port of loading; `port_of_discharge_ref` from `shipment.port_of_discharge`, else the priced port of discharge (`shipment.priced_port_of_*`, whose code is a UN/LOCODE), `place_of_receipt_ref` and `place_of_delivery_ref` from `origin` and `destination` when they differ from the ports; each a UN/LOCODE given as such or mapped by name in the mapping file, else null. `currency_ref` from `GOFREIGHT_CURRENCY_REF` or the currency lookup. Validity as above. `carrier_ref`, `transit_time`, the estimated dates and `via_ref` are null. `price_data` is one entry for the ocean freight cost lines (labels starting with "Ocean freight"): quantity `1`, `cost` their sum, `rate` their share of the sell price |
| `charge_groups[0]` | one group "Charges" with one charge item per other cost line: `description` the label (cut to 128 characters), `unit` `LPS`, `use_separate_rate` false, `all_price_data` quantity `1`, `cost` the line amount, `rate` its share of the sell price; `remark` cites the rate sheet, row, validity and basis; `billing_code_ref` null |

The approved price is spread over the cost lines in proportion to cost, rounded to cents, with the last line taking the rounding difference, so the rates add up to the approved price and the costs to the quote's cost exactly. Fields not listed (`service_term_from`, `service_term_to`, `weight_lb`, `measurement_cft`, `ocean_freight_rate_unit_list`, `source_info`, `separate_price_data`) are not sent. No field outside the documented schema is sent.

Unsupported services: for `groupage`, `ftl` or any service other than `fcl` and `lcl`, `record_quote` makes no call and returns `RecordResult(ok=True, skipped=True)` with a detail saying the service is not supported by this TMS connector. In the registry the webhook and/or file export then record the quote when configured (see the registry rules above). The app stores a skipped result with `skipped` set on the TMS record, as an audit entry `tms_skipped`, and its response carries `"skipped": true`. The Delivery panel shows it as "Not recorded in the TMS" with the reason, and the rep can try again (`tms-retry`) once a fallback target is configured.

HTTP behaviour:

- httpx with a 20 second timeout (10 seconds to connect). Up to 4 attempts, waiting `Retry-After` (in seconds or as an HTTP date, at most 60 seconds) or otherwise 1, 2 and 4 seconds. The create call (POST) is retried only on 429 (the request was refused) and on connect-level failures (connection refused, connect timeout, pool timeout), where it never reached GoFreight. A read timeout, a dropped connection or any 5xx on the create call is not retried, because the quotation may already exist: the connector raises `QuotationMaybeCreated`, whose message gives the quotation number to look for in GoFreight (or says to look for the desk reference in the quotation remark). Lookups (GET) are retried on 429, 5xx and any transport failure.
- 401 raises "GoFreight rejected the API token". 403 and other 4xx raise an error with the status and the first 500 characters of the body; the token is replaced by `[token]` if the body echoes it. The token is sent only in the header and is never logged or put in an error.
- Duplicates: the recorder remembers the quotations it created in this process and returns `duplicate=True` for a quote id it already recorded. The app stores a `QuotationMaybeCreated` outcome on the TMS record (`maybe_created`) and shows it to the rep. `POST /api/requests/{id}/tms-retry` then refuses to record the quote again until the request body carries `{"confirmed": true}`, which the rep sends after checking GoFreight for the quotation. The app records a quote again only after a failed attempt (the rep's retry). Because GoFreight documents no idempotency mechanism and no search by quotation number, a 5xx after GoFreight stored the quotation, followed by a retry, can create a second quotation. Whether GoFreight rejects a repeated `quotation_no` is not documented.

Variables (all in `.env.example`):

| Variable | Meaning |
| --- | --- |
| `GOFREIGHT_API_TOKEN` | API key; empty means the connector is off |
| `GOFREIGHT_BASE_URL` | empty: production `https://api.core.gofreight.co`; the staging server is `https://api-stage.core.gofreight.co`; must be https |
| `GOFREIGHT_OFFICE_REF` | office ref (digits); required unless `GOFREIGHT_QUOTED_BY_USERNAME` is set |
| `GOFREIGHT_QUOTED_BY_REF` | user ref (digits) of the quoting user |
| `GOFREIGHT_QUOTED_BY_USERNAME` | username looked up once for the user ref and, if needed, the default office |
| `GOFREIGHT_TRANSPORTATION_MODE` | `OI` (default) or `OE` |
| `GOFREIGHT_CURRENCY_REF` | currency ref (digits); empty: looked up by the quote's ISO code (EUR) |
| `GOFREIGHT_PACKAGE_UNIT_REF` | package unit ref from GoFreight's package units list; sent with the number of pieces |
| `GOFREIGHT_MAPPING_FILE` | optional JSON file, see below |

Mapping file:

```json
{
  "locations": {"Shanghai": "CNSHA", "Rotterdam": "NLRTM", "Milan": "ITMIL"},
  "customers": {"buyer@example.com": "TP-00001", "@example.org": "TP-00002"}
}
```

Names are matched without regard to case and extra spaces. Location values must be UN/LOCODEs. A value that is already a UN/LOCODE in capitals (as in the rate sheets) needs no mapping. The file is read at start-up; an unreadable file or a value that is not a UN/LOCODE stops the start with a message.

What the GoFreight side needs: an API key from GoFreight customer support, the office and user the desk quotes as, EUR set up as a currency (or its ref in `GOFREIGHT_CURRENCY_REF`), and customers as trade partners of type customer if `customer_ref` should be filled.

Not confirmed (the specification does not say, or nothing was run):

- Whether GoFreight gives a developer or a new customer a staging key, and how fast. Nothing has been sent to either server.
- Whether quotations for air or trucking are possible through the API: the documented `transportation_mode` enum has only OI and OE, although `ship_mode` lists AIR and TK.
- The meaning of `rate` and `cost` in `price_data` and `all_price_data`: the document only says "Rate" and "Cost". The connector reads them as sell and buy amounts and always sends quantity 1, so per-unit or total makes no difference. The document's own example (`quantity` 1, `rate` 3.0, `cost` 3000.0) does not settle it.
- Whether a line item with all its nullable fields null is accepted, and whether one `price_data` entry without `ocean_freight_rate_unit_list` is how GoFreight expects an all-in ocean freight amount.
- Whether `quotation_no` must be unique, and what GoFreight answers for a repeated one.
- The error body format, and whether GoFreight sends 429 or `Retry-After` at all.
- Whether the trade partner `name` filter is case-sensitive (the document says "exact").
- The `pattern` values in the document (for example `YYYY-MM-DD`) are placeholders, not regular expressions; the connector sends ISO dates as the `format` says.
- GoFreight's webhooks (events sent by GoFreight) are not used.

## SMTP email output

`SmtpEmailSender` connects to `SMTP_HOST:SMTP_PORT`. With `SMTP_SECURITY=starttls` (the default except on port 465) it issues STARTTLS with a default verifying TLS context; with `ssl` (the default on port 465) it opens an implicit TLS connection with that context. It then logs in (only if `SMTP_USER` is set) and sends. The recipient must be one plain address (no list, display name, angle brackets, spaces or line breaks); anything else raises `ConnectorError` before a connection is opened, and so does a subject with a line break. If `SMTP_HOST` or `SMTP_FROM` is set without the other (or with other `SMTP_*` variables only), the start fails with a message. Plain text, plus an HTML alternative when `html` is given. For replies, `reply_to_external_id` is used as the `In-Reply-To` and `References` header, so pass the original RFC 5322 Message-ID (the Graph connector's `raw["internetMessageId"]`), not a Graph id. An error while closing the connection after the server accepted the message does not count as a failed send, so the rep is not invited to send the quote twice.

## Simulated connectors (demo mode)

`SimulatedMailbox.deliver(message)` stores a message and returns its reference; `fetch` returns it. `SimulatedEmailSender` and `SimulatedTms` keep what was "sent" in memory (`.sent`, `.recorded`) and, with `DEMO_STATE_DIR`, also append to `sent_emails.jsonl` and `tms_quotes.jsonl`. References look like `sim-mail-...` and `sim-tms-...`, and `detail` says "simulated". No network calls.

## Documentation used

Microsoft (read 2026-12-17):

- https://learn.microsoft.com/en-us/graph/api/subscription-post-subscriptions?view=graph-rest-1.0
- https://learn.microsoft.com/en-us/graph/api/subscription-update?view=graph-rest-1.0
- https://learn.microsoft.com/en-us/graph/api/resources/subscription?view=graph-rest-1.0 (lifetime table, 10,080 minutes for Outlook messages; clientState maximum 128)
- https://learn.microsoft.com/en-us/graph/change-notifications-delivery-webhooks (validation handshake, notification payload, 3 second response, retries)
- https://learn.microsoft.com/en-us/graph/api/message-get?view=graph-rest-1.0
- https://learn.microsoft.com/en-us/graph/api/message-list-attachments?view=graph-rest-1.0
- https://learn.microsoft.com/en-us/graph/api/user-sendmail?view=graph-rest-1.0
- https://learn.microsoft.com/en-us/graph/api/message-reply?view=graph-rest-1.0
- https://learn.microsoft.com/en-us/graph/throttling
- https://learn.microsoft.com/en-us/graph/api/mailfolder-list-messages?view=graph-rest-1.0 (list messages in a folder; permissions)
- https://learn.microsoft.com/en-us/graph/api/user-list-messages?view=graph-rest-1.0 (`$orderby` properties must be in `$filter`; page size 10 by default, `$top` up to 1000)
- https://learn.microsoft.com/en-us/graph/filter-query-parameter (`receivedDateTime ge` with an unquoted DateTimeOffset)
- https://learn.microsoft.com/en-us/graph/paging (`@odata.nextLink`)
- https://learn.microsoft.com/en-us/graph/api/resources/mailfolder?view=graph-rest-1.0 (well-known folder name `inbox`)
- https://learn.microsoft.com/en-us/entra/identity-platform/v2-oauth2-client-creds-grant-flow

GoFreight (read 2026-12-18):

- https://api.gofreight.com/bundle-prod.yaml (OpenAPI 3.0.2, `info.version` v261218-0500): `POST /api/v1/quotations` (CreateAQuotation), `GET` and `PATCH /api/v1/quotations/{ref}`, `GET /api/v1/users/username/{username}`, `GET /api/v1/currency-codes`, `GET /api/v1/trade-partners`, `GET /api/v1/offices`, `GET /api/v1/locations`, `GET /api/v1/package-units`, `GET /api/v1/shipments/container-sizes`, `servers`, `components.securitySchemes`, `components.responses`. A trimmed copy of the parts used is in `tests/connectors/gofreight_openapi_excerpt.yaml`.

## Not confirmed from the documentation

- The `nextLink` paging of the attachments list is handled because it is standard OData behaviour; the attachments page read does not show an example with a `nextLink`.
- Whether the attachment list includes `contentBytes` for large files was not stated on the page read. The code fetches the single attachment when the field is missing. Attachments over 3 MB may need a different call (upload sessions are documented for sending, not for reading); this was not read.
- Exact rate limits for sendMail were not read (the Exchange Online limits page was linked, not fetched).
- Scoping an app to one mailbox (application access policy or RBAC for Applications) was not read from Microsoft's documentation.
- Microsoft's statement that a request beyond the maximum lifetime will fail "in the future": the code caps at the documented maximum to stay safe.
- Whether a renewal of a subscription whose `notificationUrl` validation token has expired needs reauthorisation: the lifecycle notification flow (`reauthorizationRequired`) is not implemented because no `lifecycleNotificationUrl` is set; renewing through `PATCH` refreshes the token according to the delivery page.
- Behaviour on a live system, including real notification timing and tenant policies, is untested.
