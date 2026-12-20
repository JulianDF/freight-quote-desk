import json
from datetime import datetime, timezone

import httpx
import pytest

from quote_desk.connectors import ConnectorError, EventReference
from quote_desk.connectors.microsoft_graph import (GraphClient, GraphEmailSender, GraphMailbox,
                                                   GraphWebhook, MAX_MAIL_SUBSCRIPTION_MINUTES)
from tests.connectors.graph_fixtures import MESSAGE, NOTIFICATION, TOKEN_OK, attachment


class Mock:
    """Records requests; `routes` maps (method, path-suffix) to a list of responses used in order."""
    def __init__(self):
        self.requests, self.routes, self.token_n = [], {}, 0

    def add(self, method, suffix, *responses):
        self.routes[(method, suffix)] = list(responses)

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.host == "login.microsoftonline.com":
            self.token_n += 1
            return httpx.Response(200, json={**TOKEN_OK, "access_token": f"tok-{self.token_n}"})
        path = request.url.path
        for (method, suffix), queue in self.routes.items():
            if request.method == method and path.endswith(suffix):
                item = queue.pop(0) if len(queue) > 1 else queue[0]
                return item(request) if callable(item) else item
        return httpx.Response(404, json={"error": {"code": "NotFound"}})

    def graph_calls(self):
        return [r for r in self.requests if r.url.host == "graph.microsoft.com"]


class Clock:
    def __init__(self): self.t = 1000.0
    def __call__(self): return self.t


@pytest.fixture
def env():
    mock, clock, sleeps = Mock(), Clock(), []
    client = GraphClient("tenant-1", "client-1", "secret-1", "quotes@shared.test",
                         http=httpx.Client(transport=httpx.MockTransport(mock)),
                         clock=clock, sleep=sleeps.append)
    return mock, client, clock, sleeps


def test_token_request_shape_and_caching(env):
    mock, client, clock, _ = env
    mock.add("GET", "/subscriptions", httpx.Response(200, json={"value": []}))
    client.list_subscriptions(); client.list_subscriptions()
    token_reqs = [r for r in mock.requests if r.url.host == "login.microsoftonline.com"]
    assert len(token_reqs) == 1
    assert token_reqs[0].url.path == "/tenant-1/oauth2/v2.0/token"
    form = dict(x.split("=") for x in token_reqs[0].content.decode().split("&"))
    assert form["grant_type"] == "client_credentials"
    assert form["scope"] == "https%3A%2F%2Fgraph.microsoft.com%2F.default"
    clock.t += 3600  # past expiry
    client.list_subscriptions()
    assert mock.token_n == 2


def test_refresh_once_on_401(env):
    mock, client, _, _ = env
    mock.add("GET", "/subscriptions", httpx.Response(401, json={"error": {"code": "InvalidAuthenticationToken"}}),
             httpx.Response(200, json={"value": []}))
    assert client.list_subscriptions() == []
    assert mock.token_n == 2
    assert mock.graph_calls()[-1].headers["Authorization"] == "Bearer tok-2"


def test_second_401_raises(env):
    mock, client, _, _ = env
    mock.add("GET", "/subscriptions", httpx.Response(401, json={"error": {"code": "InvalidAuthenticationToken"}}))
    with pytest.raises(ConnectorError, match="401"):
        client.list_subscriptions()
    assert mock.token_n == 2


def test_429_retry_after_then_success(env):
    mock, client, _, sleeps = env
    mock.add("GET", "/subscriptions",
             httpx.Response(429, headers={"Retry-After": "7"}, json={"error": {"code": "TooManyRequests"}}),
             httpx.Response(503, json={"error": {"code": "ServiceNotAvailable"}}),
             httpx.Response(200, json={"value": []}))
    assert client.list_subscriptions() == []
    assert sleeps == [7.0, 4.0]  # Retry-After honoured, then exponential fallback (2**attempt) without header


def test_429_gives_up(env):
    mock, client, _, sleeps = env
    mock.add("GET", "/subscriptions", httpx.Response(429, headers={"Retry-After": "1"}, json={}))
    with pytest.raises(ConnectorError, match="429"):
        client.list_subscriptions()
    assert len(sleeps) == 3


