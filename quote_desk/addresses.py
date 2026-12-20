"""Email address checks shared by the rules, the desk and the connectors (no dependencies).

One plain address is local@domain: ASCII, no display name, no list, no whitespace or line breaks, so a
recipient field can never address two people or smuggle headers.
"""
from __future__ import annotations

import re
from email.utils import parseaddr

# One plain address: local@domain, ASCII, no display name, no list, no whitespace or line breaks.
_ADDRESS = re.compile(r"^[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+(?:\.[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+)*"
                      r"@(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)+[A-Za-z]{2,63}$")


def recipient_problem(address: str | None) -> str | None:
    """Why `address` cannot be used as the one recipient of an email; None when it can."""
    a = "" if address is None else str(address)
    if not a.strip():
        return "there is no email address"
    if any(ch in a for ch in ",;<>\"\r\n\t ") or a != a.strip():
        return f"{a!r} is not one plain email address (no lists, names, spaces or line breaks)"
    if len(a) > 254 or len(a.split("@")[0]) > 64:
        return f"{a!r} is too long for an email address"
    if parseaddr(a)[1] != a or not _ADDRESS.match(a):
        return f"{a!r} is not a valid email address"
    return None
