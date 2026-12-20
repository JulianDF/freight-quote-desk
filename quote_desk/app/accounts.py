"""User accounts: password hashing, the account rules and the management operations.

The admin from the environment (QUOTE_DESK_ADMIN_USER / QUOTE_DESK_ADMIN_PASSWORD) is the bootstrap account
and is never stored in the `users` table. The admin adds the other accounts, each with the role `senior` or
`rep`. Passwords are hashed with scrypt from the standard library (random salt; the parameters are stored
with the hash). Each account has a token version that the session cookie carries: a password reset or a
deactivation raises it, so that user's sessions end at once.

Roles (what each may do is enforced on the server, see security.py and workflow.py):
  admin   the environment admin: everything, plus users, branding and rate sheets
  senior  works the queue and gives senior approval
  rep     works the queue; can send a quote for senior approval but cannot give it
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import re
import secrets
from dataclasses import dataclass

from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .db import AuditEntry, User, iso_now

SCRYPT_N, SCRYPT_R, SCRYPT_P, SCRYPT_DKLEN = 2**14, 8, 1, 32
SCRYPT_MAXMEM = 64 * 1024 * 1024
MIN_PASSWORD = 12
MAX_PASSWORD = 256
ROLE_ADMIN, ROLE_SENIOR, ROLE_REP = "admin", "senior", "rep"
STORED_ROLES = (ROLE_SENIOR, ROLE_REP)
SENIOR_CAPABLE = (ROLE_ADMIN, ROLE_SENIOR)
USERNAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._@-]{2,63}$")
# names the audit log and the decision log use for non-person actors
RESERVED_NAMES = {"system", "customer"}


class AccountError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.message, self.status = message, status


@dataclass(frozen=True)
class Principal:
    """Who is acting: the signed-in account of a request."""
    username: str
    role: str
    user_id: int | None = None  # None for the environment admin

    @property
    def is_admin(self) -> bool:
        return self.role == ROLE_ADMIN

    @property
    def can_senior_approve(self) -> bool:
        return self.role in SENIOR_CAPABLE


# --- hashing -----------------------------------------------------------------------------------------

def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=SCRYPT_N, r=SCRYPT_R, p=SCRYPT_P,
                            dklen=SCRYPT_DKLEN, maxmem=SCRYPT_MAXMEM)
    return f"scrypt${SCRYPT_N}${SCRYPT_R}${SCRYPT_P}${_b64(salt)}${_b64(digest)}"


def verify_password(password: str, stored: str) -> bool:
    try:
        algo, n, r, p, salt, expected = stored.split("$")
        n_i, r_i, p_i = int(n), int(r), int(p)
        salt_b, expected_b = _unb64(salt), _unb64(expected)
    except (ValueError, TypeError):
        return False
    if algo != "scrypt" or not (2 <= n_i <= 2**20 and 1 <= r_i <= 32 and 1 <= p_i <= 16):
        return False
    try:
        digest = hashlib.scrypt(password.encode("utf-8"), salt=salt_b, n=n_i, r=r_i, p=p_i,
                                dklen=len(expected_b), maxmem=SCRYPT_MAXMEM)
    except ValueError:
        return False
    return hmac.compare_digest(digest, expected_b)


_DUMMY: str | None = None


def burn_time(password: str) -> None:
    """Spend about as long as a real check, so an unknown user name is not answered faster."""
    global _DUMMY
    if _DUMMY is None:
        _DUMMY = hash_password(secrets.token_urlsafe(16))
    verify_password(password, _DUMMY)


# --- rules -------------------------------------------------------------------------------------------

def check_password(password: object) -> str:
    if not isinstance(password, str):
        raise AccountError("The password must be text.")
    if len(password) < MIN_PASSWORD:
        raise AccountError(f"Use a password of at least {MIN_PASSWORD} characters.", 422)
    if len(password) > MAX_PASSWORD:
        raise AccountError(f"Use a password of at most {MAX_PASSWORD} characters.", 422)
    if not password.strip():
        raise AccountError("The password cannot be only spaces.", 422)
    return password


def check_role(role: object) -> str:
    if role not in STORED_ROLES:
        raise AccountError("The role must be senior or rep. The admin account comes from the environment.", 422)
    return role


def check_username(username: object, admin_user: str) -> str:
    if not isinstance(username, str):
        raise AccountError("The user name must be text.")
    name = username.strip()
    if not USERNAME_RE.match(name):
        raise AccountError("Use 3 to 64 characters for the user name: letters, digits, dot, dash, underscore "
                           "or @, starting with a letter or digit.", 422)
    if name.casefold() == admin_user.strip().casefold() or name.casefold() in RESERVED_NAMES:
        raise AccountError("That user name is reserved.", 409)
    return name


# --- queries and management -------------------------------------------------------------------------

def find_by_name(s: Session, username: str) -> User | None:
    return s.scalar(select(User).where(User.username_key == username.strip().casefold()))


def list_users(s: Session) -> list[dict]:
    return [u.public() for u in s.scalars(select(User).order_by(User.username_key))]


def other_senior_capable(s: Session, user: str, admin_user: str | None) -> bool:
    """Is there an active senior-capable account other than `user`? The admin counts. `admin_user` None
    means the admin's name is not known here (the acting admin is then the only one)."""
    if admin_user is not None and admin_user.casefold() != user.casefold():
        return True
    return bool(s.scalar(select(func.count()).select_from(User).where(
        User.role == ROLE_SENIOR, User.active.is_(True), User.username_key != user.casefold())))


