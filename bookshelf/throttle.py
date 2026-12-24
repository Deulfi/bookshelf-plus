"""Slows down repeated wrong passwords.

Every wrong password for an existing account costs a bcrypt check, so a few parallel guessers
could keep the server busy. After ``LIMIT`` failures within ``WINDOW`` seconds for one
(address, username) pair, further attempts from that pair are refused without any bcrypt work
until the oldest failure is ``WINDOW`` old. Keyed by address as well, so someone guessing from
elsewhere can't lock the real user out of their devices. In memory, per process.
"""

from __future__ import annotations

import threading
import time
from collections import deque

LIMIT = 5
WINDOW = 600  # seconds
_MAX_KEYS = 10_000


def _key(address: str, username: str) -> tuple[str, str]:
    # No account has a longer name; keeping megabytes per failed login would fill the memory.
    return address, username.strip().casefold()[:64]


class LoginThrottle:
    def __init__(self, limit: int = LIMIT, window: float = WINDOW) -> None:
        self.limit = limit
        self.window = window
        self._failures: dict[tuple[str, str], deque[float]] = {}
        self._lock = threading.Lock()

    def retry_after(self, address: str, username: str) -> int:
        """Seconds until another attempt is allowed; 0 if one is allowed now."""
        key = _key(address, username)
        now = time.monotonic()
        with self._lock:
            failures = self._failures.get(key)
            if failures is None:
                return 0
            while failures and now - failures[0] >= self.window:
                failures.popleft()
            if not failures:
                del self._failures[key]
                return 0
            if len(failures) < self.limit:
                return 0
            return max(1, int(self.window - (now - failures[0])) + 1)

    def failed(self, address: str, username: str) -> None:
        key = _key(address, username)
        with self._lock:
            if len(self._failures) >= _MAX_KEYS and key not in self._failures:
                self._failures.clear()  # a flood of distinct names: forget rather than grow
            self._failures.setdefault(key, deque()).append(time.monotonic())

    def succeeded(self, address: str, username: str) -> None:
        with self._lock:
            self._failures.pop(_key(address, username), None)
