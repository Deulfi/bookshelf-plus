"""The reading log: time and sittings reported by the web reader and Readest.

The only module that touches its four tables: ``WebReadingTime`` (seconds per book and hour, for
the totals), ``ReadingSession`` (sittings, for the book page), and ``PageStatEvent`` (Readest's page
views) and ``ReadingReport`` (the web reader's reports), kept to recognize re-sent ones. Except for
the reports, everything is keyed by user and document (the book's partial MD5). ``reading_stats``
merges it with KOReader's own statistics (``koreader_stats``).
"""

from __future__ import annotations

import time
from collections.abc import Iterator
from dataclasses import dataclass

from sqlalchemy import delete, func, select, update
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.orm import Session

from ..db import IN_CHUNK
from ..models import Book, PageStatEvent, ReadingReport, ReadingSession, WebReadingTime

MAX_SECONDS = 3600  # most reading time accepted from one report
SESSION_GAP = 600  # a pause longer than this (seconds) starts a new reading session
REPORTS_KEPT = 90 * 86400  # seconds; a browser rarely stays away longer with an unanswered report


# --- Writing -----------------------------------------------------------------------------------


def _add_to_hour(
    db: Session, user_id: int, document: str, at: int, seconds: int, last_read: int
) -> None:
    """Add to the bucket of the hour ``at`` is in, created if needed. In one statement, because two
    devices can report at the same moment. Nobody else can write from here until the commit, so
    ``add_time`` can read a session and then change it."""
    new = insert(WebReadingTime).values(
        user_id=user_id,
        document=document,
        hour=at - at % 3600,
        seconds=seconds,
        last_read=last_read,
    )
    db.execute(
        new.on_conflict_do_update(
            index_elements=["user_id", "document", "hour"],
            set_={
                "seconds": WebReadingTime.seconds + new.excluded.seconds,
                "last_read": func.max(WebReadingTime.last_read, new.excluded.last_read),
            },
        )
    )


def is_new_report(db: Session, user_id: int, key: str) -> bool:
    """Remember a report of the web reader. False if it was counted before: the browser re-sends
    what it got no answer for. Saved with the caller's commit; nobody else can write until then,
    so a report that arrives twice at the same moment is new only once."""
    now = int(time.time())
    db.execute(delete(ReadingReport).where(ReadingReport.received_at < now - REPORTS_KEPT))
    new = insert(ReadingReport).values(user_id=user_id, key=key, received_at=now)
    return db.scalar(new.on_conflict_do_nothing().returning(ReadingReport.key)) is not None


def add_time(
    db: Session,
    user_id: int,
    document: str,
    seconds: float,
    now: int | None = None,
    *,
    fraction: float | None = None,
    previous_fraction: float | None = None,
    previous_position: str = "",
    device: str = "Web reader",
    device_id: str = "",
    position: str = "",
) -> None:
    """Add reading time reported by the browser reader: to the current hour's bucket (totals,
    calendar) and to this device's current session (the book page's log). ``fraction`` and
    ``position`` are where the reading ended, ``previous_fraction`` and ``previous_position`` the
    progress before it, ``now`` when it ended (unix seconds)."""
    seconds = min(int(seconds), MAX_SECONDS)
    if seconds <= 0 or not document:
        return
    now = int(time.time()) if now is None else now
    _add_to_hour(db, user_id, document, now, seconds, last_read=now)

    end = fraction if fraction is not None else previous_fraction or 0.0
    session = db.scalars(
        select(ReadingSession)
        .where(
            ReadingSession.user_id == user_id,
            ReadingSession.document == document,
            ReadingSession.device_id == device_id,
            ReadingSession.ended_at <= now,  # offline reading arrives late (services/reading.py)
        )
        .order_by(ReadingSession.ended_at.desc())
        .limit(1)
    ).first()
    if session is not None and now - session.ended_at <= SESSION_GAP:
        session.seconds += seconds
        session.ended_at = now
        session.end_fraction = end
        session.end_position = position
        session.device = device[:200]  # it may have been renamed
    else:
        db.add(
            ReadingSession(
                user_id=user_id,
                document=document,
                device=device[:200],
                device_id=device_id[:200],
                started_at=now - seconds,
                ended_at=now,
                seconds=seconds,
                start_fraction=previous_fraction if previous_fraction is not None else end,
                end_fraction=end,
                start_position=previous_position if previous_fraction is not None else position,
                end_position=position,
            )
        )
    db.commit()


