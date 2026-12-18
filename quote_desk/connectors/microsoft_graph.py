"""Microsoft Graph v1.0 connector: shared-mailbox input (change notifications) and email output.

Written against Microsoft's public documentation (URLs in docs/connectors.md). Tested only against
a local mock server, never against a live tenant.

Environment variables: GRAPH_TENANT_ID, GRAPH_CLIENT_ID, GRAPH_CLIENT_SECRET, GRAPH_MAILBOX,
GRAPH_WEBHOOK_CLIENT_STATE. Authentication is app-only (client credentials) with application
permissions Mail.Read and Mail.Send.
"""
from __future__ import annotations

import base64
import hmac
import json
import time
from collections import OrderedDict
from collections.abc import Callable, Mapping
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import quote

import httpx

from .base import (Attachment, ConnectorError, ConnectorNotConfigured, EventReference,
                   InboundMessage, SendResult, VerificationResult, clean)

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
        body = resp.json()
        self._token = body["access_token"]
        self._token_expires_at = self._clock() + int(body.get("expires_in", 3600)) - TOKEN_SAFETY_MARGIN_SECONDS
        return self._token

    # ---- requests ---------------------------------------------------------------------------
    def request(self, method: str, path_or_url: str, *, json_body: Any = None,
                params: Mapping[str, str] | None = None, headers: Mapping[str, str] | None = None,
                expected: tuple[int, ...] = (200,)) -> httpx.Response:
        url = path_or_url if path_or_url.startswith("http") else f"{self.base_url}/{path_or_url.lstrip('/')}"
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
            if resp.status_code in (429, 503) and attempt < MAX_RETRIES:
                attempt += 1
                self._sleep(_retry_delay(resp, attempt))
                continue
            if resp.status_code in expected:
                return resp
            raise ConnectorError(f"{method} {url} returned {resp.status_code} {_error_code(resp)}".strip())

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
        return self.request("POST", "subscriptions", json_body=body, expected=(201,)).json()

    def renew_subscription(self, subscription_id: str, *, minutes: int = DEFAULT_SUBSCRIPTION_MINUTES,
                           now: datetime | None = None) -> dict:
        body = {"expirationDateTime": _expiry(minutes, now)}
        return self.request("PATCH", f"subscriptions/{quote(subscription_id, safe='')}",
                            json_body=body, expected=(200,)).json()

    def delete_subscription(self, subscription_id: str) -> None:
        self.request("DELETE", f"subscriptions/{quote(subscription_id, safe='')}", expected=(204,))

    def list_subscriptions(self) -> list[dict]:
        return self.request("GET", "subscriptions").json().get("value", [])

    def ensure_subscription(self, notification_url: str, client_state: str, *,
                            minutes: int = DEFAULT_SUBSCRIPTION_MINUTES) -> dict:
        """Renew the matching subscription if one exists, otherwise create it.

        Graph rejects a second subscription with the same changeType and resource (409), and a
        renewal of an expired one returns 404. Both cases fall back to the other path.
        """
        for sub in self.list_subscriptions():
            if sub.get("resource", "").lower() == self.inbox_resource.lower() \
                    and sub.get("notificationUrl") == notification_url:
                try:
                    return self.renew_subscription(sub["id"], minutes=minutes)
                except ConnectorError:
                    break
        return self.create_subscription(notification_url, client_state, minutes=minutes)


class GraphWebhook:
    """Receives Graph change notifications for new mail in the shared mailbox."""
    source = SOURCE

    def __init__(self, client_state: str, *, dedupe_size: int = 2048) -> None:
        if not client_state:
            raise ConnectorNotConfigured("GRAPH_WEBHOOK_CLIENT_STATE must be set")
        self._client_state = client_state.encode("utf-8")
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
                return VerificationResult(ok=False, status=401, reason="clientState mismatch")
        return VerificationResult(ok=True, status=202)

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


