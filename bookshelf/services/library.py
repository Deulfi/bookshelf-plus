"""The book library: importing, listing, searching, editing and deleting books."""

from __future__ import annotations

import logging
import os
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path, PurePath
from typing import Any, BinaryIO

from sqlalchemy import (
    Select,
    String,
    and_,
    case,
    cast,
    delete,
    func,
    literal_column,
    select,
    update,
)
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, aliased

from ..db import IN_CHUNK, from_timestamp, utcnow
from ..formats import detect_format
from ..models import Book, ReadingProgress, User
from ..storage import Storage
from . import chapters, covers, naming, progress, reading_log
from .hashing import filename_md5, partial_md5
from .metadata import BookMetadata, extract_metadata

logger = logging.getLogger(__name__)

STATUSES = ("all", "unfinished", "reading", "unread", "finished")
SORTS = ("recent", "updated", "title", "author", "last_read")
FINISHED_THRESHOLD = 0.98
# Books with at least this many spine items (≈ chapters) — web novels — are "finished" only
# when the position is in the last chapter, not merely past FINISHED_THRESHOLD by percentage.
LONG_BOOK_SPINE = 50
CONTINUE_READING_LIMIT = 8
_COPY_CHUNK = 1024 * 1024
# Files modified more recently than this are still being written (sync tools, copies).
SETTLE_SECONDS = 10
# A file server's clock can be this many seconds ahead of ours.
CLOCK_DRIFT = 600


class LibraryError(Exception):
    """An import/edit error with a user-facing message."""


class FileError(LibraryError):
    """The disk refused: full, read-only, no permission."""

    def __init__(self, action: str, error: OSError) -> None:
        super().__init__(f"The server could not {action} the file: {error.strerror or error}.")


class DuplicateBookError(LibraryError):
    def __init__(self, book: Book) -> None:
        super().__init__(f"Already in your library as “{book.title}”.")
        self.book = book


@dataclass(frozen=True)
class BookEntry:
    """A book together with its reading progress: the newer one of its two sync records (see
    ``services/progress.py``)."""

    book: Book
    progress: ReadingProgress | None = None
    status: str = "unread"  # "reading", "finished"; computed in SQL (``_status``)
    # Library with grouped series: how many books the series card stands for, and the
    # books just before this one (shown as covers stacked behind it).
    series_count: int = 1
    stack: tuple[Book, ...] = ()

    @property
    def percent(self) -> int:
        return round(self.progress.percentage * 100) if self.progress else 0

    @property
    def last_read(self) -> datetime | None:
        if self.progress is None:
            return None
        return from_timestamp(self.progress.timestamp)


# --- Import -----------------------------------------------------------------------------------


def _supported_format(filename: str) -> str:
    fmt = detect_format(filename)
    if fmt is None:
        raise LibraryError(f"Unsupported file type: {filename}")
    return fmt


def _upload_name(filename: str) -> str:
    """The plain file name of an upload (some clients send a path)."""
    return PurePath(filename.replace("\\", "/")).name[:500] or "upload"


def import_book(
    db: Session,
    storage: Storage,
    user: User,
    filename: str,
    source: BinaryIO,
    *,
    max_bytes: int,
) -> Book:
    filename = _upload_name(filename)
    fmt = _supported_format(filename)

    temp_path = storage.new_temp_path()
    stored_path: str | None = None
    try:
        size = _copy_limited(source, temp_path, max_bytes)
        document_hash = partial_md5(temp_path)
        same_file = select(Book).where(Book.user_id == user.id, Book.partial_md5 == document_hash)
        existing = db.scalar(same_file)
        if existing is not None:
            raise DuplicateBookError(existing)

        metadata = extract_metadata(temp_path, fmt, filename)
        fields = naming.BookFields(
            title=metadata.title or PurePath(filename).stem,
            author=metadata.author,
            series=metadata.series,
            series_index=metadata.series_index,
            language=metadata.language,
            publisher=metadata.publisher,
            original_filename=filename,
        )
        relative = naming.render(storage.naming_pattern, fields, fmt)
        stored_path = storage.store_book(temp_path, user.id, relative)
        book = _register(
            db,
            storage,
            user,
            metadata,
            relative=stored_path,
            fmt=fmt,
            size=size,
            document_hash=document_hash,
            filename=filename,
        )
    except BaseException as error:
        db.rollback()
        if stored_path is not None:
            (storage.library_root(user.id) / stored_path).unlink(missing_ok=True)
        # The same file uploaded twice at once: the other upload was faster.
        if isinstance(error, IntegrityError) and (existing := db.scalar(same_file)):
            raise DuplicateBookError(existing) from None
        if isinstance(error, OSError):
            raise FileError("save", error) from error
        raise
    finally:
        temp_path.unlink(missing_ok=True)
    _add_cover(db, storage, book, metadata.cover)
    return book


