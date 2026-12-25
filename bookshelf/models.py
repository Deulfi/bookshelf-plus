"""SQLAlchemy ORM models. Schema changes require a new Alembic migration (see CLAUDE.md)."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import ForeignKey, Index, String, Text, UniqueConstraint, false
from sqlalchemy.orm import Mapped, mapped_column, relationship, validates

from .db import Base, utcnow


def author_sort_key(author: str | None) -> str | None:
    """Sort key for the first author: "Jane Austen" -> "austen, jane".

    Names already written as "Last, First" are kept. Multiple authors are joined with " & ".
    """
    first = (author or "").split(" & ")[0].strip()
    if not first:
        return None
    if "," not in first and " " in first:
        given, surname = first.rsplit(" ", 1)
        first = f"{surname}, {given}"
    return first.casefold()


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(primary_key=True)
    username: Mapped[str] = mapped_column(String(64), unique=True)
    # bcrypt(md5(password)) – verifies both web logins and KOReader's md5-based sync key.
    password_hash: Mapped[str] = mapped_column(String(100))
    is_admin: Mapped[bool] = mapped_column(default=False)
    # Library view: show each series as one stacked card (the "Series" switch).
    group_series: Mapped[bool] = mapped_column(default=False, server_default=false())
    # Library view: the reading status filter last chosen (``library.STATUSES``).
    library_status: Mapped[str] = mapped_column(String(16), default="all", server_default="all")
    created_at: Mapped[datetime] = mapped_column(default=utcnow)

    books: Mapped[list[Book]] = relationship(
        back_populates="owner", cascade="all, delete-orphan", passive_deletes=True
    )


class AuthSession(Base):
    """A browser login session. Only a SHA-256 digest of the cookie token is stored."""

    __tablename__ = "sessions"

    token_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    expires_at: Mapped[datetime]

    user: Mapped[User] = relationship()


class Book(Base):
    __tablename__ = "books"
    __table_args__ = (
        UniqueConstraint("user_id", "partial_md5"),
        Index("ix_books_user_recent", "user_id", "created_at", "id"),  # default library order
        Index("ix_books_user_file_updated", "user_id", "file_updated_at"),
        # Never give a deleted book's id to a new one: KOReader's catalog sync and open reader
        # pages would take the new book for the old.
        {"sqlite_autoincrement": True},
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)

    title: Mapped[str] = mapped_column(String(500))
    author: Mapped[str | None] = mapped_column(String(500))
    # Derived from ``author`` (see ``author_sort_key``), kept in sync automatically.
    author_sort: Mapped[str | None] = mapped_column(String(500))
    series: Mapped[str | None] = mapped_column(String(500))
    series_index: Mapped[float | None]
    description: Mapped[str | None] = mapped_column(Text)
    language: Mapped[str | None] = mapped_column(String(20))
    publisher: Mapped[str | None] = mapped_column(String(300))

    format: Mapped[str] = mapped_column(String(10))
    original_filename: Mapped[str] = mapped_column(String(500))
    file_path: Mapped[str] = mapped_column(String(500))  # relative to the library root
    file_size: Mapped[int]
    # KOReader document identifiers: "binary" (partial MD5 of the file) and "filename" (MD5).
    partial_md5: Mapped[str] = mapped_column(String(32), index=True)
    filename_md5: Mapped[str] = mapped_column(String(32), index=True)
    has_cover: Mapped[bool] = mapped_column(default=False)
    # Number of spine items (≈ chapters) in an EPUB; lets long books (web novels) be marked
    # "finished" only in the last chapter, not at a fixed percentage. None until computed.
    spine_length: Mapped[int | None]
    # When the book was marked for syncing to e-readers (OPDS /opds/sync); None = not marked.
    device_sync_at: Mapped[datetime | None]
    # When the file was last replaced by a new version (new chapters); None = never.
    file_updated_at: Mapped[datetime | None]

    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(default=utcnow, onupdate=utcnow)

    owner: Mapped[User] = relationship(back_populates="books")

    @validates("author")
    def _sync_author_sort(self, _key: str, author: str | None) -> str | None:
        self.author_sort = author_sort_key(author)
        return author


class ReaderProfile(Base):
    """Values chosen in the browser reader's settings panel (see ``services/reader_config.py``).
    The user's configuration override is a file: ``<data_dir>/reader/users/<username>.json``."""

    __tablename__ = "reader_profiles"

    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    # JSON object: the values chosen in the reader's settings panel (theme, font size, ...).
    prefs: Mapped[str] = mapped_column(Text, default="{}")
    updated_at: Mapped[datetime] = mapped_column(default=utcnow, onupdate=utcnow)


