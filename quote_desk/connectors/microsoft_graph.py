"""Microsoft Graph v1.0 connector: shared-mailbox input (change notifications) and email output.

Written against Microsoft's public documentation (URLs in docs/connectors.md). Tested only against
a local mock server, never against a live tenant.

Environment variables: GRAPH_TENANT_ID, GRAPH_CLIENT_ID, GRAPH_CLIENT_SECRET, GRAPH_MAILBOX,
GRAPH_WEBHOOK_CLIENT_STATE. Authentication is app-only (client credentials) with application
permissions Mail.Read and Mail.Send.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import time
from collections import OrderedDict
from collections.abc import Callable, Mapping
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import quote, urlsplit

import httpx

from .base import (Attachment, ConnectorError, ConnectorNotConfigured, EventReference,
                   InboundMessage, SendResult, VerificationResult, clean, single_address)

log = logging.getLogger("quote_desk.graph")

SOURCE = "microsoft_graph"
GRAPH_BASE = "https://graph.microsoft.com/v1.0"
LOGIN_BASE = "https://login.microsoftonline.com"
GRAPH_SCOPE = "https://graph.microsoft.com/.default"

# Documented maximum for Outlook message subscriptions: 10,080 minutes. Default stays below it.
MAX_MAIL_SUBSCRIPTION_MINUTES = 10080
DEFAULT_SUBSCRIPTION_MINUTES = 10000
MAX_CLIENT_STATE_LENGTH = 128  # documented limit on subscription.clientState
TOKEN_SAFETY_MARGIN_SECONDS = 60
MAX_RETRIES = 3
MAX_RETRY_AFTER_SECONDS = 60
# Graph returns the same message under a new id after it moves folders, unless the immutable id is asked for.
IMMUTABLE_ID = 'IdType="ImmutableId"'
READ_RETRY_STATUSES = (429, 502, 503, 504)  # safe to repeat a GET after these
WRITE_RETRY_STATUSES = (429, 503)  # throttling answers; other writes are not repeated
MAX_ATTACHMENT_BYTES = 20 * 1024 * 1024  # per attachment; larger ones are skipped and named
MAX_ATTACHMENTS_TOTAL_BYTES = 60 * 1024 * 1024  # per message
DEFAULT_MAX_PAGES = 500  # list_since: pages of 100 messages
REJECTION_LOG_EVERY = 10  # clientState rejections: one ERROR line for the first and then each 10th


def client_state_fingerprint(client_state: str, notification_url: str) -> str:
    """Short fingerprint of the clientState a subscription was created with (Graph never returns it),
    kept by the caller with its own state so a rotated secret is noticed. Not reversible in practice
    for a random secret; only 48 bits are kept."""
    return hashlib.sha256(f"clientState|{notification_url}|{client_state}".encode()).hexdigest()[:12]


class RefList(list):
    """A list of EventReference with `truncated`: True when the listing stopped at the page cap."""
    truncated: bool = False


class GraphClient:
    """Thin authenticated client: token cache, 401 refresh once, 429/503 retry with Retry-After."""

    def __init__(self, tenant_id: str, client_id: str, client_secret: str, mailbox: str, *,
                 http: httpx.Client | None = None, clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], None] = time.sleep, base_url: str = GRAPH_BASE,
                 login_base: str = LOGIN_BASE) -> None:
        if not (tenant_id and client_id and client_secret and mailbox):
            raise ConnectorNotConfigured("GRAPH_TENANT_ID, GRAPH_CLIENT_ID, GRAPH_CLIENT_SECRET and "
                                         "GRAPH_MAILBOX must all be set")
        self.tenant_id, self.client_id, self._secret, self.mailbox = tenant_id, client_id, client_secret, mailbox
        self.http = http or httpx.Client(timeout=30.0)
        self._clock, self._sleep = clock, sleep
        self.base_url, self.login_base = base_url.rstrip("/"), login_base.rstrip("/")
        self._token: str | None = None
        self._token_expires_at = 0.0

    # ---- auth -------------------------------------------------------------------------------
    def token(self, *, force: bool = False) -> str:
        if not force and self._token and self._clock() < self._token_expires_at:
            return self._token
        url = f"{self.login_base}/{self.tenant_id}/oauth2/v2.0/token"
        try:
            resp = self.http.post(url, data={
                "client_id": self.client_id, "client_secret": self._secret,
                "scope": GRAPH_SCOPE, "grant_type": "client_credentials"})
        except httpx.HTTPError as exc:
            raise ConnectorError(f"token request failed: {exc.__class__.__name__}") from exc
        if resp.status_code != 200:
            code = _error_code(resp)
            raise ConnectorError(f"token request returned {resp.status_code} {code}".strip())
        try:
            body = resp.json()
            token = body["access_token"]
            expires_in = int(body.get("expires_in", 3600))
            if not isinstance(token, str) or not token:
                raise ValueError("empty token")
        except (ValueError, KeyError, TypeError, AttributeError) as exc:
            raise ConnectorError("token response was not the expected JSON") from exc
        self._token = token
        self._token_expires_at = self._clock() + expires_in - TOKEN_SAFETY_MARGIN_SECONDS
        return self._token

    # ---- requests ---------------------------------------------------------------------------
    def request(self, method: str, path_or_url: str, *, json_body: Any = None,
                params: Mapping[str, str] | None = None, headers: Mapping[str, str] | None = None,
                expected: tuple[int, ...] = (200,)) -> httpx.Response:
        if urlsplit(path_or_url).scheme:
            if not self._same_origin(path_or_url):  # e.g. a poisoned @odata.nextLink: never send the token there
                raise ConnectorError("refusing to send the Graph token to a different host")
            url = path_or_url
        else:
            url = f"{self.base_url}/{path_or_url.lstrip('/')}"
        extra = dict(headers or {})
        prefer = ", ".join(p for p in (extra.pop("Prefer", ""), IMMUTABLE_ID) if p)
        extra["Prefer"] = prefer
        headers = extra
        retry_statuses = READ_RETRY_STATUSES if method.upper() in ("GET", "HEAD") else WRITE_RETRY_STATUSES
        refreshed = False
        attempt = 0
        while True:
            hdrs = {"Authorization": f"Bearer {self.token()}", **(headers or {})}
            try:
                resp = self.http.request(method, url, json=json_body, params=params, headers=hdrs)
            except httpx.HTTPError as exc:
                raise ConnectorError(f"{method} {url} failed: {exc.__class__.__name__}") from exc
            if resp.status_code == 401 and not refreshed:
                refreshed = True
                self._token = None
                self.token(force=True)
                continue
            if resp.status_code in retry_statuses and attempt < MAX_RETRIES:
                attempt += 1
                self._sleep(_retry_delay(resp, attempt))
                continue
            if resp.status_code in expected:
                return resp
            raise ConnectorError(f"{method} {url} returned {resp.status_code} {_error_code(resp)}".strip())

    def _same_origin(self, url: str) -> bool:
        a, b = urlsplit(url), urlsplit(self.base_url)
        return (a.scheme, a.hostname, a.port or 443) == (b.scheme, b.hostname, b.port or (443 if b.scheme == "https" else 80))

    # ---- subscriptions ----------------------------------------------------------------------
    @property
    def inbox_resource(self) -> str:
        return f"users/{self.mailbox}/mailFolders('inbox')/messages"

    def create_subscription(self, notification_url: str, client_state: str, *,
                            minutes: int = DEFAULT_SUBSCRIPTION_MINUTES, now: datetime | None = None) -> dict:
        if not notification_url.startswith("https://"):
            raise ConnectorError("notificationUrl must use HTTPS")
        if not client_state or len(client_state) > MAX_CLIENT_STATE_LENGTH:
            raise ConnectorError("clientState is required and at most 128 characters")
        body = {
            "changeType": "created",
            "notificationUrl": notification_url,
            "resource": self.inbox_resource,
            "expirationDateTime": _expiry(minutes, now),
            "clientState": client_state,
            "latestSupportedTlsVersion": "v1_2",
        }
        return _json(self.request("POST", "subscriptions", json_body=body, expected=(201,)))

    def renew_subscription(self, subscription_id: str, *, minutes: int = DEFAULT_SUBSCRIPTION_MINUTES,
                           now: datetime | None = None) -> dict:
        body = {"expirationDateTime": _expiry(minutes, now)}
        return _json(self.request("PATCH", f"subscriptions/{quote(subscription_id, safe='')}",
                                  json_body=body, expected=(200,)))

    def delete_subscription(self, subscription_id: str) -> None:
        self.request("DELETE", f"subscriptions/{quote(subscription_id, safe='')}", expected=(204,))

    def list_subscriptions(self) -> list[dict]:
        return _json(self.request("GET", "subscriptions")).get("value", [])

    def ensure_subscription(self, notification_url: str, client_state: str, *,
                            minutes: int = DEFAULT_SUBSCRIPTION_MINUTES, attributed: bool = True) -> dict:
        """Renew the matching subscription if one exists, otherwise create it.

        Graph rejects a second subscription with the same changeType and resource (409), and a
        renewal of an expired one returns 404. Both cases fall back to the other path.

        Graph never returns a subscription's clientState, and a renewal cannot change it. `attributed`
        says the caller knows the matching subscription was created with this `client_state` (it kept
        `client_state_fingerprint`). When it is False (a rotated secret, or a subscription of unknown
        origin) the matching subscription is deleted and created again, so the secret the notifications
        carry is the one the app checks.
        """
        for sub in self.list_subscriptions():
            if sub.get("resource", "").lower() == self.inbox_resource.lower() \
                    and sub.get("notificationUrl") == notification_url:
                if not attributed:
                    log.warning("recreating Graph subscription %s: its clientState cannot be verified", sub.get("id"))
                    try:
                        self.delete_subscription(sub["id"])
                    except ConnectorError as exc:
                        if "404" not in str(exc):
                            raise
                    break
                try:
                    return self.renew_subscription(sub["id"], minutes=minutes)
                except ConnectorError:
                    break
        return self.create_subscription(notification_url, client_state, minutes=minutes)


class GraphWebhook:
    """Receives Graph change notifications for new mail in the shared mailbox."""
    source = SOURCE

    def __init__(self, client_state: str, *, dedupe_size: int = 2048, tenant_id: str = "") -> None:
        if not client_state:
            raise ConnectorNotConfigured("GRAPH_WEBHOOK_CLIENT_STATE must be set")
        self._client_state = client_state.encode("utf-8")
        self._tenant_id = (tenant_id or "").strip().lower()
        self._subscription_ids: set[str] = set()
        self.client_state_rejections = 0
        self.last_client_state_rejection: str | None = None
        self._seen: OrderedDict[str, None] = OrderedDict()
        self._dedupe_size = dedupe_size

    def verify(self, headers: Mapping[str, str], raw_body: bytes,
               query: Mapping[str, str] | None = None) -> VerificationResult:
        token = (query or {}).get("validationToken")
        if token:
            # `query` is expected to be URL-decoded already, as web frameworks do. Echo as text/plain.
            return VerificationResult(ok=True, status=200, handshake=True, response_body=token,
                                      response_content_type="text/plain")
        items = self._items(raw_body)
        if items is None:
            return VerificationResult(ok=False, status=400, reason="body is not a change notification collection")
        for item in items:
            state = item.get("clientState")
            if not isinstance(state, str) or not hmac.compare_digest(state.encode("utf-8"), self._client_state):
                self._note_rejection()
                return VerificationResult(ok=False, status=401, reason="clientState mismatch")
            tenant = item.get("tenantId")
            if self._tenant_id and isinstance(tenant, str) and tenant.strip().lower() != self._tenant_id:
                return VerificationResult(ok=False, status=401, reason="tenantId mismatch")
            sub_id = item.get("subscriptionId")
            if self._subscription_ids and isinstance(sub_id, str) and sub_id not in self._subscription_ids:
                return VerificationResult(ok=False, status=401, reason="unknown subscriptionId")
        return VerificationResult(ok=True, status=202)

    def expect_subscription(self, subscription_id: str) -> None:
        """Once any id is registered, notifications for other subscription ids are refused. Call it with
        every subscription id this deployment owns (all processes must know the same ids)."""
        if subscription_id:
            self._subscription_ids.add(subscription_id)

    def _note_rejection(self) -> None:
        self.client_state_rejections += 1
        self.last_client_state_rejection = datetime.now(timezone.utc).isoformat(timespec="seconds")
        if self.client_state_rejections % REJECTION_LOG_EVERY == 1:
            log.error("Microsoft Graph notification rejected: clientState does not match "
                      "GRAPH_WEBHOOK_CLIENT_STATE (%d so far). If the secret was rotated, the subscription "
                      "must be recreated (restart the app) or mail is not being received.",
                      self.client_state_rejections)

    def status(self) -> dict:
        """Counters for /api/status: rejected clientState checks since this process started."""
        return {"client_state_rejections": self.client_state_rejections,
                "last_client_state_rejection_at": self.last_client_state_rejection}

    def parse(self, headers: Mapping[str, str], raw_body: bytes) -> list[EventReference]:
        refs: list[EventReference] = []
        for item in self._items(raw_body) or []:
            if item.get("lifecycleEvent"):
                continue  # lifecycle notifications are not mail events
            if item.get("changeType") and item["changeType"] != "created":
                continue
            data = item.get("resourceData") or {}
            message_id = data.get("id") or str(item.get("resource", "")).rsplit("/", 1)[-1]
            if not message_id:
                continue
            if message_id in self._seen or any(r.external_id == message_id for r in refs):
                continue
            refs.append(EventReference(source=SOURCE, external_id=message_id,
                                       resource=str(item.get("resource", "")), raw=item))
        return refs

    def mark_seen(self, message_id: str) -> None:
        """Remember a message id once its message is stored, so a redelivered notification is skipped
        without a database lookup. Called only after the store succeeded: a notification whose fetch
        failed is never marked, and the stored job retries it."""
        self._seen[message_id] = None
        self._seen.move_to_end(message_id)
        while len(self._seen) > self._dedupe_size:
            self._seen.popitem(last=False)

    @staticmethod
    def _items(raw_body: bytes) -> list[dict] | None:
        try:
            payload = json.loads(raw_body or b"")
        except (ValueError, UnicodeDecodeError):
            return None
        value = payload.get("value") if isinstance(payload, dict) else None
        if not isinstance(value, list) or not value or not all(isinstance(v, dict) for v in value):
            return None
        return value


def _threading_headers(items: object) -> dict[str, str]:
    """In-Reply-To and References from Graph's internetMessageHeaders ([{name, value}]), lower-case names;
    used to link a customer's reply to the request it answers (rules.link_emails)."""
    out: dict[str, str] = {}
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict):
            continue
        name, value = str(item.get("name") or "").strip().lower(), item.get("value")
        if name in ("in-reply-to", "references") and isinstance(value, str) and value.strip():
            out[name] = value.strip()[:4000]
    return out