def _register(
    db: Session,
    storage: Storage,
    user: User,
    metadata: BookMetadata,
    **file: Any,
) -> Book:
    """Add a book for a file that is in the user's library folder (uploaded or scanned);
    ``file`` is what ``_set_file`` takes."""
    book = Book(
        user_id=user.id,
        title=metadata.title or file["filename"],
        author=metadata.author,
        series=metadata.series,
        series_index=metadata.series_index,
        description=metadata.description,
        language=metadata.language,
        publisher=metadata.publisher,
    )
    _set_file(storage, book, **file)
    db.add(book)
    db.commit()
    return book


def _add_cover(db: Session, storage: Storage, book: Book, data: bytes | None) -> None:
    """Only for a book that is saved: scans delete the covers of books they don't know."""
    if data and covers.save_cover(data, storage.cover_path(book.id)):
        book.has_cover = True
        db.commit()


def _set_file(
    storage: Storage,
    book: Book,
    *,
    relative: str,
    fmt: str,
    size: int,
    document_hash: str,
    filename: str,
) -> chapters.Outline | None:
    """Everything a book's row says about its file, for new books and new versions alike.
    Returns the file's outline."""
    book.file_path = relative
    book.format = fmt
    book.file_size = size
    book.partial_md5 = document_hash
    book.filename_md5 = filename_md5(filename)
    book.original_filename = filename
    outline = chapters.outline_of(storage, book)
    book.spine_length = outline.spine_length if outline else None
    return outline


def replace_file(
    db: Session,
    storage: Storage,
    book: Book,
    filename: str,
    source: BinaryIO,
    *,
    max_bytes: int,
) -> Book:
    """Swap ``book``'s file for a new version of it, e.g. a web novel with new chapters. The
    book keeps its id, metadata, cover and e-reader mark; see ``_switch_to_file``."""
    filename = _upload_name(filename)
    fmt = _supported_format(filename)
    temp_path = storage.new_temp_path()
    try:
        size = _copy_limited(source, temp_path, max_bytes)
        document_hash = partial_md5(temp_path)
        if document_hash == book.partial_md5:
            raise LibraryError("That is the same file this book already has.")
        _check_hash_is_free(db, book, document_hash)
        relative, old_file, new_file = storage.replace_book_file(book, temp_path, fmt)
        try:
            _switch_to_file(
                db,
                storage,
                book,
                relative=relative,
                fmt=fmt,
                size=size,
                document_hash=document_hash,
                filename=filename,
            )
        except Exception:
            if new_file is not None:
                new_file.unlink(missing_ok=True)
            raise
        if old_file is not None:
            try:
                old_file.unlink(missing_ok=True)
            except OSError as error:  # the next scan adds it as a book of its own
                logger.warning("Could not delete %s: %s", old_file, error)
        return book
    except OSError as error:
        db.rollback()
        raise FileError("save", error) from error
    finally:
        temp_path.unlink(missing_ok=True)


def _hash_on_disk(path: Path) -> str:
    if not path.stat().st_size:  # a download that has just begun, a copy to a full disk
        raise LibraryError("The file is empty.")
    return partial_md5(path)