def test_create_subscription_payload(env):
    mock, client, _, _ = env
    mock.add("POST", "/subscriptions", httpx.Response(201, json={"id": "sub-1"}))
    now = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
    client.create_subscription("https://desk.example.test/hooks/graph", "s3cret-state", minutes=999999, now=now)
    req = mock.graph_calls()[-1]
    body = json.loads(req.content)
    assert body == {
        "changeType": "created", "notificationUrl": "https://desk.example.test/hooks/graph",
        "resource": "users/quotes@shared.test/mailFolders('inbox')/messages",
        "expirationDateTime": "2026-12-08T12:00:00.0000000Z",  # capped at 10080 minutes = 7 days
        "clientState": "s3cret-state", "latestSupportedTlsVersion": "v1_2"}
    assert MAX_MAIL_SUBSCRIPTION_MINUTES == 10080


def test_create_rejects_http_url_and_long_state(env):
    _, client, _, _ = env
    with pytest.raises(ConnectorError):
        client.create_subscription("http://x.test/h", "state")
    with pytest.raises(ConnectorError):
        client.create_subscription("https://x.test/h", "x" * 129)


def test_renew_and_delete(env):
    mock, client, _, _ = env
    mock.add("PATCH", "/subscriptions/sub-1", httpx.Response(200, json={"id": "sub-1"}))
    mock.add("DELETE", "/subscriptions/sub-1", httpx.Response(204))
    now = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
    client.renew_subscription("sub-1", minutes=60, now=now)
    assert json.loads(mock.graph_calls()[-1].content) == {"expirationDateTime": "2026-12-01T13:00:00.0000000Z"}
    client.delete_subscription("sub-1")
    assert mock.graph_calls()[-1].method == "DELETE"


def test_ensure_subscription_renews_existing_or_creates(env):
    mock, client, _, _ = env
    url = "https://desk.example.test/hooks/graph"
    existing = {"id": "sub-1", "resource": client.inbox_resource, "notificationUrl": url}
    mock.add("GET", "/subscriptions", httpx.Response(200, json={"value": [existing]}))
    mock.add("PATCH", "/subscriptions/sub-1", httpx.Response(404, json={"error": {"code": "ResourceNotFound"}}))
    mock.add("POST", "/subscriptions", httpx.Response(201, json={"id": "sub-2"}))
    assert client.ensure_subscription(url, "state")["id"] == "sub-2"  # renewal 404 falls back to create


def test_handshake_echoes_token_as_text():
    hook = GraphWebhook("s3cret-state")
    res = hook.verify({}, b"", {"validationToken": "Validation: Testing client application reachability"})
    assert res.ok and res.handshake and res.status == 200
    assert res.response_content_type == "text/plain"
    assert res.response_body == "Validation: Testing client application reachability"


def test_client_state_good_bad_and_malformed():
    hook = GraphWebhook("s3cret-state")
    body = json.dumps(NOTIFICATION).encode()
    assert hook.verify({}, body).ok
    bad = json.loads(body); bad["value"][0]["clientState"] = "wrong"
    res = hook.verify({}, json.dumps(bad).encode())
    assert not res.ok and res.status == 401
    mixed = json.loads(body); mixed["value"].append({**mixed["value"][0], "clientState": "nope"})
    assert not hook.verify({}, json.dumps(mixed).encode()).ok  # one bad item rejects the batch
    assert hook.verify({}, b"not json").status == 400
    assert hook.verify({}, b'{"value": []}').status == 400
    no_state = {"value": [{"changeType": "created"}]}
    assert not hook.verify({}, json.dumps(no_state).encode()).ok


def test_parse_dedupes_and_skips_lifecycle():
    hook = GraphWebhook("s3cret-state")
    body = json.dumps(NOTIFICATION).encode()
    refs = hook.parse({}, body)
    assert [r.external_id for r in refs] == ["AAMkADhMGAAA="]
    # not stored yet: a redelivered notification must still come through (nothing is lost)
    assert [r.external_id for r in hook.parse({}, body)] == ["AAMkADhMGAAA="]
    hook.mark_seen("AAMkADhMGAAA=")  # called once the message is stored
    assert hook.parse({}, body) == []  # Graph redelivered the same notification
    dup = {"value": NOTIFICATION["value"] * 2 + [{"clientState": "s3cret-state", "lifecycleEvent": "missed"}]}
    assert GraphWebhook("s3cret-state").parse({}, json.dumps(dup).encode())[0].external_id == "AAMkADhMGAAA="
    assert len(GraphWebhook("s3cret-state").parse({}, json.dumps(dup).encode())) == 1


