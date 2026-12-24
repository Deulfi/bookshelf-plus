"""Reading progress records as stored by the KOReader sync protocol.

Devices name a book by a document ID: the hash of its content or, if KOReader is set to match by
file name, the hash of its name. So a book can have two records, and the newer one is its
progress. Device routes use ``get_progress``/``save_progress`` with the ID they were given;
everything that starts from a book uses ``BookEntry.progress`` and the ``*_book_progress``
functions here, which take care of both."""

from __future__ import annotations

import time

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..models import Book, ReadingProgress
from ..storage import Storage
from . import chapters


def get_progress(db: Session, user_id: int, document: str) -> ReadingProgress | None:
    return db.get(ReadingProgress, (user_id, document))


def save_progress(
    db: Session,
    user_id: int,
    document: str,
    *,
    progress: str,
    percentage: float,
    device: str,
    device_id: str,
    timestamp: int | None = None,
) -> ReadingProgress:
    """Store a position; ``timestamp`` is when it was read, if not just now."""
    values = {
        "progress": progress,
        "percentage": min(max(percentage, 0.0), 1.0),
        "device": device[:200],
        "device_id": device_id[:200],
        "timestamp": int(time.time()) if timestamp is None else timestamp,
    }
    record = get_progress(db, user_id, document)
    if record is None:
        try:
            with db.begin_nested():
                record = ReadingProgress(user_id=user_id, document=document, **values)
                db.add(record)
        except IntegrityError:  # two first positions at once: the other request was faster
            record = get_progress(db, user_id, document)
            if record is None:
                raise
    for name, value in values.items():
        setattr(record, name, value)
    db.commit()
    return record


# --- A book's progress (both records) ----------------------------------------------------------


def newest(
    by_hash: ReadingProgress | None, by_name: ReadingProgress | None
) -> ReadingProgress | None:
    """The record that counts (in SQL: ``library._name_is_newer``)."""
    if by_hash is None or by_name is None:
        return by_hash or by_name
    return by_name if by_name.timestamp > by_hash.timestamp else by_hash


def save_book_progress(
    db: Session,
    book: Book,
    *,
    progress: str,
    percentage: float,
    device: str,
    device_id: str,
    timestamp: int | None = None,
) -> ReadingProgress:
    """Store a position of ``book``. A device that matches by file name gets it too: its record
    is updated if there is one, unless another book has the same file name."""
    timestamp = int(time.time()) if timestamp is None else timestamp
    documents = [book.partial_md5]
    if get_progress(db, book.user_id, book.filename_md5) is not None and not db.scalar(
        select(Book.id)
        .where(
            Book.user_id == book.user_id,
            Book.filename_md5 == book.filename_md5,
            Book.id != book.id,
        )
        .limit(1)
    ):
        documents.insert(0, book.filename_md5)
    for document in documents:
        record = save_progress(
            db,
            book.user_id,
            document,
            progress=progress,
            percentage=percentage,
            device=device,
            device_id=device_id,
            timestamp=timestamp,
        )
    return record


def delete_book_progress(db: Session, book: Book) -> None:
    """Forget the progress: the book becomes unread."""
    for document in (book.partial_md5, book.filename_md5):
        record = get_progress(db, book.user_id, document)
        if record is not None:
            db.delete(record)
    db.commit()


def move_book_progress(
    db: Session, book: Book, old_ids: tuple[str, str], outline: chapters.Outline | None
) -> None:
    """``book`` has a new file: carry its records over from ``old_ids`` (content, name) and
    measure their percentages again on the new file's ``outline``. A record the new file already
    had is left alone. Does not commit."""
    for old, new in zip(old_ids, (book.partial_md5, book.filename_md5), strict=True):
        if old == new:  # the new version has the same file name
            record = get_progress(db, book.user_id, new)
        else:
            record = _move_progress(db, book.user_id, old, new)
        if record is not None and outline is not None:
            fraction = chapters.fraction_of(outline, record.progress)
            if fraction is not None:
                record.percentage = fraction


def _move_progress(db: Session, user_id: int, old: str, new: str) -> ReadingProgress | None:
    """Carry a position over to another document ID (a book's file was replaced). If the new
    file already has a position (read on a device before it was replaced here), the newer one
    wins. Returns the record that was moved, if any."""
    record = get_progress(db, user_id, old)
    if record is None:
        return None
    current = get_progress(db, user_id, new)
    if current is not None and current.timestamp >= record.timestamp:
        db.delete(record)
        return None
    if current is not None:
        db.delete(current)
        db.flush()
    record.document = new
    return record


# --- Editing progress by hand (book page) ----------------------------------------------------

MANUAL_DEVICE = "Bookshelf (edited)"
MANUAL_DEVICE_ID = "bookshelf-book-page"


class ProgressError(Exception):
    """Invalid manual progress, with a user-facing message."""


def set_manual_progress(
    db: Session,
    storage: Storage,
    book: Book,
    *,
    percent: float | None = None,
    chapter: int | None = None,
) -> ReadingProgress:
    """Set ``book``'s progress to a percentage (0–100) or to the start of a chapter. Values
    out of range are capped. Chapter 0 means nothing read yet (0%), the last chapter means
    the book is finished (100%).

    The record is shared with KOReader, Readest and the web reader, so the position is written
    in their format where possible: a KOReader XPointer for EPUBs, a page number for PDFs.
    Other formats only get the percentage; readers then fall back to it.
    """
    outline = chapters.outline_of(storage, book)
    if chapter is not None:
        if outline is None:
            raise ProgressError("This book has no chapters to choose from.")
        chapter = min(max(chapter, 0), outline.chapter_total)
        if 0 < chapter < outline.chapter_total:
            position, fraction = chapters.chapter_position(outline, chapter)
        else:
            fraction = 1.0 if chapter else 0.0
            position = _position_at(storage, book, outline, fraction)
    elif percent is not None:
        fraction = min(max(percent, 0.0), 100.0) / 100
        position = _position_at(storage, book, outline, fraction)
    else:
        raise ProgressError("Enter a percentage or a chapter.")
    return save_book_progress(
        db,
        book,
        progress=position,
        percentage=fraction,
        device=MANUAL_DEVICE,
        device_id=MANUAL_DEVICE_ID,
    )


def _position_at(
    storage: Storage, book: Book, outline: chapters.Outline | None, fraction: float
) -> str:
    if outline is not None:
        return chapters.position_at(outline, fraction)
    if book.format == "pdf":
        pages = _pdf_pages(storage, book)
        if pages:
            return str(min(pages, max(1, round(fraction * pages))))
    return ""


def _pdf_pages(storage: Storage, book: Book) -> int | None:
    path = storage.find_book_file(book)
    if path is None:
        return None
    try:
        from pypdf import PdfReader  # imported on first use: it takes about 6 MB of memory

        return len(PdfReader(path).pages)
    except Exception:  # pypdf raises many types for damaged files
        return None