def refresh_from_disk(db: Session, storage: Storage, book: Book, path: Path) -> bool:
    """A scan found ``book``'s file changed in place (a new version copied over it): take over
    its new hash like ``replace_file``. False if it turned out unchanged."""
    document_hash = _hash_on_disk(path)
    size = path.stat().st_size
    if document_hash == book.partial_md5:
        if book.file_size != size:
            book.file_size = size
            db.commit()
        return False
    _check_hash_is_free(db, book, document_hash)
    _switch_to_file(
        db,
        storage,
        book,
        relative=book.file_path,
        fmt=book.format,
        size=size,
        document_hash=document_hash,
        filename=book.original_filename,
    )
    return True


def _check_hash_is_free(db: Session, book: Book, document_hash: str) -> None:
    other = db.scalar(
        select(Book).where(
            Book.user_id == book.user_id, Book.partial_md5 == document_hash, Book.id != book.id
        )
    )
    if other is not None:
        raise DuplicateBookError(other)


def _switch_to_file(db: Session, storage: Storage, book: Book, **file: Any) -> None:
    """Point ``book`` at its new file (``_set_file``) and move everything keyed by the old KOReader
    document IDs (position, web reader and Readest time, sessions) to the new ones, so devices
    that sync the new file continue where the old one was. KOReader's own statistics stay with
    the old file, as they do in KOReader.

    A moved position keeps its place (an XPointer names a file and a paragraph, which a web
    novel's new version still has), but its percentage was measured on the old file: a book
    read to the end at 151 chapters is not finished at 166. So it is measured again."""
    old_ids = (book.partial_md5, book.filename_md5)
    outline = _set_file(storage, book, **file)
    book.file_updated_at = utcnow()
    progress.move_book_progress(db, book, old_ids, outline)
    reading_log.move_document(db, book.user_id, old_ids[0], book.partial_md5)
    db.commit()


def _duplicate_scope(storage: Storage, user: User) -> Select:
    """Books a scanned file is compared with. The shared ingest folder holds every user's
    uploads, so there any user's copy counts; a per-user folder only knows its owner's books."""
    statement = select(Book)
    if storage.ingest_dir is None:
        statement = statement.where(Book.user_id == user.id)
    return statement


def import_from_disk(db: Session, storage: Storage, user: User, path: Path) -> Book:
    """Register a book file that already lives in the user's library folder (no copy)."""
    root = storage.library_root(user.id)
    fmt = _supported_format(path.name)
    relative = path.relative_to(root).as_posix()

    document_hash = _hash_on_disk(path)
    same_file = _duplicate_scope(storage, user).where(Book.partial_md5 == document_hash)
    copies = db.scalars(same_file).all()
    for existing in copies:
        if existing.file_path != relative and storage.find_book_file(existing) is None:
            # The file was moved or renamed outside Bookshelf: follow it instead of leaving
            # a broken entry behind.
            existing.file_path = relative
            db.commit()
            break
    if copies:
        raise DuplicateBookError(copies[0])

    metadata = extract_metadata(path, fmt, path.name)
    book = _register(
        db,
        storage,
        user,
        metadata,
        relative=relative,
        fmt=fmt,
        size=path.stat().st_size,
        document_hash=document_hash,
        filename=path.name,
    )
    _add_cover(db, storage, book, metadata.cover)
    return book


