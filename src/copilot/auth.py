"""Staff sign-in: the demo's built-in identity store and signed tokens.

Passwords are hashed with scrypt (standard library). A token is an HS256 JWT carrying the
staff id, email and roles, valid for `jwt_ttl_minutes`. Roles are re-read from the database
on every request, so removing a role or deactivating someone takes effect at once.

Production replaces this module's sign-in with Keycloak (OIDC); the role checks stay.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import secrets
import time
from collections import deque
from datetime import UTC, datetime, timedelta
from typing import Literal

import jwt
from pydantic import BaseModel

log = logging.getLogger(__name__)

Role = Literal["agent", "support_lead", "billing_approver", "account_manager", "incident_manager",
               "security", "manager"]
ROLES: tuple[str, ...] = Role.__args__  # type: ignore[attr-defined]

_SCRYPT = {"n": 2**14, "r": 8, "p": 1}
ISSUER = "support-copilot"


class Staff(BaseModel):
    id: int
    email: str
    name: str
    roles: list[str]


class AuthError(Exception):
    pass


def hash_password(password: str) -> str:
    if len(password) < 8:
        raise ValueError("passwords need at least 8 characters")
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, dklen=32, **_SCRYPT)
    return "scrypt${n}${r}${p}${salt}${hash}".format(
        **_SCRYPT, salt=base64.b64encode(salt).decode(), hash=base64.b64encode(digest).decode())


def verify_password(password: str, stored: str) -> bool:
    try:
        scheme, n, r, p, salt, digest = stored.split("$")
    except ValueError:
        return False
    if scheme != "scrypt":
        return False
    candidate = hashlib.scrypt(password.encode(), salt=base64.b64decode(salt), dklen=32,
                               n=int(n), r=int(r), p=int(p))
    return hmac.compare_digest(candidate, base64.b64decode(digest))


# A fixed hash to check against when the email is unknown, so a wrong email and a wrong
# password take the same time.
_DUMMY_HASH = hash_password(secrets.token_urlsafe(16))


class TokenSigner:
    def __init__(self, secret: str | None, ttl_minutes: int) -> None:
        if not secret:
            log.warning("JWT_SECRET is not set: using a random secret; tokens end when the API restarts")
            secret = secrets.token_urlsafe(48)
        elif len(secret) < 32:
            raise ValueError("JWT_SECRET must be at least 32 characters")
        self._secret = secret
        self.ttl = timedelta(minutes=ttl_minutes)

    def issue(self, staff: Staff) -> tuple[str, datetime]:
        now = datetime.now(UTC)
        expires = now + self.ttl
        token = jwt.encode({"sub": str(staff.id), "email": staff.email, "roles": staff.roles,
                            "iss": ISSUER, "iat": now, "exp": expires}, self._secret, algorithm="HS256")
        return token, expires

    def chat_token(self, session_id: str) -> str:
        """The key a chat widget reads its session's replies with: issued at intake to the
        browser that opened the session, never stored."""
        return hmac.new(self._secret.encode(), f"chat:{session_id}".encode(), hashlib.sha256).hexdigest()

    def verify_chat(self, session_id: str, token: str) -> bool:
        return hmac.compare_digest(self.chat_token(session_id), token or "")

    def verify(self, token: str) -> int:
        try:
            claims = jwt.decode(token, self._secret, algorithms=["HS256"], issuer=ISSUER,
                                options={"require": ["sub", "exp", "iat", "iss"]})
        except jwt.PyJWTError as exc:
            raise AuthError(f"invalid token: {exc}") from exc
        return int(claims["sub"])


async def authenticate(conn, email: str, password: str) -> Staff | None:
    cur = await conn.execute(
        "SELECT id, email, name, roles, password_hash FROM support.staff "
        "WHERE lower(email) = lower(%s) AND active", [email])
    row = await cur.fetchone()
    if row is None:
        verify_password(password, _DUMMY_HASH)
        return None
    if not verify_password(password, row["password_hash"]):
        return None
    return Staff(id=row["id"], email=row["email"], name=row["name"], roles=row["roles"])


async def load_staff(conn, staff_id: int) -> Staff | None:
    cur = await conn.execute("SELECT id, email, name, roles FROM support.staff WHERE id = %s AND active",
                             [staff_id])
    row = await cur.fetchone()
    return Staff(**row) if row else None


def add_staff_sync(conn, *, email: str, name: str, roles: list[str], password: str) -> int:
    """Create or update a staff member (used by the CLI with the owner connection)."""
    unknown = set(roles) - set(ROLES)
    if unknown or not roles:
        raise ValueError(f"unknown roles {sorted(unknown)}; choose from {', '.join(ROLES)}")
    cur = conn.execute(
        "INSERT INTO support.staff (email, name, roles, password_hash) VALUES (%s, %s, %s, %s) "
        "ON CONFLICT (lower(email)) DO UPDATE SET name = EXCLUDED.name, roles = EXCLUDED.roles, "
        "password_hash = EXCLUDED.password_hash, active = true RETURNING id",
        [email, name, roles, hash_password(password)])
    row = cur.fetchone()
    return row["id"] if isinstance(row, dict) else row[0]


DEMO_STAFF = [
    ("ana.agent@copilot.example", "Ana Agent", ["agent"]),
    ("lee.lead@copilot.example", "Lee Lead", ["agent", "support_lead"]),
    ("bianca.billing@copilot.example", "Bianca Billing", ["agent", "billing_approver"]),
    ("bo.billing@copilot.example", "Bo Billing", ["agent", "billing_approver"]),
    ("ari.accounts@copilot.example", "Ari Accounts", ["account_manager"]),
    ("ines.incidents@copilot.example", "Ines Incidents", ["agent", "incident_manager"]),
    ("sam.security@copilot.example", "Sam Security", ["agent", "security"]),
    ("max.manager@copilot.example", "Max Manager", ["manager", "support_lead"]),
]


class SignInThrottle:
    """Failed sign-ins, counted per email and per client address over a sliding window.

    Past `max_failures` in `window_seconds` for either key, sign-in is refused (even with the
    right password) until the oldest failure leaves the window, so guessing a password is slow
    and spraying one password across many accounts is too. In memory, per API process: with
    several API replicas each counts on its own, which still caps guessing per replica.
    """

    def __init__(self, max_failures: int = 10, window_seconds: int = 900, clock=time.monotonic):
        self.max_failures = max_failures
        self.window = window_seconds
        self.clock = clock
        self._failures: dict[str, deque[float]] = {}

    def _recent(self, key: str) -> deque[float]:
        q = self._failures.get(key)
        if q is None:
            return deque()
        cutoff = self.clock() - self.window
        while q and q[0] <= cutoff:
            q.popleft()
        if not q:
            del self._failures[key]
        return q

    @staticmethod
    def keys(email: str, client: str | None) -> list[str]:
        keys = [f"email:{email.strip().lower()}"]
        if client:
            keys.append(f"client:{client}")
        return keys

    def retry_after(self, email: str, client: str | None) -> int:
        """Seconds until a sign-in for this email from this client is allowed; 0 if it is now."""
        wait = 0.0
        for key in self.keys(email, client):
            q = self._recent(key)
            if len(q) >= self.max_failures:
                wait = max(wait, q[len(q) - self.max_failures] + self.window - self.clock())
        return max(0, int(wait + 0.999))

    def failed(self, email: str, client: str | None) -> None:
        now = self.clock()
        for key in self.keys(email, client):
            self._recent(key)
            self._failures.setdefault(key, deque()).append(now)
        if len(self._failures) > 100_000:      # a flood of made-up emails: forget the oldest
            for key in list(self._failures)[:50_000]:
                del self._failures[key]

    def succeeded(self, email: str) -> None:
        self._failures.pop(self.keys(email, None)[0], None)
