"""Moving existing books to where the file naming pattern wants them ("Match existing books").

Every user does this for their own library: a preview lists the books that would move, and a
background job moves the chosen ones. The job holds the scanner's lock, because a scan looking at
a half-finished move would take the book for a deleted one.
"""

from __future__ import annotations

import re
import threading
from collections.abc import Collection, Iterator
from dataclasses import dataclass, field
from pathlib import PurePosixPath

from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from ..models import Book
from ..storage import Storage
from . import library

PAGE_SIZE = 100
_MAX_ERRORS = 20


@dataclass(frozen=True)
class Move:
    id: int
    title: str
    current: str
    wanted: str
    extras: int = 0  # other files that move along


@dataclass(frozen=True)
class MovePage:
    moves: list[Move]
    next_offset: int | None


@dataclass
class RenameJob:
    total: int
    done: int = 0
    moved: int = 0
    failed: int = 0
    errors: list[str] = field(default_factory=list)  # the first few
    finished: bool = False

    def fail(self, message: str) -> None:
        self.failed += 1
        if len(self.errors) < _MAX_ERRORS:
            self.errors.append(message)


def _in_place(storage: Storage, book: Book, wanted: str) -> bool:
    """True if the book is where the pattern wants it, or at "Name (2).ext" next to the book that
    has the name."""
    if book.file_path == wanted:
        return True
    current, target = PurePosixPath(book.file_path), PurePosixPath(wanted)
    if current.parent != target.parent or current.suffix != target.suffix:
        return False
    if not re.fullmatch(re.escape(target.stem) + r" \(\d+\)", current.stem):
        return False
    return storage.find_book_file(book) is not None and storage.is_taken(book.user_id, wanted)


def _pending(
    db: Session, storage: Storage, user_id: int, newest: int, offset: int = 0
) -> Iterator[tuple[int, Book, str]]:
    """The user's books that are not in place, by path, as (position, row, wanted path). Streams
    only the columns a path is made of: the pattern can't be evaluated in SQL."""
    statement = (
        select(
            Book.id,
            Book.user_id,
            Book.title,
            Book.author,
            Book.series,
            Book.series_index,
            Book.language,
            Book.publisher,
            Book.format,
            Book.original_filename,
            Book.file_path,
            Book.file_size,
        )
        .where(Book.user_id == user_id, Book.id <= newest)
        .order_by(Book.file_path, Book.id)
        .offset(offset)
        .execution_options(yield_per=500)
    )
    for position, row in enumerate(db.execute(statement), start=offset):
        wanted = storage.book_relative_path(row)
        if not _in_place(storage, row, wanted):
            yield position, row, wanted


def newest_book(db: Session, user_id: int) -> int:
    return db.scalar(select(func.max(Book.id)).where(Book.user_id == user_id)) or 0


def pending_ids(db: Session, storage: Storage, user_id: int, newest: int) -> list[int]:
    return [row.id for _, row, _ in _pending(db, storage, user_id, newest)]


def preview(db: Session, storage: Storage, user_id: int, newest: int, offset: int = 0) -> MovePage:
    """One page of the preview, starting at the user's ``offset``-th book."""
    moves: list[Move] = []
    for position, row, wanted in _pending(db, storage, user_id, newest, offset):
        if len(moves) == PAGE_SIZE:
            return MovePage(moves, position)
        extras = storage.count_companions(row)
        moves.append(Move(row.id, row.title, row.file_path, wanted, extras))
    return MovePage(moves, None)


class Renamer:
    """Runs the moves in the background, one job per user at a time."""

    def __init__(
        self, session_factory: sessionmaker, storage: Storage, scan_lock: threading.Lock
    ) -> None:
        self._session_factory = session_factory
        self._storage = storage
        self._scan_lock = scan_lock
        self._start_lock = threading.Lock()
        self._jobs: dict[int, RenameJob] = {}

    def job(self, user_id: int) -> RenameJob | None:
        """The user's running or last job."""
        return self._jobs.get(user_id)

    def start(self, user_id: int, book_ids: Collection[int], pattern: str) -> bool:
        """Move these books of the user to where ``pattern`` wants them. False if the user's
        previous job is still running."""
        with self._start_lock:
            current = self._jobs.get(user_id)
            if current is not None and not current.finished:
                return False
            job = self._jobs[user_id] = RenameJob(total=len(book_ids))
        threading.Thread(
            target=self._run, args=(job, user_id, list(book_ids), pattern), daemon=True
        ).start()
        return True

    def _run(self, job: RenameJob, user_id: int, book_ids: list[int], pattern: str) -> None:
        try:
            with self._scan_lock, self._session_factory() as db:  # waits for a running scan
                for book_id in book_ids:
                    if self._storage.naming_pattern != pattern:
                        job.fail("Stopped: the naming pattern was changed.")
                        break
                    self._move(db, job, user_id, book_id)
                    job.done += 1
        except Exception as error:  # reported on the page; the thread has no one else to tell
            job.fail(str(error))
        finally:
            job.finished = True

    def _move(self, db: Session, job: RenameJob, user_id: int, book_id: int) -> None:
        book = db.scalar(select(Book).where(Book.user_id == user_id, Book.id == book_id))
        if book is None:
            return  # deleted since the preview
        title = book.title
        try:
            wanted = self._storage.book_relative_path(book)
            if _in_place(self._storage, book, wanted):
                return
            if library.move_and_commit(db, self._storage, book, wanted):
                job.moved += 1
            else:
                job.fail(f"{title}: the file is missing")
        except Exception as error:  # one book must not stop the rest
            db.rollback()
            reason = error.strerror if isinstance(error, OSError) else None
            job.fail(f"{title}: {reason or error}")
        finally:
            db.expunge_all()  # keep memory flat over a large library