def sync_library(
    db: Session, storage: Storage, user: User, log: Callable[[str], None] | None = None
) -> int:
    """Scan ``user``'s library folder: register new book files in place, and drop entries whose
    file is gone."""
    root = storage.library_root(user.id)
    shared = storage.ingest_dir is not None
    if shared and not root.is_dir():
        return 0  # the shared folder is not mounted: never touch the database then
    root.mkdir(parents=True, exist_ok=True)
    if shared:
        _restore_own_files(db, storage, user, log)
    # Path -> (id, size) of the known books; a different size means a new version was copied
    # over the file. A same-size change is not looked for: that would mean hashing every file.
    # Not other users' books in their own folders: the shared folder's file is a new book then.
    # Two books can have the same path; the newer one is in the shared folder.
    known_paths = {
        row.file_path: (row.id, row.file_size)
        for row in db.execute(
            _duplicate_scope(storage, user)
            .with_only_columns(Book.file_path, Book.id, Book.file_size, Book.user_id)
            .order_by(Book.id)
        )
        if row.user_id == user.id or storage.own_file(row) is None
    }
    imported = 0
    seen_files = 0
    settling = False
    for path in storage.library_files(root):
        if detect_format(path.name) is None:
            continue
        seen_files += 1
        relative = path.relative_to(root).as_posix()
        # Linux allows names that are not valid UTF-8; the database can't store those.
        printable = relative.encode(errors="backslashreplace").decode()
        if printable != relative:
            if log:
                log(f"skipped {printable}: the name is not valid UTF-8, please rename it")
            continue
        if relative in known_paths:
            _refresh_if_changed(db, storage, path, *known_paths[relative], log=log)
            continue
        try:
            if _still_written(path.stat().st_mtime):
                settling = True
                continue  # picked up on the next scan
            book = import_from_disk(db, storage, user, path)
        except DuplicateBookError:
            continue
        except Exception as error:  # one bad file must not stop the scan
            db.rollback()
            if log:
                log(f"skipped {relative}: {error}")
            continue
        imported += 1
        known_paths[relative] = (book.id, book.file_size)
        if log:
            log(f"imported {relative} as #{book.id}")
    _measure_spines(db, storage, user)
    # An empty shared folder usually means an unmounted share, not a deleted library: never
    # prune then. A per-user folder lives in the data dir, so an empty one really is empty.
    # A file too new to be read can be a book that was moved: its entry has to wait for it.
    if (seen_files or not shared) and not settling:
        prune_missing(db, storage, log=log, user=None if shared else user)
    return imported


def _restore_own_files(
    db: Session, storage: Storage, user: User, log: Callable[[str], None] | None
) -> None:
    """Point other users' books back at the file in their own folder: up to version 0.4.19 a scan
    took a file at the same path in the shared folder for a new version of it."""
    others = select(Book.id, Book.user_id, Book.file_path, Book.file_size).where(
        Book.user_id != user.id
    )
    for row in db.execute(others).all():
        own = storage.books_dir / str(row.user_id) / row.file_path
        if os.path.isfile(own):  # own.is_file() fails for a name that is too long
            _refresh_if_changed(db, storage, own, row.id, row.file_size, log=log)


def _measure_spines(db: Session, storage: Storage, user: User) -> None:
    """Fill in the spine length of EPUBs scanned by versions that didn't (0 if a file can't be
    read, so it isn't tried again): each file is opened once, on the first scan after updating."""
    missing = _duplicate_scope(storage, user).where(
        Book.format == "epub", Book.spine_length.is_(None)
    )
    columns = (Book.id, Book.user_id, Book.file_path, Book.file_size)
    for row in db.execute(missing.with_only_columns(*columns)).all():
        path = storage.find_book_file(row)
        if path is None:
            continue  # prune_missing deals with it
        outline = chapters.outline_of_path(path)
        # Not an edit, so ``updated_at`` stays (it is in cover URLs and feeds).
        db.execute(
            update(Book)
            .where(Book.id == row.id, Book.file_path == row.file_path)
            .values(spine_length=outline.spine_length if outline else 0, updated_at=Book.updated_at)
            .execution_options(synchronize_session=False)
        )
        db.commit()  # opening the next file can take long: don't keep others from writing


def _still_written(modified: float) -> bool:
    """True if a file with this date may not be complete yet. Dates further in the future come from
    USB sticks and servers in another time zone; waiting for those could take hours or years."""
    return -CLOCK_DRIFT < time.time() - modified < SETTLE_SECONDS


def _refresh_if_changed(
    db: Session,
    storage: Storage,
    path: Path,
    book_id: int,
    size: int,
    *,
    log: Callable[[str], None] | None,
) -> None:
    try:
        stat = path.stat()
        if stat.st_size == size or _still_written(stat.st_mtime):
            return
        book = db.get(Book, book_id)
        if book is None:
            return
        if storage.own_file(book) not in (None, path):
            if log:
                log(f"skipped {book.file_path}: books/{book.user_id} has another file at this path")
        elif refresh_from_disk(db, storage, book, path) and log:
            log(f"updated #{book.id} “{book.title}”: the file changed ({book.file_path})")
    except Exception as error:  # one bad file must not stop the scan
        db.rollback()
        if log:
            log(f"skipped the new version of {path.name}: {error}")


