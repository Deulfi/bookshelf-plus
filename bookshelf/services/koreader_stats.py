"""KOReader's ``statistics.sqlite3``, read-only.

KOReader owns the file (synced via WebDAV): it downloads it, merges its local data and uploads it
again. Books are identified by ``book.md5``, the same partial MD5 that Bookshelf stores as
``Book.partial_md5``. A missing or damaged file counts as no statistics.
"""

from __future__ import annotations

import logging
import sqlite3
from collections import defaultdict
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import date, datetime
from functools import lru_cache
from pathlib import Path
from typing import NamedTuple
from zoneinfo import ZoneInfo

from ..db import from_timestamp
from ..storage import Storage
from .reading_log import SESSION_GAP

log = logging.getLogger(__name__)

STATISTICS_FILE = "statistics.sqlite3"
RECENT_BOOKS = 12
MAX_SESSIONS = 500  # most sittings returned per book


@dataclass(frozen=True)
class BookStats:
    title: str
    authors: str | None
    md5: str | None
    seconds: int
    pages_read: int
    total_pages: int | None
    last_read: datetime  # naive UTC, like other datetimes in Bookshelf


class Overall(NamedTuple):
    days: tuple[tuple[date, int], ...]  # seconds per local day
    pages_read: int
    books: tuple[BookStats, ...]  # the RECENT_BOOKS read last


class Sitting(NamedTuple):
    started: int  # unix seconds
    seconds: int
    first_page: int
    last_page: int
    end_page: int  # the page read last
    total_pages: int  # KOReader's page count then


def path_for(storage: Storage, user_id: int) -> Path:
    return storage.user_files_dir(user_id) / STATISTICS_FILE


def last_synced(path: Path) -> datetime | None:
    try:
        return from_timestamp(path.stat().st_mtime)
    except FileNotFoundError:
        return None


def overall(path: Path, tz: ZoneInfo) -> Overall | None:
    version = _version(path)
    return _load_overall(*version, tz.key) if version else None


def book(path: Path, md5: str) -> BookStats | None:
    version = _version(path)
    return _load_book(*version, md5) if version else None


def sittings(path: Path, md5: str) -> tuple[Sitting, ...]:
    """The book's newest sittings, newest first."""
    version = _version(path)
    return _load_sessions(*version, md5) if version else ()


def _version(path: Path) -> tuple[str, int, int] | None:
    if not path.is_file():
        return None
    stat = path.stat()
    return str(path), stat.st_mtime_ns, stat.st_size


# The cache keys include mtime and size, so a newly synced file is picked up immediately.


@lru_cache(maxsize=32)
def _load_overall(path: str, _mtime_ns: int, _size: int, tz_key: str) -> Overall | None:
    tz = ZoneInfo(tz_key)
    try:
        with _open(path) as conn:
            days: dict[date, int] = defaultdict(int)
            # Aggregate per hour in SQL, then map hours to local days (handles DST correctly).
            for hour, seconds in conn.execute(
                "SELECT start_time / 3600, SUM(duration) FROM page_stat_data GROUP BY 1"
            ):
                days[datetime.fromtimestamp(hour * 3600, tz).date()] += seconds or 0
            pages_read = conn.execute(
                "SELECT COUNT(*) FROM (SELECT DISTINCT id_book, page FROM page_stat_data)"
            ).fetchone()[0]
            # A book renamed in KOReader has several rows with one md5. SQLite takes the title,
            # authors and pages from the row with the MAX.
            books = tuple(
                _book_row(row)
                for row in conn.execute(
                    f"""SELECT title, authors, md5, pages, SUM(seconds), SUM(read), MAX(last)
                        FROM (SELECT b.id, b.title, b.authors, b.md5, b.pages,
                                     SUM(p.duration) AS seconds, COUNT(DISTINCT p.page) AS read,
                                     MAX(p.start_time + p.duration) AS last
                              FROM book b JOIN page_stat_data p ON p.id_book = b.id GROUP BY b.id)
                        GROUP BY COALESCE(NULLIF(md5, ''), id)
                        ORDER BY 7 DESC LIMIT {RECENT_BOOKS}"""
                )
            )
    except sqlite3.Error:
        log.warning("Could not read statistics file %s", path, exc_info=True)
        return None
    return Overall(tuple(days.items()), pages_read, books)


