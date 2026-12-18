"""Login: one configured user, signed session cookie, CSRF tokens and a login rate limit.

- Credentials are compared in constant time (hmac.compare_digest on both the name and the password).
- The session cookie is signed with QUOTE_DESK_SECRET_KEY (Starlette SessionMiddleware, itsdangerous),
  HttpOnly and SameSite=Lax, Secure outside demo mode unless QUOTE_DESK_COOKIE_SECURE=0.
- Every state-changing request by a logged-in user carries the session's CSRF token in the
  X-CSRF-Token header; the login form carries it in a hidden field.
- Failed logins are limited per client address and per user name (in memory, per process).
- A session also carries a fingerprint of the password, so changing QUOTE_DESK_ADMIN_PASSWORD (or
  QUOTE_DESK_SECRET_KEY) ends every session. Logout clears the browser's cookie only; a copied cookie
  stays valid until it expires (12 hours) or one of the two changes.
"""
from __future__ import annotations

import hmac
import secrets
import threading
import time
from collections import defaultdict, deque

from quote_desk.config import DEMO_ADMIN_PASSWORD, DEMO_ADMIN_USER, AppSettings

MAX_FAILURES = 5
WINDOW_SECONDS = 300
SESSION_MAX_AGE = 12 * 3600
MIN_SECRET_KEY_LENGTH = 32


class StartupRefused(RuntimeError):
    """The configuration is not safe to run with outside demo mode."""


def check_startup(settings: AppSettings) -> None:
    if settings.demo:
        return
    problems = []
    if not settings.secret_key:
        problems.append("QUOTE_DESK_SECRET_KEY is not set")
    elif len(settings.secret_key) < MIN_SECRET_KEY_LENGTH:
        problems.append(f"QUOTE_DESK_SECRET_KEY must be at least {MIN_SECRET_KEY_LENGTH} characters "
                        "(for example: python -c \"import secrets; print(secrets.token_urlsafe(48))\")")
    if not settings.admin_password:
        problems.append("QUOTE_DESK_ADMIN_PASSWORD is not set")
    elif settings.admin_password == DEMO_ADMIN_PASSWORD:
        problems.append('QUOTE_DESK_ADMIN_PASSWORD must not be "admin" outside demo mode')
    if problems:
        raise StartupRefused("refusing to start outside demo mode: " + "; ".join(problems)
                             + " (see .env.example)")


class Credentials:
    def __init__(self, settings: AppSettings):
        self.user = settings.admin_user
        self.password = settings.admin_password or (DEMO_ADMIN_PASSWORD if settings.demo else None)
        # the demo default is shown on the login screen only while it is actually in use
        self.show_demo_default = settings.demo and self.user == DEMO_ADMIN_USER and self.password == DEMO_ADMIN_PASSWORD

    def check(self, user: str, password: str) -> bool:
        if not self.password:
            return False
        ok_user = hmac.compare_digest(user.encode("utf-8"), self.user.encode("utf-8"))
        ok_pass = hmac.compare_digest(password.encode("utf-8"), self.password.encode("utf-8"))
        return ok_user and ok_pass


class RateLimiter:
    def __init__(self, max_failures: int = MAX_FAILURES, window: float = WINDOW_SECONDS):
        self.max, self.window = max_failures, window
        self._fail: dict[str, deque] = defaultdict(deque)
        self._lock = threading.Lock()

    def _prune(self, key: str, now: float) -> deque:
        q = self._fail[key]
        while q and now - q[0] > self.window:
            q.popleft()
        return q

    def blocked(self, *keys: str) -> float:
        """Seconds to wait, 0 when allowed."""
        now = time.monotonic()
        with self._lock:
            waits = [self.window - (now - q[0]) for q in (self._prune(k, now) for k in keys) if len(q) >= self.max]
        return max(waits, default=0)

    def failure(self, *keys: str) -> None:
        now = time.monotonic()
        with self._lock:
            for k in keys:
                self._prune(k, now).append(now)

    def reset(self, *keys: str) -> None:
        with self._lock:
            for k in keys:
                self._fail.pop(k, None)


def new_csrf() -> str:
    return secrets.token_urlsafe(32)


def csrf_ok(session: dict, token: str | None) -> bool:
    expected = session.get("csrf")
    return bool(expected and token) and hmac.compare_digest(str(expected), str(token))