def test_webhook_requires_client_state():
    with pytest.raises(Exception):
        GraphWebhook("")


def test_fetch_message_with_attachments_and_pagination(env):
    mock, client, _, _ = env
    base = "/v1.0/users/quotes@shared.test/messages/AAMkADhMGAAA="
    mock.add("GET", base, httpx.Response(200, json=MESSAGE))
    page1 = {"value": [attachment("a1", "packing.xlsx", "application/vnd.ms-excel", b"xls"),
                       attachment("a2", "logo.png", "image/png", b"png", inline=True),
                       attachment("a3", "fwd.eml", "message/rfc822", kind="#microsoft.graph.itemAttachment")],
             "@odata.nextLink": "https://graph.microsoft.com/v1.0/next-page"}
    page2 = {"value": [attachment("a4", "big.pdf", "application/pdf", with_bytes=False)]}
    mock.add("GET", base + "/attachments", httpx.Response(200, json=page1))
    mock.add("GET", "/next-page", httpx.Response(200, json=page2))
    mock.add("GET", base + "/attachments/a4", httpx.Response(200, json=attachment("a4", "big.pdf", "application/pdf", b"pdf")))
    msg = GraphMailbox(client).fetch(EventReference("microsoft_graph", "AAMkADhMGAAA="))
    assert msg.sender == "pat@customer.test" and msg.sender_name == "Pat Example"
    assert msg.subject == "Spot quote Hamburg to Milan" and msg.body_text.startswith("Please quote")
    assert msg.received_at == datetime(2026, 12, 1, 9, 15, 8, tzinfo=timezone.utc)
    assert [(a.name, a.content) for a in msg.attachments] == [("packing.xlsx", b"xls"), ("big.pdf", b"pdf")]
    assert msg.raw["skipped_attachments"] == ["fwd.eml"]
    first = mock.graph_calls()[0]
    assert first.headers["Prefer"] == 'outlook.body-content-type="text", IdType="ImmutableId"'


def test_fetch_without_attachments_skips_attachment_call(env):
    mock, client, _, _ = env
    mock.add("GET", "/messages/m1", httpx.Response(200, json={**MESSAGE, "id": "m1", "hasAttachments": False}))
    msg = GraphMailbox(client).fetch(EventReference("microsoft_graph", "m1"))
    assert msg.attachments == [] and len(mock.graph_calls()) == 1


def test_send_mail_payload(env):
    mock, client, _, _ = env
    mock.add("POST", "/sendMail", httpx.Response(202))
    res = GraphEmailSender(client).send("pat@customer.test", "Your quote", "Price: 410 EUR")
    assert res.ok
    req = mock.graph_calls()[-1]
    assert req.url.path == "/v1.0/users/quotes@shared.test/sendMail"
    assert json.loads(req.content) == {
        "message": {"subject": "Your quote", "body": {"contentType": "Text", "content": "Price: 410 EUR"},
                    "toRecipients": [{"emailAddress": {"address": "pat@customer.test"}}]},
        "saveToSentItems": True}


def test_reply_payload_and_html(env):
    mock, client, _, _ = env
    mock.add("POST", "/reply", httpx.Response(202))
    GraphEmailSender(client).send("pat@customer.test", "ignored", "text", reply_to_external_id="AAMk=", html="<p>x</p>")
    req = mock.graph_calls()[-1]
    assert req.url.path.endswith("/messages/AAMk=/reply")
    body = json.loads(req.content)
    assert "comment" not in body  # Graph rejects comment together with message.body
    assert body["message"]["body"] == {"contentType": "HTML", "content": "<p>x</p>"}


def test_send_failure_raises(env):
    mock, client, _, _ = env
    mock.add("POST", "/sendMail", httpx.Response(403, json={"error": {"code": "ErrorAccessDenied"}}))
    with pytest.raises(ConnectorError, match="ErrorAccessDenied"):
        GraphEmailSender(client).send("a@b.test", "s", "b")