def prune_missing(
    db: Session,
    storage: Storage,
    log: Callable[[str], None] | None = None,
    user: User | None = None,
) -> int:
    """Delete database entries (and covers) whose book file no longer exists on disk;
    only ``user``'s books when given."""
    shared = storage.ingest_dir
    if user is None and shared is not None and not _has_books(storage, shared):
        return 0  # library folder missing or empty: could be an unmounted share
    # Libraries can be large: stream only the columns needed to find the file (plain rows, no
    # ORM objects), then delete the few missing entries.
    statement = select(Book.id, Book.user_id, Book.title, Book.file_path, Book.file_size)
    if user is not None:
        statement = statement.where(Book.user_id == user.id)
    missing: list[tuple[int, str, str]] = []  # id, path, log message
    for row in db.execute(statement.execution_options(yield_per=500)):
        # Only names scans never look at (".stfolder" imported before it was skipped) count
        # here. A book hidden by an ignore pattern stays: a mistyped pattern must not delete
        # entries (and their edited metadata) of files that are still there.
        if storage.is_hidden(row.file_path):
            reason = "hidden folder"
        elif storage.find_book_file(row) is None:  # reads user_id, file_path and file_size
            reason = "file is gone"
        else:
            continue
        message = f"removed #{row.id} “{row.title}”: {reason} ({row.file_path})"
        missing.append((row.id, row.file_path, message))
    removed = 0
    for book_id, file_path, message in missing:
        # An edit may have moved the file since the check: the entry then has another path.
        gone = db.execute(delete(Book).where(Book.id == book_id, Book.file_path == file_path))
        if gone.rowcount:
            removed += 1
            if log:
                log(message)
    db.commit()
    storage.remove_orphan_covers(db)
    return removed


def _has_books(storage: Storage, folder: Path) -> bool:
    if not folder.is_dir():
        return False
    return any(detect_format(p.name) is not None for p in storage.library_files(folder))


def _copy_limited(source: BinaryIO, target: Path, max_bytes: int) -> int:
    size = 0
    with target.open("wb") as out:
        while chunk := source.read(_COPY_CHUNK):
            size += len(chunk)
            if size > max_bytes:
                raise LibraryError(f"File is larger than {max_bytes // (1024 * 1024)} MB.")
            out.write(chunk)
    if size == 0:
        raise LibraryError("The file is empty.")
    return size


# --- Queries ----------------------------------------------------------------------------------
#
# All filtering, sorting and paging happens in SQL, so the cost of a page stays constant no
# matter how large the library is. KOReader may report progress under the content hash or the
# file name hash of a book, so both are joined and the most recent record wins.

_by_hash = aliased(ReadingProgress, name="progress_by_hash")
_by_name = aliased(ReadingProgress, name="progress_by_name")
_name_is_newer = _by_name.timestamp > func.coalesce(_by_hash.timestamp, -1)
_percentage = case((_name_is_newer, _by_name.percentage), else_=_by_hash.percentage)
_last_read = case((_name_is_newer, _by_name.timestamp), else_=_by_hash.timestamp)
_progress = case((_name_is_newer, _by_name.progress), else_=_by_hash.progress)
# A long book (web novel) is "finished" only in its last spine item, not at a fixed percentage;
# ``spine_index`` is a SQLite function registered in db.py (NULL for unparseable positions).
_long_unfinished = and_(
    Book.spine_length >= LONG_BOOK_SPINE,
    func.spine_index(_progress) < Book.spine_length - 1,
)
_status = case(
    (func.coalesce(_percentage, 0) <= 0, "unread"),
    (and_(_percentage >= FINISHED_THRESHOLD, _long_unfinished), "reading"),
    (_percentage >= FINISHED_THRESHOLD, "finished"),
    else_="reading",
)
_ENTRY = (Book, _by_hash, _by_name, _status)  # what a BookEntry is made of
_search_text = func.casefold(
    Book.title + " " + func.coalesce(Book.author, "") + " " + func.coalesce(Book.series, "")
)
_file_date = func.coalesce(Book.file_updated_at, Book.created_at)  # newest version, or added
_ORDER_BY = {
    "recent": (Book.created_at.desc(), Book.id.desc()),
    "updated": (_file_date.desc(), Book.id.desc()),
    "title": (func.casefold(Book.title), Book.id),
    "author": (
        Book.author_sort.is_(None),
        Book.author_sort,
        func.casefold(func.coalesce(Book.series, "")),
        func.coalesce(Book.series_index, 0),
        func.casefold(Book.title),
        Book.id,
    ),
    "last_read": (_last_read.desc().nulls_last(), Book.created_at.desc(), Book.id.desc()),
    # Most recently marked first: KOReader's OPDS sync expects the newest entry at the top.
    "device": (Book.device_sync_at.desc().nulls_last(), Book.id.desc()),
}


