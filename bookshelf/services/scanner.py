"""Library-folder scanning: on startup, on demand (button) and optionally on a timer.

Without ``BOOKSHELF_INGEST_DIR`` every user has a folder of their own (``books/<user id>/``) and
a scan covers one user (the library page button) or all of them (startup, timer). With the shared
ingest folder, new files go to the first administrator, as before.
"""

from __future__ import annotations

import json
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from ..db import utcnow
from ..models import User
from ..storage import Storage
from . import library as library_service
from . import naming

# Choices offered in the settings page (minutes; 0 = only on startup and on demand).
INTERVAL_CHOICES = ((0, "Off"), (15, "Every 15 minutes"), (60, "Every hour"), (1440, "Every day"))
_TICK_SECONDS = 30
# The scan at startup waits this long: the request that a container was started for (a sync)
# goes first.
START_DELAY = 10


@dataclass
class ScanResult:
    finished_at: datetime
    imported: int = 0
    removed: int = 0
    error: str | None = None


class LibraryScanner:
    def __init__(self, session_factory: sessionmaker, storage: Storage, state_file: Path) -> None:
        self._session_factory = session_factory
        self._storage = storage
        self._state_file = state_file
        # Held by scans, and by bulk renames (``renaming.Renamer``), which must not overlap.
        self.lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._started_at = 0.0
        self.last_result: ScanResult | None = None
        self._results: dict[int | None, ScanResult] = {}  # per user, None: all folders
        storage.extra_ignore = tuple(p.casefold() for p in self.ignore_patterns)
        storage.naming_pattern = self.naming_pattern

    @property
    def shared(self) -> bool:
        """True when all users share one library folder (``BOOKSHELF_INGEST_DIR``)."""
        return self._storage.ingest_dir is not None

    @property
    def running(self) -> bool:
        return self.lock.locked()

    def _state(self) -> dict:
        try:
            state = json.loads(self._state_file.read_text())
        except (OSError, ValueError):
            return {}
        return state if isinstance(state, dict) else {}

    def _save_state(self, **changes: object) -> None:
        """Merge ``changes`` into the state file. Settings requests run in parallel threads, so
        this is serialized, and the file is replaced as a whole: a crash never leaves half of it."""
        with self._state_lock:
            temp = self._state_file.with_name(self._state_file.name + ".tmp")
            temp.write_text(json.dumps({**self._state(), **changes}))
            temp.replace(self._state_file)

    @property
    def interval_minutes(self) -> int:
        try:
            value = int(self._state().get("interval_minutes", 0))
        except (TypeError, ValueError):
            return 0
        return value if value in dict(INTERVAL_CHOICES) else 0

    def set_interval(self, minutes: int) -> None:
        if minutes not in dict(INTERVAL_CHOICES):
            raise ValueError("Unsupported scan interval.")
        self._save_state(interval_minutes=minutes)

    @property
    def env_ignore_patterns(self) -> tuple[str, ...]:
        """Patterns from BOOKSHELF_SCAN_IGNORE (shown, not editable, on the settings page)."""
        return self._storage.scan_ignore

    @property
    def ignore_patterns(self) -> tuple[str, ...]:
        """Names scans skip, as set on the settings page (fnmatch patterns)."""
        patterns = self._state().get("ignore", [])
        if not isinstance(patterns, list):
            return ()
        return tuple(p for p in patterns if isinstance(p, str))

    def set_ignore(self, text: str) -> None:
        """Save comma-separated patterns ("@eaDir, *.tmp"); the next scan skips them."""
        patterns = tuple(dict.fromkeys(p.strip() for p in text.split(",") if p.strip()))
        self._save_state(ignore=list(patterns))
        self._storage.extra_ignore = tuple(p.casefold() for p in patterns)

    @property
    def naming_pattern(self) -> str:
        """The file naming pattern set on the settings page (the default when unset, or when the
        saved one was edited by hand into something unusable)."""
        pattern = self._state().get("naming_pattern")
        if not isinstance(pattern, str):
            return naming.DEFAULT_PATTERN
        try:
            return naming.validate(pattern)
        except naming.NamingError:
            return naming.DEFAULT_PATTERN

    def set_naming_pattern(self, pattern: str | None) -> None:
        """Save a naming pattern (None resets it); raises NamingError for an unusable one.
        Files already stored keep their names; uploads and metadata edits use the new one."""
        pattern = naming.DEFAULT_PATTERN if pattern is None else naming.validate(pattern)
        self._save_state(naming_pattern=pattern)
        self._storage.naming_pattern = pattern

    def run_scan(self, user_id: int | None = None) -> ScanResult | None:
        """Scan now and wait for it: ``user_id``'s folder, or every folder when None.
        Returns None if a scan is already running."""
        if not self.lock.acquire(blocking=False):
            return None
        try:
            if user_id is None or self.shared:  # one user's folder doesn't replace the timer's scan
                self._started_at = time.monotonic()
            messages: list[str] = []
            result = ScanResult(finished_at=utcnow())
            try:
                with self._session_factory() as db:
                    for user in self._users(db, user_id):
                        library_service.sync_library(
                            db, self._storage, user, log=lambda m: self._record(m, messages)
                        )
            except Exception as error:  # a scan must never take the server down
                result.error = str(error)
                print(f"[scan] error: {error}", flush=True)
            result.imported = sum(m.startswith("imported ") for m in messages)
            result.removed = sum(m.startswith("removed ") for m in messages)
            result.finished_at = utcnow()
            self.last_result = result
            self._results[None if self.shared else user_id] = result
            return result
        finally:
            self.lock.release()

    def result_for(self, user_id: int) -> ScanResult | None:
        """The last scan that looked into this user's folder."""
        results = [self._results[key] for key in (None, user_id) if key in self._results]
        return max(results, key=lambda result: result.finished_at, default=None)

    def _users(self, db, user_id: int | None) -> list[User]:
        if self.shared:
            # One shared folder: new files belong to the first admin (the owner).
            owner = db.scalar(select(User).order_by(User.is_admin.desc(), User.id).limit(1))
            return [owner] if owner is not None else []
        statement = select(User).order_by(User.id)
        if user_id is not None:
            statement = statement.where(User.id == user_id)
        return list(db.scalars(statement))

    @staticmethod
    def _record(message: str, messages: list[str]) -> None:
        messages.append(message)
        print(f"[scan] {message}", flush=True)

    def scan_in_background(self, user_id: int | None = None) -> bool:
        """Start a scan in a thread. False if a scan is already running."""
        if self.running:
            return False
        threading.Thread(target=self.run_scan, args=(user_id,), daemon=True).start()
        return True

    def start(self) -> None:
        """Scan once soon after startup, then follow the configured interval."""
        threading.Thread(target=self._timer_loop, daemon=True).start()

    def _timer_loop(self) -> None:
        time.sleep(START_DELAY)
        while self.run_scan() is None:  # someone's own scan, or a bulk rename, is still running
            time.sleep(1)
        while True:
            time.sleep(_TICK_SECONDS)
            minutes = self.interval_minutes
            if minutes and time.monotonic() - self._started_at >= minutes * 60:
                self.run_scan()
