"""The web page's password, sessions, and limits on guessing. Virgil's login works the same way.

Anyone who can open the page can see what Headhunter is doing; changing anything needs the
password, and so does netaudio's web UI. The password is stored as a scrypt hash, set with
`headhunter password`. Logging in gives a session cookie that's only sent over HTTPS, can't be read
by scripts, and is only sent by pages on the same site. A session ends when the password changes.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import time
from collections import deque
from collections.abc import Callable

MIN_PASSWORD = 12
SESSION_LIFETIME = 12 * 3600
COOKIE = "headhunter_session"
HEADER = "X-Headhunter-Request"  # Only Headhunter's page sends it; another site's page can't
# At most this many wrong passwords per address, per window
ATTEMPTS = 5
ATTEMPT_WINDOW = 60.0

# scrypt's N, r and p: OWASP's recommended setting needing the least memory (32 MiB)
SCRYPT = (2**15, 8, 3)
_LENGTH = 32
_MAX_MEMORY = 256 * 1024 * 1024  # Python's default is just under what SCRYPT needs


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


def hash_password(password: str) -> str:
    n, r, p = SCRYPT
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=n, r=r, p=p, maxmem=_MAX_MEMORY, dklen=_LENGTH)
    return f"scrypt${n}${r}${p}${_b64(salt)}${_b64(digest)}"


def check_password(password: str, stored: str | None) -> bool:
    if not stored:
        return False
    try:
        scheme, n, r, p, salt, digest = stored.split("$")
        if scheme != "scrypt":
            return False
        expected = base64.b64decode(digest)
        actual = hashlib.scrypt(password.encode(), salt=base64.b64decode(salt), n=int(n), r=int(r), p=int(p),
                                maxmem=_MAX_MEMORY, dklen=len(expected))
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(actual, expected)


class Sessions:
    """Logged-in browsers. Each session belongs to the password it logged in with."""

    def __init__(self, clock: Callable[[], float] = time.monotonic):
        self._clock = clock
        self._sessions: dict[str, tuple[float, str]] = {}  # Token -> expiry, password hash

    def create(self, password_hash: str) -> str:
        self._tidy()
        token = secrets.token_urlsafe(32)
        self._sessions[token] = (self._clock() + SESSION_LIFETIME, password_hash)
        return token

    def valid(self, token: str | None, password_hash: str | None) -> bool:
        if not token or not password_hash or token not in self._sessions:
            return False
        expires, logged_in_with = self._sessions[token]
        if expires <= self._clock() or not hmac.compare_digest(logged_in_with, password_hash):
            del self._sessions[token]
            return False
        return True

    def end(self, token: str | None) -> None:
        if token:
            self._sessions.pop(token, None)

    def _tidy(self) -> None:
        now = self._clock()
        for token in [t for t, (expires, _) in self._sessions.items() if expires <= now]:
            del self._sessions[token]


class Attempts:
    """Wrong passwords per address, to slow down guessing."""

    def __init__(self, clock: Callable[[], float] = time.monotonic):
        self._clock = clock
        self._failures: dict[str, deque[float]] = {}

    def _recent(self, address: str) -> deque[float]:
        failures = self._failures.setdefault(address, deque())
        cutoff = self._clock() - ATTEMPT_WINDOW
        while failures and failures[0] < cutoff:
            failures.popleft()
        return failures

    def _prune(self) -> None:
        """Forget addresses with no recent wrong passwords: the table can't grow with every address that tries."""
        cutoff = self._clock() - ATTEMPT_WINDOW
        for address in [a for a, failures in self._failures.items() if not failures or failures[-1] < cutoff]:
            del self._failures[address]

    def blocked(self, address: str) -> bool:
        self._prune()
        return len(self._recent(address)) >= ATTEMPTS

    def failed(self, address: str) -> None:
        self._recent(address).append(self._clock())

    def succeeded(self, address: str) -> None:
        self._failures.pop(address, None)