@dataclass(frozen=True)
class BookPage:
    entries: list[BookEntry]
    has_more: bool


def _scoped(statement: Select, user: User, text: str = "") -> Select:
    """Join reading progress, restrict to ``user``'s books and apply the search ``text``."""
    statement = (
        statement.outerjoin(
            _by_hash, and_(_by_hash.user_id == Book.user_id, _by_hash.document == Book.partial_md5)
        )
        .outerjoin(
            _by_name, and_(_by_name.user_id == Book.user_id, _by_name.document == Book.filename_md5)
        )
        .where(Book.user_id == user.id)
    )
    for term in text.casefold().split():
        statement = statement.where(_search_text.contains(term, autoescape=True))
    return statement


def _entries(db: Session, statement: Select) -> list[BookEntry]:
    entries = []
    for book, by_hash, by_name, status in db.execute(statement):
        entries.append(BookEntry(book, progress.newest(by_hash, by_name), status))
    return entries


def find_books(
    db: Session,
    user: User,
    *,
    text: str = "",
    status: str = "all",
    sort: str = "recent",
    device_only: bool = False,
    group_series: bool = False,
    limit: int = 60,
    offset: int = 0,
) -> BookPage:
    """One page of ``user``'s books matching the search ``text`` and reading ``status``.

    ``device_only`` restricts the result to books marked for syncing to e-readers;
    ``group_series`` shows each series as one entry (see ``_find_grouped``).
    """

    def apply(statement: Select) -> Select:
        if status == "unfinished":
            statement = statement.where(_status != "finished")
        elif status in STATUSES and status != "all":
            statement = statement.where(_status == status)
        if device_only:
            statement = statement.where(Book.device_sync_at.is_not(None))
        return statement

    if group_series:
        return _find_grouped(db, user, text, apply, sort, limit, offset)
    statement = apply(_scoped(select(*_ENTRY), user, text))
    statement = statement.order_by(*_ORDER_BY.get(sort, _ORDER_BY["recent"]))
    # Fetch one extra row to know whether another page exists without a COUNT query.
    entries = _entries(db, statement.limit(limit + 1).offset(offset))
    return BookPage(entries[:limit], has_more=len(entries) > limit)


# --- Series grouped into one card ----------------------------------------------------------------
#
# Each series becomes one entry: its book with the highest number (the newest volume), with the
# number of books and the two before it for the stacked covers. Books without a series stay
# single. Search, status and device filters apply to the books first, so "Unread" shows series
# that have unread books. Window functions keep this in SQL, one page at a time.

STACK_DEPTH = 2  # covers shown behind a series card


def _series_key():
    """Partition key: the series (case-insensitive), or the book itself without one."""
    # Constants as SQL text, here and in ``in_series``: with parameters SQLite can't tell that the
    # windows below share one order, and sorts all books again for each of them.
    hash_sign = literal_column("'#'", String)
    return func.coalesce(func.casefold(Book.series), hash_sign + cast(Book.id, String))