class GraphMailbox:
    """Fetches one message with its body (as text) and file attachments."""
    source = SOURCE
    MESSAGE_FIELDS = ("id,subject,body,from,sender,receivedDateTime,internetMessageId,"
                      "hasAttachments,conversationId")

    def __init__(self, client: GraphClient) -> None:
        self.client = client

    def fetch(self, reference: EventReference) -> InboundMessage:
        c = self.client
        mid = quote(reference.external_id, safe="")
        base = f"users/{c.mailbox}/messages/{mid}"
        msg = c.request("GET", base, params={"$select": self.MESSAGE_FIELDS},
                        headers={"Prefer": 'outlook.body-content-type="text"'}).json()
        who = (msg.get("from") or msg.get("sender") or {}).get("emailAddress", {})
        attachments: list[Attachment] = []
        skipped: list[str] = []
        if msg.get("hasAttachments"):
            for att in self._attachment_items(base):
                kind = str(att.get("@odata.type", ""))
                if not kind.endswith("fileAttachment"):
                    skipped.append(att.get("name", "?"))
                    continue
                if att.get("isInline"):
                    continue
                if "contentBytes" not in att:
                    att = c.request("GET", f"{base}/attachments/{quote(att['id'], safe='')}").json()
                attachments.append(Attachment(name=att.get("name", "attachment"),
                                              media_type=att.get("contentType") or "application/octet-stream",
                                              content=base64.b64decode(att.get("contentBytes") or "")))
        raw = {"id": msg.get("id"), "internetMessageId": msg.get("internetMessageId"),
               "conversationId": msg.get("conversationId"), "skipped_attachments": skipped}
        return InboundMessage(
            source=SOURCE, external_id=msg.get("id") or reference.external_id,
            sender=who.get("address", ""), sender_name=who.get("name", ""),
            subject=msg.get("subject") or "", body_text=(msg.get("body") or {}).get("content", ""),
            received_at=_parse_dt(msg.get("receivedDateTime")), attachments=attachments, raw=raw)

    def list_since(self, since: datetime, *, page_size: int = 100, max_pages: int = 20) -> list[EventReference]:
        """Messages received in the inbox at or after `since`, oldest first, for the catch-up after a
        restart or a subscription renewal. Documented call: GET /users/{id}/mailFolders/{id}/messages
        with $filter on receivedDateTime (DateTimeOffset literal, unquoted), $orderby on the same
        property (Graph requires $orderby properties to appear in $filter), $select and $top (1 to
        1000), following @odata.nextLink. See docs/connectors.md for the documentation links."""
        stamp = since.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        params: dict[str, str] | None = {
            "$filter": f"receivedDateTime ge {stamp}", "$orderby": "receivedDateTime asc",
            "$select": "id,receivedDateTime", "$top": str(max(1, min(int(page_size), 1000)))}
        url: str | None = f"users/{self.client.mailbox}/mailFolders/inbox/messages"
        refs: list[EventReference] = []
        pages = 0
        while url and pages < max_pages:
            page = self.client.request("GET", url, params=params).json()
            pages += 1
            for item in page.get("value", []):
                if item.get("id"):
                    refs.append(EventReference(source=SOURCE, external_id=item["id"],
                                               resource=f"users/{self.client.mailbox}/messages/{item['id']}",
                                               raw={"receivedDateTime": item.get("receivedDateTime"),
                                                    "catch_up": True}))
            url, params = page.get("@odata.nextLink"), None  # the next link carries the query
        return refs

    def _attachment_items(self, base: str) -> list[dict]:
        items: list[dict] = []
        url: str | None = f"{base}/attachments"
        while url:
            page = self.client.request("GET", url).json()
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
        recipients = [{"emailAddress": {"address": to}}]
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
    """Build the four Graph objects when all five variables are set, else None."""
    values = [clean(env, k) for k in ("GRAPH_TENANT_ID", "GRAPH_CLIENT_ID", "GRAPH_CLIENT_SECRET",
                                      "GRAPH_MAILBOX", "GRAPH_WEBHOOK_CLIENT_STATE")]
    if not all(values):
        return None
    client = GraphClient(*values[:4])
    return client, GraphWebhook(values[4]), GraphMailbox(client), GraphEmailSender(client)


# ---- helpers --------------------------------------------------------------------------------
def _expiry(minutes: int, now: datetime | None) -> str:
    minutes = max(45, min(int(minutes), MAX_MAIL_SUBSCRIPTION_MINUTES))  # Graph raises <45 to 45
    base = now or datetime.now(timezone.utc)
    return (base + timedelta(minutes=minutes)).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.0000000Z")


def _parse_dt(value: str | None) -> datetime:
    if not value:
        return datetime.now(timezone.utc)
    return datetime.fromisoformat(value.replace("Z", "+00:00")) if "." not in value else \
        datetime.fromisoformat(value.split(".")[0] + "+00:00")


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