@dataclass(frozen=True)
class PageEvent:
    """One page view from another app: KOReader's ``page_stat_data`` columns."""

    start_time: int  # unix seconds
    page: int
    duration: int  # seconds
    total_pages: int


def add_page_events(
    db: Session,
    user_id: int,
    document: str,
    events: list[PageEvent],
    *,
    device: str,
    device_id: str = "",
) -> int:
    """Add page views pushed by another app (Readest's BookOrbit integration) to the hour
    buckets and to that device's sessions, like the web reader's time. Events already received
    are skipped (apps re-send a batch whose upload failed halfway), so are events without a
    time, a duration or a page count. Returns how many were new."""
    events = sorted(
        (e for e in events if e.start_time > 0 and e.duration > 0 and e.total_pages > 0),
        key=lambda e: e.start_time,
    )
    if not events or not document:
        return 0
    seen = {
        (start, page)
        for start, page in db.execute(
            select(PageStatEvent.start_time, PageStatEvent.page).where(
                PageStatEvent.user_id == user_id,
                PageStatEvent.document == document,
                PageStatEvent.start_time.between(events[0].start_time, events[-1].start_time),
            )
        )
    }

    def near(session: ReadingSession | None, start: int, end: int) -> bool:
        return (
            session is not None
            and start - session.ended_at <= SESSION_GAP
            and session.started_at - end <= SESSION_GAP
        )

    session: ReadingSession | None = None
    hours: dict[int, tuple[int, int]] = {}  # start of the hour: seconds, last read
    added = 0
    for event in events:
        if (event.start_time, event.page) in seen:
            continue
        seen.add((event.start_time, event.page))
        seconds = min(event.duration, MAX_SECONDS)
        start, end = event.start_time, event.start_time + seconds
        db.add(
            PageStatEvent(
                user_id=user_id,
                document=document,
                start_time=start,
                page=event.page,
                duration=seconds,
                total_pages=event.total_pages,
            )
        )
        hour = start - start % 3600
        in_hour, last_read = hours.get(hour, (0, 0))
        hours[hour] = in_hour + seconds, max(last_read, end)

        fraction = min(event.page / event.total_pages, 1.0)
        if not near(session, start, end):
            # The sitting this page belongs to (pages can arrive late, after newer ones).
            db.flush()
            session = db.scalars(
                select(ReadingSession)
                .where(
                    ReadingSession.user_id == user_id,
                    ReadingSession.document == document,
                    ReadingSession.device_id == device_id,
                    ReadingSession.ended_at >= start - SESSION_GAP,
                    ReadingSession.started_at <= end + SESSION_GAP,
                )
                .order_by(ReadingSession.ended_at.desc())
                .limit(1)
            ).first()
        if near(session, start, end):
            session.seconds += seconds
            session.started_at = min(session.started_at, start)
            if end >= session.ended_at:
                session.ended_at = end
                session.end_fraction = fraction
        else:
            session = ReadingSession(
                user_id=user_id,
                document=document,
                device=device[:200],
                device_id=device_id[:200],
                started_at=start,
                ended_at=end,
                seconds=seconds,
                start_fraction=fraction,
                end_fraction=fraction,
            )
            db.add(session)
        added += 1
    for hour, (seconds, last_read) in hours.items():
        _add_to_hour(db, user_id, document, hour, seconds, last_read)
    db.commit()
    return added


def move_document(db: Session, user_id: int, old: str, new: str) -> None:
    """Move the web reader's and Readest's time, sessions and page views of a book to another
    document ID (its file was replaced). Time already recorded for the new ID is kept and added
    to. KOReader's statistics file is not touched. Does not commit."""
    if old == new:
        return
    for bucket in db.scalars(
        select(WebReadingTime).where(
            WebReadingTime.user_id == user_id, WebReadingTime.document == old
        )
    ).all():
        _add_to_hour(db, user_id, new, bucket.hour, bucket.seconds, bucket.last_read)
        db.delete(bucket)
    db.execute(
        update(ReadingSession)
        .where(ReadingSession.user_id == user_id, ReadingSession.document == old)
        .values(document=new)
    )
    # A page view already recorded under the new ID stays as it is; the old copy goes.
    db.execute(
        update(PageStatEvent)
        .where(PageStatEvent.user_id == user_id, PageStatEvent.document == old)
        .values(document=new)
        .prefix_with("OR IGNORE")
    )
    db.execute(
        delete(PageStatEvent).where(PageStatEvent.user_id == user_id, PageStatEvent.document == old)
    )