def _find_grouped(
    db: Session,
    user: User,
    text: str,
    apply: Callable[[Select], Select],
    sort: str,
    limit: int,
    offset: int,
) -> BookPage:
    part = _series_key()
    in_series = (func.coalesce(Book.series_index, literal_column("0")).desc(), Book.id.desc())
    inner = _scoped(
        select(
            Book.id.label("book_id"),
            func.row_number().over(partition_by=part, order_by=in_series).label("rank"),
            func.count().over(partition_by=part).label("size"),
            func.max(Book.created_at).over(partition_by=part).label("added"),
            func.max(_file_date).over(partition_by=part).label("updated"),
            func.max(_last_read).over(partition_by=part).label("read"),
            *(
                func.lead(Book.id, n).over(partition_by=part, order_by=in_series).label(f"prev{n}")
                for n in range(1, STACK_DEPTH + 1)
            ),
        ).select_from(Book),
        user,
        text,
    )
    inner = apply(inner).subquery("grouped")
    order = {
        "recent": (inner.c.added.desc(), Book.id.desc()),
        "updated": (inner.c.updated.desc(), Book.id.desc()),
        "title": (func.casefold(func.coalesce(Book.series, Book.title)), Book.id),
        "last_read": (inner.c.read.desc().nulls_last(), inner.c.added.desc(), Book.id.desc()),
    }
    statement = (
        _scoped(
            select(
                *_ENTRY,
                inner.c.size,
                *(inner.c[f"prev{n}"] for n in range(1, STACK_DEPTH + 1)),
            ),
            user,
        )
        .join(inner, inner.c.book_id == Book.id)
        .where(inner.c.rank == 1)
        .order_by(*order.get(sort, _ORDER_BY.get(sort, _ORDER_BY["recent"])))
        .limit(limit + 1)
        .offset(offset)
    )
    rows = db.execute(statement).all()
    stack_ids = {i for row in rows for i in row[5:] if i is not None}
    stacked: dict[int, Book] = {}
    if stack_ids:
        query = select(Book).where(Book.user_id == user.id, Book.id.in_(stack_ids))
        stacked = {book.id: book for book in db.scalars(query)}
    entries = []
    for book, by_hash, by_name, status, size, *previous in rows:
        latest = progress.newest(by_hash, by_name)
        stack = tuple(stacked[i] for i in previous if i in stacked)
        entries.append(BookEntry(book, latest, status, series_count=size, stack=stack))
    return BookPage(entries[:limit], has_more=len(entries) > limit)


def series_books(db: Session, user: User, book: Book, limit: int = 200) -> list[BookEntry]:
    """The books of ``book``'s series in reading order (by number, then title)."""
    if not book.series:
        return []
    statement = (
        _scoped(select(*_ENTRY), user)
        .where(func.casefold(Book.series) == func.casefold(book.series))
        .order_by(
            Book.series_index.is_(None), Book.series_index, func.casefold(Book.title), Book.id
        )
        .limit(limit)
    )
    return _entries(db, statement)


def count_by_status(db: Session, user: User, text: str = "") -> dict[str, int]:
    statement = _scoped(select(_status, func.count(Book.id)).select_from(Book), user, text)
    counts = dict.fromkeys(STATUSES, 0)
    for status, count in db.execute(statement.group_by(_status)):
        counts[status] = count
        counts["all"] += count
    counts["unfinished"] = counts["all"] - counts["finished"]
    return counts


def count_device_books(db: Session, user: User, text: str = "") -> int:
    """Number of books marked for e-reader sync (matching the search ``text``)."""
    statement = _scoped(select(func.count(Book.id)).select_from(Book), user, text)
    return db.scalar(statement.where(Book.device_sync_at.is_not(None))) or 0


def has_updated_books(db: Session, user: User) -> bool:
    """Whether any book's file was replaced by a new version: only then "updated" differs from
    "recent"."""
    updated = select(Book.id).where(Book.user_id == user.id, Book.file_updated_at.is_not(None))
    return db.scalar(updated.limit(1)) is not None


def continue_reading(db: Session, user: User) -> list[BookEntry]:
    return find_books(
        db, user, status="reading", sort="last_read", limit=CONTINUE_READING_LIMIT
    ).entries


