"""Login: one configured user, signed session cookie, CSRF tokens and a login rate limit.

- Credentials are compared in constant time (hmac.compare_digest on both the name and the password).
- The session cookie is signed with QUOTE_DESK_SECRET_KEY (Starlette SessionMiddleware, itsdangerous),
  HttpOnly and SameSite=Lax, Secure outside demo mode unless QUOTE_DESK_COOKIE_SECURE=0.
- Every state-changing request by a logged-in user carries the session's CSRF token in the
  X-CSRF-Token header; the login form carries it in a hidden field.
- Failed logins are limited per client address (MAX_FAILURES_PER_IP) and per pair of client address and
  the name as typed (MAX_FAILURES, case-folded, capped in length); there is no key for a name alone, so
  nobody can lock a name out for other addresses and whether a name exists changes no key. In memory,
  per process. Each attempt is counted before the password is checked (RateLimiter.reserve), so
  concurrent guesses cannot get past the limit; a successful login clears the pair's counter. Memory is
  bounded (MAX_TRACKED_KEYS).
- A session also carries a fingerprint of the password, so changing QUOTE_DESK_ADMIN_PASSWORD (or
  QUOTE_DESK_SECRET_KEY) ends every session. Logout clears the browser's cookie only; a copied cookie
  stays valid until it expires (12 hours) or one of the two changes.
"""
from __future__ import annotations

import hmac
import ipaddress
import secrets
import threading
import time
from collections import OrderedDict, deque
from urllib.parse import urlsplit

from quote_desk.config import DEMO_ADMIN_PASSWORD, DEMO_ADMIN_USER, AppSettings

MAX_FAILURES = 5  # per (client address, name as typed)
MAX_FAILURES_PER_IP = 20  # per client address, over all names (a shared office address is not locked by one typo)
MAX_NAME_KEY = 64  # characters of the typed name kept in a limiter key
WINDOW_SECONDS = 300
SESSION_MAX_AGE = 12 * 3600
MIN_SECRET_KEY_LENGTH = 32
MIN_PASSWORD_LENGTH = 12
MAX_TRACKED_KEYS = 10_000  # rate-limit entries kept in memory; the oldest go first
LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}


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
    elif len(settings.admin_password) < MIN_PASSWORD_LENGTH:
        problems.append(f"QUOTE_DESK_ADMIN_PASSWORD must be at least {MIN_PASSWORD_LENGTH} characters")
    url_problem = public_url_problem(settings.public_url if settings.public_url_set else None)
    if url_problem:
        problems.append(url_problem)
    if problems:
        raise StartupRefused("refusing to start outside demo mode: " + "; ".join(problems)
                             + " (see .env.example)")


def public_url_problem(url: str | None) -> str | None:
    """Why QUOTE_DESK_PUBLIC_URL cannot be used for customer links, or None. Customers open the accept
    link from their email, so it must be set, and https:// (plain http:// only for a local test)."""
    if not url:
        return ("QUOTE_DESK_PUBLIC_URL is not set (the public https:// address of this desk, used in the "
                "accept links of customer emails)")
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
    except ValueError:
        return f"QUOTE_DESK_PUBLIC_URL is not a valid address: {url!r}"
    if parts.scheme not in ("http", "https") or not host:
        return f"QUOTE_DESK_PUBLIC_URL must be an https:// address, not {url!r}"
    if parts.scheme == "http" and not _is_local(host):
        return ("QUOTE_DESK_PUBLIC_URL must use https:// (plain http:// is accepted for localhost only), "
                f"not {url!r}")
    return None


def _is_local(host: str) -> bool:
    if host in LOCAL_HOSTS:
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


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
    """At most `max_failures` attempts per key in `window` seconds (`limits` gives other budgets for keys
    that start with a given prefix).

    reserve() counts the attempt and checks the limit in one step under the lock (check-then-act would
    let concurrent guesses all pass the check before any of them was counted); reset() clears the keys
    after a successful login. Empty entries are dropped and at most `max_keys` entries are kept: past
    that, expired entries go, then the oldest entries."""

    def __init__(self, max_failures: int = MAX_FAILURES, window: float = WINDOW_SECONDS,
                 max_keys: int = MAX_TRACKED_KEYS, clock=time.monotonic, limits: dict[str, int] | None = None):
        self.max, self.window, self.max_keys, self._clock = max_failures, window, max_keys, clock
        self._limits = limits or {}
        self._fail: OrderedDict[str, deque] = OrderedDict()
        self._lock = threading.Lock()

    def _prune(self, key: str, now: float) -> deque | None:
        q = self._fail.get(key)
        if q is None:
            return None
        while q and now - q[0] > self.window:
            q.popleft()
        if not q:
            del self._fail[key]
            return None
        return q

    def _limit(self, key: str) -> int:
        return next((n for prefix, n in self._limits.items() if key.startswith(prefix)), self.max)

    def _wait(self, keys, now: float) -> float:
        waits = []
        for k in keys:
            q = self._prune(k, now)
            if q and len(q) >= self._limit(k):
                waits.append(self.window - (now - q[0]))
        return max(waits, default=0)

    def blocked(self, *keys: str) -> float:
        """Seconds to wait, 0 when allowed. Does not count an attempt."""
        now = self._clock()
        with self._lock:
            return self._wait(keys, now)

    def reserve(self, *keys: str) -> float:
        """Count one attempt against every key, unless one of them is already at the limit: then nothing
        is counted and the seconds to wait are returned. 0 means the attempt may go ahead."""
        now = self._clock()
        with self._lock:
            wait = self._wait(keys, now)
            if wait:
                return wait
            for k in keys:
                self._fail.setdefault(k, deque()).append(now)
                self._fail.move_to_end(k)
            self._evict(now)
            return 0

    def failure(self, *keys: str) -> None:
        """Count a failed attempt without the limit check (reserve() already counts)."""
        now = self._clock()
        with self._lock:
            for k in keys:
                self._prune(k, now)
                self._fail.setdefault(k, deque()).append(now)
                self._fail.move_to_end(k)
            self._evict(now)

    def forgive(self, *keys: str) -> None:
        """Take back the latest counted attempt of each key: a successful login does not use up the
        address budget, so people behind one shared address are not shut out by signing in."""
        with self._lock:
            for k in keys:
                q = self._fail.get(k)
                if q:
                    q.pop()
                    if not q:
                        del self._fail[k]

    def reset(self, *keys: str) -> None:
        with self._lock:
            for k in keys:
                self._fail.pop(k, None)

    def __len__(self) -> int:
        return len(self._fail)

    def _evict(self, now: float) -> None:
        if len(self._fail) <= self.max_keys:
            return
        for k in list(self._fail):  # expired entries first
            self._prune(k, now)
        while len(self._fail) > self.max_keys:
            del self._fail[next(iter(self._fail))]  # least recently used


def login_keys(ip: str, username: str) -> tuple[str, str]:
    """Limiter keys of a login attempt: the client address, and the address with the name as typed
    (stripped, case-folded, length-capped). Nothing depends on whether the name is an account."""
    return f"ip:{ip}", f"pair:{ip}|{username.strip().casefold()[:MAX_NAME_KEY]}"


def new_csrf() -> str:
    return secrets.token_urlsafe(32)


def csrf_ok(session: dict, token: str | None) -> bool:
    expected = session.get("csrf")
    return bool(expected and token) and hmac.compare_digest(str(expected), str(token))
