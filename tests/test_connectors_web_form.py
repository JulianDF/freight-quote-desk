import base64
import json

from quote_desk.connectors.signing import SIGNATURE_HEADER, TIMESTAMP_HEADER, compute_signature, signed_headers
from quote_desk.connectors.web_form import WebFormReader, WebFormWebhook

SECRET = "form-secret"
NOW = 1_800_000_000


def body(**over):
    p = {"id": "form-77", "name": "Pat Example", "email": "pat@customer.test", "message": "Need a quote",
         "fields": {"origin": "Hamburg", "destination": "Milan", "weight_kg": 1200},
         "submitted_at": "2026-12-01T09:00:00Z",
         "attachments": [{"name": "list.csv", "media_type": "text/csv",
                          "content_base64": base64.b64encode(b"a,b").decode()}], **over}
    return json.dumps(p).encode()


def hook(secret=SECRET):
    return WebFormWebhook(secret, now=lambda: NOW)


def test_valid_signature_and_mapping():
    raw = body()
    headers = signed_headers(SECRET, raw, timestamp=NOW - 10)
    assert hook().verify(headers, raw).ok
    ref = hook().parse(headers, raw)[0]
    assert ref.external_id == "form-77"
    msg = WebFormReader().fetch(ref)
    assert (msg.source, msg.sender, msg.sender_name) == ("web_form", "pat@customer.test", "Pat Example")
    assert msg.subject == "Web form quote request"
    assert "origin: Hamburg" in msg.body_text and msg.body_text.startswith("Need a quote")
    assert msg.attachments[0].content == b"a,b"


def test_header_names_case_insensitive():
    raw = body()
    h = {k.lower(): v for k, v in signed_headers(SECRET, raw, timestamp=NOW).items()}
    assert hook().verify(h, raw).ok


def test_bad_signature_and_tampered_body():
    raw = body()
    h = signed_headers(SECRET, raw, timestamp=NOW)
    assert hook().verify({**h, SIGNATURE_HEADER: "sha256=" + "0" * 64}, raw).status == 401
    assert hook().verify(h, raw + b" ").status == 401
    assert hook().verify(signed_headers("other", raw, timestamp=NOW), raw).status == 401


def test_stale_and_future_timestamp_rejected():
    raw = body()
    for ts in (NOW - 301, NOW + 301):
        res = hook().verify(signed_headers(SECRET, raw, timestamp=ts), raw)
        assert not res.ok and "replay" in res.reason


def test_replayed_timestamp_cannot_be_swapped():
    raw = body()
    old = signed_headers(SECRET, raw, timestamp=NOW - 1000)
    forged = {**old, TIMESTAMP_HEADER: str(NOW)}  # fresh timestamp with an old signature
    assert not hook().verify(forged, raw).ok


def test_missing_secret_rejects_even_correct_looking_request():
    raw = body()
    sig = compute_signature("", str(NOW), raw)
    res = hook("").verify({TIMESTAMP_HEADER: str(NOW), SIGNATURE_HEADER: sig}, raw)
    assert not res.ok and res.status == 503


def test_missing_headers_and_bad_json():
    assert not hook().verify({}, body()).ok
    raw = b"not json"
    assert hook().verify(signed_headers(SECRET, raw, timestamp=NOW), raw).status == 400
