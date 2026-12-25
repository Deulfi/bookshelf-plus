"""Reading reported by the web reader: the new position plus the time it took, either right away
or later with the time it happened (``static/js/reader/unsynced.js``)."""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass

from sqlalchemy.orm import Session

from ..models import ReadingProgress, User
from ..storage import Storage
from . import chapters, library, progress, reading_log

# Every open reader page sends the same late reading when the server is back. Only one at a time
# may look whether it is counted already and add it.
_late_lock = threading.Lock()


def add_reading(
    db: Session,
    entry: library.BookEntry,
    *,
    position: str,
    fraction: float,
    seconds: float,
    device: str,
    device_id: str,
    time_only: bool = False,
    key: str = "",
) -> ReadingProgress | None:
    """Reading that just happened: it becomes the book's position, and its time continues from
    the position before it. ``time_only``: this position was reported before. The book's position
    stays as it is then, because another device may have read on since. ``key``: see
    ``LateReading``; the same report may have arrived late already."""
    book, before = entry.book, entry.progress
    if key and not reading_log.is_new_report(db, book.user_id, key):
        return before
    if time_only:
        reading_log.add_time(
            db,
            book.user_id,
            book.partial_md5,
            seconds,
            fraction=min(max(fraction, 0.0), 1.0),
            device=device,
            device_id=device_id,
            position=position,
        )
        return before
    # Saving changes the record ``before`` is.
    previous = (before.percentage, before.progress) if before is not None else (None, "")
    record = progress.save_book_progress(
        db, book, progress=position, percentage=fraction, device=device, device_id=device_id
    )
    reading_log.add_time(
        db,
        book.user_id,
        book.partial_md5,
        seconds,
        fraction=record.percentage,
        previous_fraction=previous[0],
        previous_position=previous[1],
        device=record.device,
        device_id=record.device_id,
        position=record.progress,
    )
    return record


@dataclass(frozen=True)
class LateReading:
    """A stretch of reading in the web reader, reported after the fact."""

    book_id: int
    document: str  # the file that was read; the book may have a newer one by now
    title: str
    progress: str
    fraction: float
    start_progress: str
    start_fraction: float
    seconds: float
    ended: int  # unix seconds, by the device's clock
    device: str
    device_id: str
    time_only: bool  # see add_reading
    key: str  # the browser's name for this report; "" from an older version of the page


def add_late_reading(
    db: Session, storage: Storage, user: User, item: LateReading, clock_behind: float = 0
) -> bool:
    """Add late reading to the statistics and the session log. It becomes the book's position
    unless another device read on after it; the session log can still resume it then. The app
    re-sends what it got no answer for, so a report that was counted already is skipped (without
    a ``key``: time that a session already covers). ``clock_behind``: how many seconds the
    device's clock is behind the server's. False if the book is gone."""
    entry = library.get_entry(db, user, item.book_id)
    if entry is None or not item.progress:
        return False
    book = entry.book
    fraction, start_fraction = item.fraction, item.start_fraction
    if item.document != book.partial_md5:
        if item.title != book.title:
            return False  # another book: before migration 0015, ids were given out again
        # A new version of the file: positions still fit, percentages are measured again.
        outline = chapters.outline_of(storage, book)
        if outline is not None:
            measured = chapters.fraction_of(outline, item.progress)
            fraction = fraction if measured is None else measured
            measured = chapters.fraction_of(outline, item.start_progress)
            start_fraction = start_fraction if measured is None else measured
    fraction = min(max(fraction, 0.0), 1.0)
    start_fraction = min(max(start_fraction, 0.0), 1.0)
    ended = min(max(round(item.ended + clock_behind), 1), int(time.time()))

    with _late_lock:
        if item.key:
            counted = not reading_log.is_new_report(db, user.id, item.key)
        else:
            counted = reading_log.covers(db, user.id, book.partial_md5, item.device_id, ended)
        if not counted:
            reading_log.add_time(
                db,
                user.id,
                book.partial_md5,
                item.seconds,
                ended,
                fraction=fraction,
                previous_fraction=start_fraction,
                previous_position=item.start_progress,
                device=item.device,
                device_id=item.device_id,
                position=item.progress,
            )
    current = entry.progress
    is_next = current is None or current.timestamp <= ended
    if item.key:
        # A browser's reports arrive in order, so its own place there is an older one, even if the
        # server was slow to save it.
        is_next = not counted and (is_next or current.device_id == item.device_id)
    if is_next and not item.time_only:
        progress.save_book_progress(
            db,
            book,
            progress=item.progress,
            percentage=fraction,
            device=item.device,
            device_id=item.device_id,
            timestamp=ended,
        )
    db.commit()  # the key, if nothing else was saved
    return True