@lru_cache(maxsize=8)  # up to MAX_SESSIONS rows each
def _load_sessions(path: str, _mtime_ns: int, _size: int, md5: str) -> tuple[Sitting, ...]:
    """A pause longer than SESSION_GAP since the end of the previous page starts a
    new session. The page count is the one KOReader recorded with that page (it changes with
    the font size), else the book's."""
    try:
        with _open(path) as conn:
            rows = conn.execute(
                f"""WITH reads AS (
                        SELECT p.start_time AS start, p.duration AS duration, p.page AS page,
                               COALESCE(NULLIF(p.total_pages, 0), b.pages, 0) AS total,
                               CASE WHEN p.start_time - MAX(p.start_time + p.duration) OVER (
                                   ORDER BY p.start_time
                                   ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING
                               ) > ? THEN 1 ELSE 0 END AS starts_session
                        FROM page_stat_data p JOIN book b ON b.id = p.id_book
                        WHERE b.md5 = ?
                    ), numbered AS (
                        SELECT *, SUM(starts_session) OVER (
                            ORDER BY start ROWS UNBOUNDED PRECEDING
                        ) AS session
                        FROM reads
                    ), ranked AS (
                        SELECT *, ROW_NUMBER() OVER (
                            PARTITION BY session ORDER BY start DESC
                        ) AS newest
                        FROM numbered
                    )
                    SELECT MIN(start), SUM(duration), MIN(page), MAX(page),
                           MAX(CASE WHEN newest = 1 THEN page END),
                           MAX(CASE WHEN newest = 1 THEN total END)
                    FROM ranked GROUP BY session ORDER BY 1 DESC
                    LIMIT {MAX_SESSIONS}""",
                (SESSION_GAP, md5),
            ).fetchall()
    except sqlite3.Error:
        log.warning("Could not read statistics file %s", path, exc_info=True)
        return ()
    return tuple(Sitting(*(int(value or 0) for value in row)) for row in rows)


@lru_cache(maxsize=256)
def _load_book(path: str, _mtime_ns: int, _size: int, md5: str) -> BookStats | None:
    try:
        with _open(path) as conn:
            row = conn.execute(
                """SELECT MAX(b.title), MAX(b.authors), b.md5, MAX(b.pages), SUM(p.duration),
                          COUNT(DISTINCT p.id_book || ':' || p.page), MAX(p.start_time + p.duration)
                   FROM book b JOIN page_stat_data p ON p.id_book = b.id
                   WHERE b.md5 = ?""",
                (md5,),
            ).fetchone()
    except sqlite3.Error:
        log.warning("Could not read statistics file %s", path, exc_info=True)
        return None
    return _book_row(row) if row and row[4] else None


@contextmanager
def _open(path: str) -> Iterator[sqlite3.Connection]:
    # Read-only and "immutable": never create journals or locks next to KOReader's file.
    uri = f"{Path(path).resolve().as_uri()}?mode=ro&immutable=1"
    with closing(sqlite3.connect(uri, uri=True)) as conn:
        conn.execute("PRAGMA trusted_schema = OFF")
        # Takes the place of the table in all queries. Pages read before 1970 or after 2100 are
        # left out: something else wrote them (milliseconds, say), and they break the dates. The
        # "+" keeps SQLite from searching by time: a book's numbers would take 40 times as long.
        conn.execute(
            """CREATE TEMP VIEW page_stat_data AS SELECT * FROM main.page_stat_data
               WHERE +start_time BETWEEN 0 AND 4102444800
                 AND duration BETWEEN 0 AND 86400"""
        )
        conn.execute("PRAGMA query_only = ON")
        yield conn


def _book_row(row: tuple) -> BookStats:
    title, authors, md5, total_pages, seconds, pages_read, last_read = row
    return BookStats(
        title=title or "Untitled",
        authors=authors or None,
        md5=md5,
        seconds=int(seconds or 0),
        pages_read=int(pages_read or 0),
        total_pages=int(total_pages) if total_pages else None,
        last_read=from_timestamp(last_read or 0),
    )