class GraphMailbox:
    """Fetches one message with its body (as text) and file attachments."""
    source = SOURCE
    MESSAGE_FIELDS = ("id,subject,body,from,sender,receivedDateTime,internetMessageId,"
                      "hasAttachments,conversationId,internetMessageHeaders")

    def __init__(self, client: GraphClient) -> None:
        self.client = client

    def fetch(self, reference: EventReference) -> InboundMessage:
        c = self.client
        mid = quote(reference.external_id, safe="")
        base = f"users/{c.mailbox}/messages/{mid}"
        msg = _json(c.request("GET", base, params={"$select": self.MESSAGE_FIELDS},
                              headers={"Prefer": 'outlook.body-content-type="text"'}))
        who = (msg.get("from") or msg.get("sender") or {}).get("emailAddress", {})
        attachments: list[Attachment] = []
        skipped: list[str] = []
        total = 0
        if msg.get("hasAttachments"):
            for att in self._attachment_items(base):
                kind = str(att.get("@odata.type", ""))
                if not kind.endswith("fileAttachment"):
                    skipped.append(att.get("name", "?"))
                    continue
                if att.get("isInline"):
                    continue
                name = att.get("name", "attachment")
                if _too_big(att.get("size"), total):
                    skipped.append(f"{name} (too large)")
                    continue
                if "contentBytes" not in att:
                    att = _json(c.request("GET", f"{base}/attachments/{quote(att['id'], safe='')}"))
                encoded = att.get("contentBytes") or ""
                if _too_big(len(encoded) * 3 // 4, total):  # before decoding, so a huge file is not copied
                    skipped.append(f"{name} (too large)")
                    continue
                try:
                    content = base64.b64decode(encoded)
                except (ValueError, TypeError) as exc:
                    raise ConnectorError(f"attachment {name!r} is not valid base64") from exc
                total += len(content)
                attachments.append(Attachment(name=name,
                                              media_type=att.get("contentType") or "application/octet-stream",
                                              content=content))
        headers = _threading_headers(msg.get("internetMessageHeaders"))
        raw = {"id": msg.get("id"), "internetMessageId": msg.get("internetMessageId"),
               "conversationId": msg.get("conversationId"), "skipped_attachments": skipped,
               "inReplyTo": headers.get("in-reply-to"), "references": headers.get("references")}
        return InboundMessage(
            source=SOURCE, external_id=msg.get("id") or reference.external_id,
            sender=who.get("address", ""), sender_name=who.get("name", ""),
            subject=msg.get("subject") or "", body_text=(msg.get("body") or {}).get("content", ""),
            received_at=_parse_dt(msg.get("receivedDateTime")), attachments=attachments, raw=raw)

    def list_since(self, since: datetime, *, page_size: int = 100, max_pages: int = DEFAULT_MAX_PAGES) -> RefList:
        """Messages received in the inbox at or after `since`, oldest first, for the catch-up after a
        restart or a subscription renewal. Documented call: GET /users/{id}/mailFolders/{id}/messages
        with $filter on receivedDateTime (DateTimeOffset literal, unquoted), $orderby on the same
        property (Graph requires $orderby properties to appear in $filter), $select and $top (1 to
        1000), following @odata.nextLink (same host only). Stops at `max_pages`; the result then has
        `truncated` True (and a WARNING is logged): the newest messages are the ones left out, because the
        listing is oldest first. See docs/connectors.md for the documentation links."""
        stamp = since.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        params: dict[str, str] | None = {
            "$filter": f"receivedDateTime ge {stamp}", "$orderby": "receivedDateTime asc",
            "$select": "id,receivedDateTime", "$top": str(max(1, min(int(page_size), 1000)))}
        url: str | None = f"users/{self.client.mailbox}/mailFolders/inbox/messages"
        refs = RefList()
        pages = 0
        while url and pages < max_pages:
            page = _json(self.client.request("GET", url, params=params))
            pages += 1
            for item in page.get("value", []):
                if item.get("id"):
                    refs.append(EventReference(source=SOURCE, external_id=item["id"],
                                               resource=f"users/{self.client.mailbox}/messages/{item['id']}",
                                               raw={"receivedDateTime": item.get("receivedDateTime"),
                                                    "catch_up": True}))
            url, params = page.get("@odata.nextLink"), None  # the next link carries the query
        if url:
            refs.truncated = True
            log.warning("Graph catch-up stopped after %d pages (%d messages): newer messages were not listed",
                        pages, len(refs))
        return refs

    def _attachment_items(self, base: str) -> list[dict]:
        items: list[dict] = []
        url: str | None = f"{base}/attachments"
        while url:
            page = _json(self.client.request("GET", url))
            items.extend(page.get("value", []))
            url = page.get("@odata.nextLink")
        return items


class GraphEmailSender:
    """Sends the quote from the shared mailbox (sendMail), or as a reply in the original thread."""

    def __init__(self, client: GraphClient) -> None:
        self.client = client

    def send(self, to: str, subject: str, body_text: str, *,
             reply_to_external_id: str | None = None, html: str | None = None) -> SendResult:
        content_type, content = ("HTML", html) if html else ("Text", body_text)
        body = {"contentType": content_type, "content": content}
        recipients = [{"emailAddress": {"address": single_address(to)}}]
        c = self.client
        if reply_to_external_id:
            # Graph: give either `comment` or message.body, not both. The subject stays as Outlook sets it.
            path = f"users/{c.mailbox}/messages/{quote(reply_to_external_id, safe='')}/reply"
            payload: dict[str, Any] = {"message": {"body": body, "toRecipients": recipients}}
        else:
            path = f"users/{c.mailbox}/sendMail"
            payload = {"message": {"subject": subject, "body": body, "toRecipients": recipients},
                       "saveToSentItems": True}
        c.request("POST", path, json_body=payload, expected=(202,))
        return SendResult(ok=True, reference=None, detail="accepted by Microsoft Graph (202)")


def from_env(env: Mapping[str, str]) -> tuple[GraphClient, GraphWebhook, GraphMailbox, GraphEmailSender] | None:
    """Build the four Graph objects when all five variables are set; None when none is set. A partly
    set group raises ConnectorNotConfigured naming the missing variables (never a silent simulation)."""
    names = ("GRAPH_TENANT_ID", "GRAPH_CLIENT_ID", "GRAPH_CLIENT_SECRET", "GRAPH_MAILBOX",
             "GRAPH_WEBHOOK_CLIENT_STATE")
    values = [clean(env, k) for k in names]
    if not any(values):
        return None
    if not all(values):
        raise ConnectorNotConfigured("Microsoft Graph settings are incomplete, missing: "
                                     + ", ".join(k for k, v in zip(names, values) if not v))
    client = GraphClient(*values[:4])
    # tenant_id is not passed to GraphWebhook: GRAPH_TENANT_ID may be a domain name, not the GUID in tenantId
    return client, GraphWebhook(values[4]), GraphMailbox(client), GraphEmailSender(client)


# ---- helpers --------------------------------------------------------------------------------
def _expiry(minutes: int, now: datetime | None) -> str:
    minutes = max(45, min(int(minutes), MAX_MAIL_SUBSCRIPTION_MINUTES))  # Graph raises <45 to 45
    base = now or datetime.now(timezone.utc)
    return (base + timedelta(minutes=minutes)).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.0000000Z")


def _parse_dt(value: str | None) -> datetime:
    if not value:
        return datetime.now(timezone.utc)
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00")) if "." not in value else \
            datetime.fromisoformat(value.split(".")[0] + "+00:00")
    except (ValueError, AttributeError) as exc:
        raise ConnectorError("Graph returned a malformed date") from exc
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _json(resp: httpx.Response) -> dict:
    try:
        data = resp.json()
    except ValueError as exc:
        raise ConnectorError(f"Graph answered HTTP {resp.status_code} with a body that is not JSON") from exc
    if not isinstance(data, dict):
        raise ConnectorError("Graph answered with an unexpected JSON shape")
    return data


def _too_big(size: object, already: int) -> bool:
    return isinstance(size, int) and (size > MAX_ATTACHMENT_BYTES or already + size > MAX_ATTACHMENTS_TOTAL_BYTES)


def _retry_delay(resp: httpx.Response, attempt: int) -> float:
    header = resp.headers.get("Retry-After")
    try:
        return min(float(header), MAX_RETRY_AFTER_SECONDS) if header is not None else min(2.0 ** attempt, MAX_RETRY_AFTER_SECONDS)
    except ValueError:
        return min(2.0 ** attempt, MAX_RETRY_AFTER_SECONDS)


def _error_code(resp: httpx.Response) -> str:
    try:
        body = resp.json()
    except ValueError:
        return ""
    err = body.get("error")
    return str(err.get("code", "")) if isinstance(err, dict) else str(err or "")