class WebReadingTime(Base):
    """Seconds read in the browser reader or Readest, per book and hour. Merged with KOReader's
    ``statistics.sqlite3`` on the stats pages (see ``services/reading_stats.py``)."""

    __tablename__ = "web_reading_time"

    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    # The book's partial MD5, like ReadingProgress.document and KOReader's ``book.md5``.
    document: Mapped[str] = mapped_column(String(32), primary_key=True)
    hour: Mapped[int] = mapped_column(primary_key=True)  # unix seconds, start of the hour
    seconds: Mapped[int] = mapped_column(default=0)
    last_read: Mapped[int] = mapped_column(default=0)  # unix seconds of the latest addition


class ReadingSession(Base):
    """One sitting in the browser reader or in Readest (pauses under ``reading_log.SESSION_GAP``
    continue it), for the book page's session log. KOReader's sessions come from its statistics
    file."""

    __tablename__ = "reading_sessions"
    __table_args__ = (Index("ix_reading_sessions_book", "user_id", "document", "ended_at"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    document: Mapped[str] = mapped_column(String(32))  # the book's partial MD5
    device: Mapped[str] = mapped_column(String(200), default="")
    device_id: Mapped[str] = mapped_column(String(200), default="")
    started_at: Mapped[int]  # unix seconds
    ended_at: Mapped[int]
    seconds: Mapped[int] = mapped_column(default=0)  # active reading time, not ended - started
    start_fraction: Mapped[float] = mapped_column(default=0.0)
    end_fraction: Mapped[float] = mapped_column(default=0.0)
    # Where the session started (same format as end_position), for its first chapter; empty
    # for sessions from Readest and from before this was recorded (the fraction is used then).
    start_position: Mapped[str] = mapped_column(Text, default="")
    # Where the session ended (XPointer or CFI, as in ReadingProgress), to resume there.
    end_position: Mapped[str] = mapped_column(Text, default="")


class PageStatEvent(Base):
    """One page view pushed by another app (Readest's BookOrbit integration), like a row of
    KOReader's ``page_stat_data``. Kept so a re-sent event is not counted twice; its time is
    added to ``WebReadingTime`` and ``ReadingSession`` when it first arrives."""

    __tablename__ = "page_stat_events"

    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    document: Mapped[str] = mapped_column(String(32), primary_key=True)  # partial MD5
    start_time: Mapped[int] = mapped_column(primary_key=True)  # unix seconds
    page: Mapped[int] = mapped_column(primary_key=True)
    duration: Mapped[int] = mapped_column(default=0)
    total_pages: Mapped[int] = mapped_column(default=0)


class ReadingReport(Base):
    """A report of the web reader that was counted, by the key the browser gave it. Kept for a
    while (``reading_log.REPORTS_KEPT``) so a re-sent one is not counted twice."""

    __tablename__ = "reading_reports"

    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    received_at: Mapped[int] = mapped_column(index=True)  # unix seconds


class ReadingProgress(Base):
    """Progress as reported by KOReader, keyed by its document hash (not by book id)."""

    __tablename__ = "reading_progress"

    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    document: Mapped[str] = mapped_column(String(128), primary_key=True)
    progress: Mapped[str] = mapped_column(Text, default="")
    percentage: Mapped[float] = mapped_column(default=0.0)
    device: Mapped[str] = mapped_column(String(200), default="")
    device_id: Mapped[str] = mapped_column(String(200), default="")
    timestamp: Mapped[int]  # unix seconds, as KOReader expects


class WebnovelImport(Base):
    """A web novel fetched from a remote lncrawl server (see ``services/webnovels.py``).

    Tracks one crawl/render while it runs (shown with a status banner and log in the
    Webnovels tab) and, once an EPUB has been imported, links to the resulting ``Book`` so
    it can be refreshed with new chapters later. ``book_id`` is null until the first import
    finishes; a refresh reuses the same row. Deleting the book removes this row too."""

    __tablename__ = "webnovel_imports"
    __table_args__ = (
        UniqueConstraint("book_id"),
        Index("ix_webnovel_imports_user", "user_id", "created_at", "id"),
        # A removed import may still be downloading: its id must not come back for the next one.
        {"sqlite_autoincrement": True},
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    book_id: Mapped[int | None] = mapped_column(ForeignKey("books.id", ondelete="CASCADE"))
    source_url: Mapped[str] = mapped_column(String(1000))
    # lncrawl's novel id, learned once the crawl (fetch-novels) succeeds; needed to refresh.
    novel_id: Mapped[str | None] = mapped_column(String(64))
    # The lncrawl job currently being polled, if any.
    job_id: Mapped[str | None] = mapped_column(String(64))
    state: Mapped[str] = mapped_column(String(16), default="running")  # or ready, failed, canceled
    stage: Mapped[str] = mapped_column(String(16), default="fetch")  # see services/webnovels.py
    title: Mapped[str] = mapped_column(String(500), default="")
    message: Mapped[str] = mapped_column(String(500), default="")
    log: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(default=utcnow, onupdate=utcnow)
