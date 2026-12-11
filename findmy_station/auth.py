"""Web page login: password hashing, sessions and a simple lockout.

The password is stored only as a salted PBKDF2-SHA256 hash.  Sessions live in
memory, so restarting the station signs everyone out.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import secrets
import threading
import time
from dataclasses import dataclass

ITERATIONS = 240_000
MIN_PASSWORD = 8
SESSION_IDLE = 7 * 86400      # signed out after a week without a visit
SESSION_MAX = 30 * 86400      # and after 30 days in any case
COOKIE = "findmy_session"


def hash_password(password: str) -> str:
    if len(password) < MIN_PASSWORD:
        raise ValueError(f"use at least {MIN_PASSWORD} characters")
    salt = os.urandom(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, ITERATIONS)
    return f"pbkdf2_sha256${ITERATIONS}${salt.hex()}${digest.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        algo, iters, salt, digest = stored.split("$")
        if algo != "pbkdf2_sha256":
            return False
        got = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), int(iters))
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(got.hex(), digest)


@dataclass
class Session:
    user: str
    csrf: str
    created: float
    seen: float


class Sessions:
    def __init__(self):
        self._s: dict[str, Session] = {}
        self._lock = threading.Lock()

    def create(self, user: str) -> tuple[str, Session]:
        token = secrets.token_urlsafe(32)
        now = time.time()
        s = Session(user, secrets.token_urlsafe(24), now, now)
        with self._lock:
            self._s[token] = s
        return token, s

    def get(self, token: str | None) -> Session | None:
        if not token:
            return None
        now = time.time()
        with self._lock:
            s = self._s.get(token)
            if s is None:
                return None
            if now - s.seen > SESSION_IDLE or now - s.created > SESSION_MAX:
                del self._s[token]
                return None
            s.seen = now
            return s

    def drop(self, token: str | None) -> None:
        with self._lock:
            self._s.pop(token or "", None)

    def drop_all(self) -> None:
        with self._lock:
            self._s.clear()


class Throttle:
    """Lock an address out for a while after repeated wrong passwords."""

    def __init__(self, tries: int = 5, window: float = 600, lockout: float = 600):
        self.tries, self.window, self.lockout = tries, window, lockout
        self._fails: dict[str, list[float]] = {}
        self._until: dict[str, float] = {}
        self._lock = threading.Lock()

    def blocked(self, who: str) -> float:
        """Seconds left in a lockout, or 0."""
        with self._lock:
            return max(0.0, self._until.get(who, 0) - time.time())

    def fail(self, who: str) -> None:
        now = time.time()
        with self._lock:
            fails = [t for t in self._fails.get(who, []) if now - t < self.window] + [now]
            self._fails[who] = fails
            if len(fails) >= self.tries:
                self._until[who] = now + self.lockout
                self._fails[who] = []

    def ok(self, who: str) -> None:
        with self._lock:
            self._fails.pop(who, None)