def books_by_document(db: Session, user: User, documents: list[str]) -> dict[str, Book]:
    """``user``'s books keyed by partial MD5 (KOReader's document id), for the given ids."""
    wanted = sorted(set(documents))
    found: dict[str, Book] = {}
    # In chunks: a KOReader statistics database can list more books than SQLite takes as
    # parameters in one statement.
    for start in range(0, len(wanted), IN_CHUNK):
        chunk = wanted[start : start + IN_CHUNK]
        books = db.scalars(select(Book).where(Book.user_id == user.id, Book.partial_md5.in_(chunk)))
        found.update((book.partial_md5, book) for book in books)
    return found


def get_entries(db: Session, user: User, book_ids: list[int]) -> list[BookEntry]:
    """``user``'s books among ``book_ids`` in that order, each once, in one query."""
    statement = _scoped(select(*_ENTRY), user).where(Book.id.in_(book_ids))
    found = {entry.book.id: entry for entry in _entries(db, statement)}
    return [found[book_id] for book_id in dict.fromkeys(book_ids) if book_id in found]


def get_entry(db: Session, user: User, book_id: int) -> BookEntry | None:
    entries = get_entries(db, user, [book_id])
    return entries[0] if entries else None


# --- Mutations --------------------------------------------------------------------------------


def update_metadata(db: Session, storage: Storage, book: Book, **changes: object) -> None:
    # What the naming pattern makes of the book before the edit.
    layout_before = storage.book_relative_path(book)
    title = str(changes.pop("title", "") or "").strip()
    if title:
        book.title = title[:500]
    for field in ("author", "series", "language", "publisher", "description"):
        if field in changes:
            value = str(changes[field] or "").strip()
            setattr(book, field, value or None)
    if "series_index" in changes:
        book.series_index = changes["series_index"]  # type: ignore[assignment]
    # Files are only moved when the edit changed a value the naming pattern uses: a book
    # registered in place keeps its own layout (another tool may manage that folder) through any
    # other edit, and so does a book stored under an earlier pattern.
    wanted = storage.book_relative_path(book)
    if wanted == layout_before:
        wanted = book.file_path
    move_and_commit(db, storage, book, wanted, must_move=False)


def move_and_commit(
    db: Session, storage: Storage, book: Book, wanted: str, *, must_move: bool = True
) -> bool:
    """Move ``book``'s file to ``wanted`` (if it isn't there) and commit, together with any other
    pending change; the file goes back if the commit fails. False if the file is missing.
    Without ``must_move``, a file that can't be moved (read-only folder, open on Windows) stays
    where it is and the other changes are still saved."""
    old_path = book.file_path
    # Lock the database before an edit moves the file: prune_missing then can't delete the entry
    # between the move and the commit.
    db.flush()
    try:
        final = storage.move_book(book, wanted) if wanted != old_path else old_path
    except OSError as error:
        if must_move:
            raise
        logger.warning("Could not move %s to %s: %s", old_path, wanted, error)
        final = old_path
    if final is not None:
        book.file_path = final
    try:
        db.commit()
    except BaseException:
        db.rollback()
        if final is not None and final != old_path:
            book.file_path = final  # in memory only: lets move_book find the moved file
            storage.move_book(book, old_path)
            db.rollback()
        raise
    return final is not None


def replace_cover(db: Session, storage: Storage, book: Book, data: bytes) -> None:
    if not covers.save_cover(data, storage.cover_path(book.id)):
        raise LibraryError("The cover image could not be read.")
    book.has_cover = True
    book.updated_at = utcnow()  # changes the cover URL, so browsers fetch the new image
    db.commit()


def set_device_sync(db: Session, book: Book, enabled: bool) -> None:
    """Mark or unmark a book for syncing to e-readers via the OPDS sync feed."""
    if enabled and book.device_sync_at is None:
        book.device_sync_at = utcnow()
    elif not enabled:
        book.device_sync_at = None
    db.commit()


def delete_book(db: Session, storage: Storage, book: Book) -> None:
    try:
        storage.delete_book_files(book)
    except OSError as error:
        raise FileError("delete", error) from error
    db.delete(book)
    db.commit()
