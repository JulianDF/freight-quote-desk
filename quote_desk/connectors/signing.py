"""HMAC-SHA256 signing shared by the web form input and the generic TMS webhook output.

Scheme: signature = hex(HMAC_SHA256(secret, f"{timestamp}.{raw_body}")), sent as
`X-Signature-256: sha256=<hex>` together with `X-Timestamp: <unix seconds>`. Binding the timestamp
into the signed string is what makes the replay window meaningful.
"""
from __future__ import annotations

import hashlib
import hmac
import time
from collections.abc import Mapping

from .base import get_header

SIGNATURE_HEADER = "X-Signature-256"
TIMESTAMP_HEADER = "X-Timestamp"
IDEMPOTENCY_HEADER = "Idempotency-Key"
DEFAULT_REPLAY_WINDOW_SECONDS = 300


def compute_signature(secret: str, timestamp: str, raw_body: bytes) -> str:
    mac = hmac.new(secret.encode("utf-8"), timestamp.encode("ascii") + b"." + raw_body, hashlib.sha256)
    return "sha256=" + mac.hexdigest()


def signed_headers(secret: str, raw_body: bytes, *, timestamp: int | None = None) -> dict[str, str]:
    ts = str(int(time.time()) if timestamp is None else timestamp)
    return {TIMESTAMP_HEADER: ts, SIGNATURE_HEADER: compute_signature(secret, ts, raw_body)}


def check_headers(headers: Mapping[str, str], *, window_seconds: int = DEFAULT_REPLAY_WINDOW_SECONDS,
                  now: float | None = None) -> tuple[bool, str]:
    """Cheap check of the signature headers alone (present, well-formed, inside the replay window),
    so a request can be refused before its body is read. Does not verify the signature."""
    ts = get_header(headers, TIMESTAMP_HEADER)
    sig = get_header(headers, SIGNATURE_HEADER)
    if not ts or not sig:
        return False, "missing signature or timestamp header"
    sig = sig.strip()
    if not (ts.isascii() and ts.isdigit() and len(ts) <= 12):
        return False, "invalid timestamp"
    if not (sig.isascii() and len(sig) == 7 + 64 and sig[:7].lower() == "sha256="
            and all(c in "0123456789abcdefABCDEF" for c in sig[7:])):
        return False, "invalid signature format"
    current = time.time() if now is None else now
    if abs(current - int(ts)) > window_seconds:
        return False, "timestamp outside the replay window"
    return True, ""


def check_signature(secret: str, headers: Mapping[str, str], raw_body: bytes, *,
                    window_seconds: int = DEFAULT_REPLAY_WINDOW_SECONDS,
                    now: float | None = None) -> tuple[bool, str]:
    """Return (ok, reason). Never accepts when the secret is empty."""
    if not secret:
        return False, "webhook secret is not configured"
    ok, reason = check_headers(headers, window_seconds=window_seconds, now=now)
    if not ok:
        return False, reason
    ts = get_header(headers, TIMESTAMP_HEADER)
    sig = get_header(headers, SIGNATURE_HEADER).strip()
    expected = compute_signature(secret, ts, raw_body)
    if not hmac.compare_digest(expected.encode("ascii"), ("sha256=" + sig[7:].lower()).encode("ascii")):
        return False, "signature mismatch"
    return True, ""
