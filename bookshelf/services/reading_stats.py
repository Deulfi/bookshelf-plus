"""Reading statistics for the pages: KOReader's own (``koreader_stats``) merged with the time
Bookshelf logged for the web reader and Readest (``reading_log``).

The logged time has no stable pages, so page counts (and the time-left estimate) come from
KOReader only.
"""

from __future__ import annotations

import math
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy.orm import Session

from ..db import from_timestamp
from ..models import Book, ReadingSession
from ..storage import Storage
from . import chapters, koreader_stats, reading_log

CALENDAR_WEEKS = 53
_LEVEL_MINUTES = (15, 30, 60)  # thresholds for calendar intensity levels 2, 3 and 4


@dataclass(frozen=True)
class StatsBook(koreader_stats.BookStats):
    """One book's time from both sources."""

    web_seconds: int = 0  # part of ``seconds`` that was logged here (no pages)

    def seconds_left(self, fraction_read: float | None = None) -> int | None:
        """Estimated reading time left, based on this book's average time per KOReader page."""
        if not self.total_pages or self.pages_read <= 0:
            return None
        if fraction_read is None:
            fraction_read = min(self.pages_read / self.total_pages, 1.0)
        remaining_pages = max(self.total_pages * (1 - fraction_read), 0)
        return round((self.seconds - self.web_seconds) / self.pages_read * remaining_pages)


@dataclass(frozen=True)
class SessionRow:
    """One reading session for the book page's log."""

    started: datetime  # local time (the server's TZ)
    seconds: int
    source: str  # "Web reader", "KOReader", ...
    detail: str  # what was read: "12% → 15%" or "pages 30–52 of 534"
    chapters: str = ""  # "Ch. 12 → 15" (EPUBs with chapters), "" if unknown
    chapter_title: str = ""  # title of the chapter the session ended in
    # Where the session ended, to resume there: a position (XPointer/CFI) and/or a fraction.
    resume_position: str = ""
    resume_fraction: float | None = None
    id: int | None = None  # web reader sessions only; KOReader's come from its own file


@dataclass(frozen=True)
class SessionPage:
    rows: list[SessionRow]
    page: int  # 1-based
    pages: int
    total: int  # sessions on all pages


@dataclass(frozen=True)
class CalendarDay:
    day: date
    seconds: int

    @property
    def level(self) -> int:
        """0 (nothing read) to 4 (an hour or more)."""
        if self.seconds <= 0:
            return 0
        minutes = self.seconds / 60
        return 1 + sum(minutes >= limit for limit in _LEVEL_MINUTES)


@dataclass(frozen=True)
class CalendarWeek:
    label: str  # month abbreviation on the first week of each month, else ""
    days: tuple[CalendarDay | None, ...]  # Monday … Sunday; None for future days


@dataclass(frozen=True)
class ReadingStats:
    total_seconds: int
    year_seconds: int
    week_seconds: int
    pages_read: int
    days_read: int
    streak_days: int
    calendar: tuple[CalendarWeek, ...]
    books: tuple[StatsBook, ...]


def last_synced(storage: Storage, user_id: int) -> datetime | None:
    """When KOReader last uploaded its statistics."""
    return koreader_stats.last_synced(koreader_stats.path_for(storage, user_id))


def load_stats(
    db: Session, storage: Storage, user_id: int, tz: ZoneInfo, today: date | None = None
) -> ReadingStats | None:
    """The user's overall statistics, or None if there is nothing to show yet."""
    today = today or datetime.now(tz).date()
    path = koreader_stats.path_for(storage, user_id)
    koreader = koreader_stats.overall(path, tz)
    days: dict[date, int] = defaultdict(int, koreader.days if koreader else ())
    for hour, seconds in reading_log.hours(db, user_id):
        days[datetime.fromtimestamp(hour, tz).date()] += seconds
    if koreader is None and not days:
        return None

    week_start = today - timedelta(days=today.weekday())
    return ReadingStats(
        total_seconds=sum(days.values()),
        year_seconds=sum(s for d, s in days.items() if d.year == today.year and d <= today),
        week_seconds=sum(s for d, s in days.items() if week_start <= d <= today),
        pages_read=koreader.pages_read if koreader else 0,
        days_read=sum(1 for s in days.values() if s > 0),
        streak_days=_streak(days, today),
        calendar=build_calendar(days, today),
        books=_recent_books(db, storage, user_id, koreader.books if koreader else ()),
    )


def book_stats(db: Session, storage: Storage, book: Book) -> StatsBook | None:
    """Reading time of one book, or None if there is none."""
    md5 = book.partial_md5
    return _combine(
        koreader_stats.book(koreader_stats.path_for(storage, book.user_id), md5),
        reading_log.book_times(db, book.user_id, documents=[md5]).get(md5),
    )


def book_sessions(
    db: Session,
    storage: Storage,
    book: Book,
    tz: ZoneInfo,
    *,
    page: int = 1,
    per_page: int = 5,
    outline: chapters.Outline | None = None,
) -> SessionPage:
    """Reading sessions of one book from both sources, newest first. A ``page`` past the end
    gives the last one. With the book's ``outline``, rows say which chapters they started and
    ended in."""
    md5 = book.partial_md5
    logged = reading_log.sessions(db, book.user_id, md5, koreader_stats.MAX_SESSIONS)
    path = koreader_stats.path_for(storage, book.user_id)
    found: list[tuple[int, ReadingSession | koreader_stats.Sitting]] = [
        (session.started_at, session) for session in logged
    ]
    found += [(sitting.started, sitting) for sitting in koreader_stats.sittings(path, md5)]
    found.sort(key=lambda item: item[0], reverse=True)
    # Only this page's rows: finding a row's chapters can mean reading them from the book.
    pages = max(1, math.ceil(len(found) / per_page))
    page = min(max(page, 1), pages)
    start = (page - 1) * per_page
    rows = [
        _web_row(session, tz, outline)
        if isinstance(session, ReadingSession)
        else _koreader_row(session, tz, outline)
        for _, session in found[start : start + per_page]
    ]
    return SessionPage(rows, page, pages, len(found))


