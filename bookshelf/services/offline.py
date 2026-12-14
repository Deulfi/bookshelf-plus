"""Books the installed app (PWA) keeps on the device.

The app keeps the books it opened last plus the ones marked with "Send to reader"; the service
worker (``static/sw.js``) does the downloading. Reading done without the server arrives later
(``services/reading.py``).
"""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..formats import READABLE_FORMATS
from ..models import Book, User
from . import library

MAX_OPENED = 10  # most recently opened books the app may ask for
MAX_MARKED = 50  # newest books marked with "Send to reader"


def books_to_keep(db: Session, user: User, opened: list[int]) -> list[library.BookEntry]:
    """Books for the app: those opened last on it, then the newest marked ones."""
    marked = db.scalars(
        select(Book.id)
        .where(
            Book.user_id == user.id,
            Book.device_sync_at.is_not(None),
            Book.format.in_(READABLE_FORMATS),
        )
        .order_by(Book.device_sync_at.desc(), Book.id.desc())
        .limit(MAX_MARKED)
    ).all()
    entries = library.get_entries(db, user, [*opened[:MAX_OPENED], *marked])
    return [e for e in entries if e.book.format in READABLE_FORMATS]