def delete_session(db: Session, user_id: int, document: str, session_id: int) -> bool:
    """Delete one of the web reader's sessions of a book and take its time out of the
    statistics (the hour buckets it was added to, newest first). False if there is no such
    session for this user and book."""
    session = db.get(ReadingSession, session_id)
    if session is None or session.user_id != user_id or session.document != document:
        return False
    remaining = session.seconds
    buckets = db.scalars(
        select(WebReadingTime)
        .where(
            WebReadingTime.user_id == user_id,
            WebReadingTime.document == document,
            WebReadingTime.hour >= session.started_at - session.started_at % 3600,
            WebReadingTime.hour <= session.ended_at,
        )
        .order_by(WebReadingTime.hour.desc())
    ).all()
    for bucket in buckets:
        if remaining <= 0:
            break
        taken = min(bucket.seconds, remaining)
        bucket.seconds -= taken
        remaining -= taken
        if bucket.seconds <= 0:
            db.delete(bucket)
    db.delete(session)
    db.commit()
    return True


def covers(db: Session, user_id: int, document: str, device_id: str, moment: int) -> bool:
    """True if a sitting on this device includes ``moment``: reading that ended then has been
    counted already (the app re-sends what it got no answer for)."""
    statement = select(ReadingSession.id).where(
        ReadingSession.user_id == user_id,
        ReadingSession.document == document,
        ReadingSession.device_id == device_id,
        ReadingSession.started_at <= moment,
        ReadingSession.ended_at >= moment,
    )
    return db.scalar(statement.limit(1)) is not None


# --- Reading -----------------------------------------------------------------------------------


@dataclass(frozen=True)
class BookTime:
    document: str
    seconds: int
    last_read: int  # unix seconds
    title: str | None  # None if the book is not in the library (any more)
    author: str | None


def hours(db: Session, user_id: int) -> Iterator[tuple[int, int]]:
    """(start of the hour in unix seconds, seconds read) over all books."""
    for hour, seconds in db.execute(
        select(WebReadingTime.hour, func.sum(WebReadingTime.seconds))
        .where(WebReadingTime.user_id == user_id)
        .group_by(WebReadingTime.hour)
    ):
        yield hour, seconds or 0


def book_times(
    db: Session, user_id: int, *, documents: list[str] | None = None, limit: int | None = None
) -> dict[str, BookTime]:
    """Reading time per book: for the given documents, or the library's most recently read ones."""
    if documents is not None and len(documents) > IN_CHUNK:
        # SQLite caps the parameters of one statement; ask in chunks.
        merged: dict[str, BookTime] = {}
        for start in range(0, len(documents), IN_CHUNK):
            merged |= book_times(db, user_id, documents=documents[start : start + IN_CHUNK])
        return merged
    if documents is not None and not documents:
        return {}
    last = func.max(WebReadingTime.last_read)
    statement = (
        select(
            WebReadingTime.document,
            func.sum(WebReadingTime.seconds),
            last,
            func.max(Book.title),
            func.max(Book.author),
        )
        .outerjoin(
            Book,
            (Book.user_id == WebReadingTime.user_id)
            & (Book.partial_md5 == WebReadingTime.document),
        )
        .where(WebReadingTime.user_id == user_id)
        .group_by(WebReadingTime.document)
        .order_by(last.desc())
    )
    if documents is not None:
        statement = statement.where(WebReadingTime.document.in_(documents))
    if limit is not None:
        # The time of a removed book stays in the totals, but there is no title left to list.
        statement = statement.where(Book.id.is_not(None)).limit(limit)
    return {
        document: BookTime(document, int(seconds or 0), last_read or 0, title, author or None)
        for document, seconds, last_read, title, author in db.execute(statement)
    }


def sessions(db: Session, user_id: int, document: str, limit: int) -> list[ReadingSession]:
    """The book's newest sittings."""
    return list(
        db.scalars(
            select(ReadingSession)
            .where(ReadingSession.user_id == user_id, ReadingSession.document == document)
            .order_by(ReadingSession.ended_at.desc())
            .limit(limit)
        )
    )