def _web_row(session: ReadingSession, tz: ZoneInfo, outline: chapters.Outline | None) -> SessionRow:
    label, title = _chapter_span(
        outline,
        (session.start_position, session.start_fraction),
        (session.end_position, session.end_fraction),
    )
    return SessionRow(
        started=datetime.fromtimestamp(session.started_at, tz),
        seconds=session.seconds,
        source=session.device or "Web reader",
        detail=f"{_percent(session.start_fraction)} → {_percent(session.end_fraction)}",
        chapters=label,
        chapter_title=title,
        resume_position=session.end_position,
        resume_fraction=session.end_fraction,
        id=session.id,
    )


def _koreader_row(
    sitting: koreader_stats.Sitting, tz: ZoneInfo, outline: chapters.Outline | None
) -> SessionRow:
    started, seconds, first, last, end_page, total = sitting
    pages = f"page {first}" if first == last else f"pages {first}–{last}"
    if total:
        pages += f" of {total}"
    # KOReader's page numbers depend on its layout; the share of the book doesn't.
    fraction_first = min(first / total, 1.0) if total else None
    fraction_last = min(end_page / total, 1.0) if total else None
    label, title = _chapter_span(outline, ("", fraction_first), ("", fraction_last))
    return SessionRow(
        started=datetime.fromtimestamp(started, tz),
        seconds=seconds,
        source="KOReader",
        detail=pages,
        chapters=label,
        chapter_title=title,
        resume_fraction=fraction_last,
    )


def _chapter_span(
    outline: chapters.Outline | None,
    start: tuple[str, float | None],
    end: tuple[str, float | None],
) -> tuple[str, str]:
    """("Ch. 12 → 15", title of the end chapter) for a session, or empty strings when the book
    has no outline or a position is before the first chapter."""
    if outline is None:
        return "", ""
    first = outline.chapter_at(*start)
    last = outline.chapter_at(*end)
    if last is None:
        return "", ""
    kind = "Ch." if outline.chapter_kind == "Chapter" else "Sec."
    if first is None or first.number == last.number:
        label = f"{kind} {last.number}"
    else:
        label = f"{kind} {first.number} → {last.number}"
    return label, last.title or ""


def _percent(fraction: float) -> str:
    value = max(0.0, min(1.0, fraction or 0.0)) * 100
    return f"{value:.0f}%" if value >= 10 or value == 0 else f"{value:.1f}%"


def _combine(
    koreader: koreader_stats.BookStats | None, logged: reading_log.BookTime | None
) -> StatsBook | None:
    """One book's time from both sources (pages are KOReader's)."""
    if koreader is None and logged is None:
        return None
    web_seconds = logged.seconds if logged else 0
    last_read = []
    if koreader:
        last_read.append(koreader.last_read)
    if logged:
        last_read.append(from_timestamp(logged.last_read))
    return StatsBook(
        title=koreader.title if koreader else logged.title or "Removed from the library",
        authors=koreader.authors if koreader else logged.author,
        md5=koreader.md5 if koreader else logged.document,
        seconds=(koreader.seconds if koreader else 0) + web_seconds,
        pages_read=koreader.pages_read if koreader else 0,
        total_pages=koreader.total_pages if koreader else None,
        last_read=max(last_read),
        web_seconds=web_seconds,
    )


def _recent_books(
    db: Session, storage: Storage, user_id: int, koreader: tuple[koreader_stats.BookStats, ...]
) -> tuple[StatsBook, ...]:
    """The most recently read books of either source, each with both sources' time."""
    limit = koreader_stats.RECENT_BOOKS
    path = koreader_stats.path_for(storage, user_id)
    recent = reading_log.book_times(db, user_id, limit=limit)
    known = {book.md5 for book in koreader if book.md5}
    missing = sorted(known - recent.keys())
    logged = recent | reading_log.book_times(db, user_id, documents=missing)
    books = [_combine(book, logged.get(book.md5 or "")) for book in koreader]
    books += [
        _combine(koreader_stats.book(path, md5), time)
        for md5, time in recent.items()
        if md5 not in known
    ]
    books.sort(key=lambda book: book.last_read, reverse=True)
    return tuple(books[:limit])


def _streak(days: dict[date, int], today: date) -> int:
    """Consecutive reading days up to today (or yesterday, if nothing was read yet today)."""
    day = today if days.get(today, 0) > 0 else today - timedelta(days=1)
    streak = 0
    while days.get(day, 0) > 0:
        streak += 1
        day -= timedelta(days=1)
    return streak


def build_calendar(
    days: dict[date, int], today: date, weeks: int = CALENDAR_WEEKS
) -> tuple[CalendarWeek, ...]:
    """Weeks (Monday first) ending with the current one, for a GitHub-style heatmap."""
    first_monday = today - timedelta(days=today.weekday(), weeks=weeks - 1)
    result = []
    previous_month = None
    for week in range(weeks):
        monday = first_monday + timedelta(weeks=week)
        cells = tuple(
            CalendarDay(day, days.get(day, 0)) if day <= today else None
            for day in (monday + timedelta(days=offset) for offset in range(7))
        )
        label = monday.strftime("%b") if monday.month != previous_month else ""
        previous_month = monday.month
        result.append(CalendarWeek(label, cells))
    return tuple(result)