def _audit(s: Session, actor: str, action: str, **detail) -> None:
    s.add(AuditEntry(actor=actor, action=action, detail=detail))


class Accounts:
    def __init__(self, sessions, admin_user: str):
        self.sessions, self.admin_user = sessions, admin_user

    @staticmethod
    def _get(s: Session, user_id: int) -> User:
        row = s.get(User, user_id)
        if row is None:
            raise AccountError("Account not found.", 404)
        return row

    def list(self) -> list[dict]:
        with self.sessions() as s:
            return list_users(s)

    def create(self, actor: str, username: object, password: object, role: object) -> dict:
        name = check_username(username, self.admin_user)
        check_password(password)
        check_role(role)
        pw_hash = hash_password(password)
        with self.sessions() as s:
            if find_by_name(s, name) is not None:
                raise AccountError("That user name is already taken.", 409)
            # a random starting token version: where the database reuses a deleted row's id, a cookie of a
            # deleted account cannot match a new account of the same name
            row = User(username=name, username_key=name.casefold(), password_hash=pw_hash, role=role, active=True,
                       token_version=secrets.randbelow(2**30) + 1)
            s.add(row)
            _audit(s, actor, "user_created", username=name, role=role)
            try:
                s.commit()
            except IntegrityError:  # another request took the name between the check and the insert
                s.rollback()
                raise AccountError("That user name is already taken.", 409) from None
            return row.public()

    def set_role(self, actor: str, user_id: int, role: object) -> dict:
        check_role(role)
        with self.sessions() as s:
            row = self._get(s, user_id)
            old, row.role, row.updated_at = row.role, role, iso_now()
            _audit(s, actor, "user_role_changed", username=row.username, old=old, new=role)
            s.commit()
            return row.public()

    def reset_password(self, actor: str, user_id: int, password: object) -> dict:
        check_password(password)
        pw_hash = hash_password(password)
        with self.sessions() as s:
            row = self._get(s, user_id)
            row.password_hash, row.updated_at = pw_hash, iso_now()
            row.token_version += 1  # ends this user's sessions
            _audit(s, actor, "user_password_reset", username=row.username)
            s.commit()
            return row.public()

    def set_active(self, actor: str, user_id: int, active: object) -> dict:
        if not isinstance(active, bool):
            raise AccountError("`active` must be true or false.", 422)
        with self.sessions() as s:
            row = self._get(s, user_id)
            if row.active != active:
                row.active, row.updated_at = active, iso_now()
                row.token_version += 1  # a deactivated user's sessions end; a reactivated one signs in again
                _audit(s, actor, "user_reactivated" if active else "user_deactivated", username=row.username)
            s.commit()
            return row.public()

    def delete(self, actor: str, user_id: int) -> None:
        with self.sessions() as s:
            row = self._get(s, user_id)
            _audit(s, actor, "user_deleted", username=row.username, role=row.role)
            s.execute(delete(User).where(User.id == row.id))
            s.commit()
