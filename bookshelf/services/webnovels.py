"""Web novels: fetched by a remote lncrawl server (``services/lncrawl.py``) and kept up to date.

Bookshelf treats a web novel as a file like any other: lncrawl crawls a source URL and renders an
EPUB, which goes to ``library.import_book`` (new novel) or ``library.replace_file`` (refresh with
new chapters) exactly as an upload would. Nothing about Bookshelf's file-based model, KOReader
sync or OPDS changes.
"""

from __future__ import annotations

import contextlib
import threading
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path
from typing import BinaryIO
from urllib.parse import urlsplit

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..db import utcnow
from ..models import Book, User, WebnovelImport
from ..storage import Storage
from . import chapters, library
from .lncrawl import (
    Job,
    JobStatus,
    WebnovelClient,
    WebnovelError,
    WebnovelUnavailable,
)

MAX_URL_LENGTH = 500  # the URL is stored as the title until lncrawl reports the real one
_ALREADY_LINKED = "This book is already linked to a web source."
Later = Callable[..., None]  # later(function, *args)

# A web novel runs through its lncrawl jobs entirely in that server; Bookshelf tracks one
# WebnovelImport row and advances it a step at a time, driven by the Webnovels tab polling
# ``advance`` (once when the tab loads, then every few seconds). No background threads: each poll
# is a quick request that checks the current job and, when it finishes, either starts the next
# one or imports the finished EPUB. Loading the tab itself never waits for lncrawl.
#
# Stages (``WebnovelImport.stage``), each one lncrawl job:
#   fetch   a new novel: crawl it with all chapters, then -> render
#   render  build the EPUB, then import it
#   link    an existing book: read only the novel's details and chapter list, then -> update,
#           so chapters lncrawl already has are not crawled again
#   update  fetch-latest: missing chapters and a fresh EPUB, then import it

_LOG_LINES = 60
_LOG_CHARS = 6000
LOST_CONTACT_LIMIT = timedelta(hours=24)


def _clean_url(url: str | None) -> str:
    """The trimmed source URL, or a user-facing error if it is not a usable http(s) address."""
    text = (url or "").strip()
    if not text:
        raise WebnovelError("Enter a novel URL.")
    try:
        parts = urlsplit(text)
        usable = parts.scheme in ("http", "https") and parts.netloc
    except ValueError:  # "http://[abc"
        usable = False
    if not usable:
        raise WebnovelError("Enter a web address starting with http:// or https://.")
    if len(text) > MAX_URL_LENGTH:
        raise WebnovelError("That web address is too long.")
    return text


def list_imports(db: Session, user: User) -> list[WebnovelImport]:
    return list(
        db.scalars(
            select(WebnovelImport)
            .where(WebnovelImport.user_id == user.id)
            .order_by(WebnovelImport.created_at.desc(), WebnovelImport.id.desc())
        )
    )


def get_import(db: Session, user: User, import_id: int) -> WebnovelImport | None:
    return db.scalar(
        select(WebnovelImport).where(
            WebnovelImport.id == import_id, WebnovelImport.user_id == user.id
        )
    )


def for_book(db: Session, user: User, book_id: int) -> WebnovelImport | None:
    return db.scalar(
        select(WebnovelImport).where(
            WebnovelImport.book_id == book_id, WebnovelImport.user_id == user.id
        )
    )


class WebnovelImports:
    """Starts, follows and stops the imports. ``client`` is None when lncrawl isn't configured.

    Methods that take ``later`` answer from the database alone: what lncrawl has to be told runs
    through it, after the request was answered (``BackgroundTasks.add_task``)."""

    def __init__(
        self,
        sessions: Callable[[], Session],
        storage: Storage,
        client: WebnovelClient | None,
        *,
        max_bytes: int,
    ) -> None:
        self.client = client
        self._sessions = sessions
        self._storage = storage
        self._max_bytes = max_bytes
        self._advancing: set[int] = set()  # ids of imports being advanced right now
        self._lock = threading.Lock()

    def _client_or_error(self) -> WebnovelClient:
        if self.client is None:
            raise WebnovelError("Web-novel fetching is not configured.")
        return self.client

    def start(self, db: Session, user: User, url: str) -> WebnovelImport:
        """Submit a crawl for ``url`` and create the tracking row (state=running, stage=fetch)."""
        url = _clean_url(url)
        db.commit()  # frees the connection: lncrawl can take a minute to answer
        job_id = self._client_or_error().submit_fetch(url)
        record = WebnovelImport(
            user_id=user.id,
            source_url=url,
            title=url,
            job_id=job_id,
            state="running",
            stage="fetch",
        )
        _log(record, "Queued the crawl.")
        db.add(record)
        db.commit()
        return record

    def link(self, db: Session, user: User, book: Book, url: str) -> WebnovelImport:
        """Link an existing book to a web source so it can be updated. Submits a crawl; when it
        finishes, the book's file is replaced with lncrawl's EPUB (or left as-is if identical), and
        the book gains a novel id for future refreshes. Transferred web novels resume this way."""
        url = _clean_url(url)
        existing = for_book(db, user, book.id)
        # A live link (running, or already attached to a novel) must not be clobbered. A leftover
        # from a link that never worked (failed/canceled, no novel id) is just noise: drop it, so
        # the user can try again.
        if existing is not None and (existing.state == "running" or existing.novel_id):
            raise WebnovelError(_ALREADY_LINKED)
        # Before any change, and with the connection free: lncrawl can take a minute to answer.
        db.commit()
        job_id = self._client_or_error().submit_fetch(url, full=False)
        if existing is not None:
            db.delete(existing)
            db.flush()
        record = WebnovelImport(
            user_id=user.id,
            book_id=book.id,
            source_url=url,
            title=book.title,
            job_id=job_id,
            state="running",
            stage="link",
        )
        _log(record, "Linking to the web source.")
        db.add(record)
        try:
            db.commit()
        except IntegrityError as exc:  # linked twice at once, and the other request was faster
            db.rollback()
            self._cancel_job(job_id)
            raise WebnovelError(_ALREADY_LINKED) from exc
        return record

    def refresh(self, db: Session, record: WebnovelImport, later: Later) -> WebnovelImport:
        """Queue the novel for lncrawl's fetch-latest (new chapters, then a fresh EPUB). It is
        sent ``later``; if that doesn't work out (restart, lncrawl down), the next ``advance``
        sends it: a running import without a job."""
        if record.state == "running":
            return record
        if not record.novel_id:
            raise WebnovelError("This novel can't be refreshed yet.")
        record.job_id = None
        record.state = "running"
        record.stage = "update"
        _log(record, "Checking for new chapters.")
        db.commit()
        later(self._send_queued, record.id)
        return record

    def retry(self, db: Session, record: WebnovelImport, later: Later) -> WebnovelImport:
        """Queue a failed or canceled import again, like ``refresh``, from where it can pick
        up: a novel lncrawl already knows is updated (fetch-latest), a book being linked reads its
        source again, and a new novel is crawled again (lncrawl skips the chapters it already
        downloaded)."""
        if record.state not in ("failed", "canceled"):
            return record
        if record.novel_id:
            return self.refresh(db, record, later)
        record.job_id = None
        record.state = "running"
        record.stage = "link" if record.book_id is not None else "fetch"
        _log(record, "Trying again.")
        db.commit()
        later(self._send_queued, record.id)
        return record

    def cancel(self, db: Session, record: WebnovelImport, later: Later) -> None:
        """Mark a running fetch as canceled, and stop its crawl."""
        if record.state != "running":
            return
        job_id = record.job_id
        record.state = "canceled"
        record.job_id = None
        _log(record, "Canceled.")
        db.commit()
        if job_id:
            later(self._cancel_job, job_id)

    def delete(self, db: Session, record: WebnovelImport, later: Later) -> None:
        """Remove the tracking row and stop a running crawl; the imported book, if any, stays in
        the library."""
        job_id = record.job_id if record.state == "running" else None
        db.delete(record)
        db.commit()
        if job_id:
            later(self._cancel_job, job_id)

    def _cancel_job(self, job_id: str) -> None:
        if self.client is not None:
            with contextlib.suppress(WebnovelError):  # best effort
                self.client.cancel_job(job_id)

    def _send_queued(self, import_id: int) -> None:
        with self._sessions() as db:
            record = db.get(WebnovelImport, import_id)
            if record is not None and not record.job_id:
                self.advance(db, record)

    def advance(self, db: Session, record: WebnovelImport) -> WebnovelImport:
        """Move a running import forward by one step: send it to lncrawl if it has no job yet, else
        look at its job. A no-op once it is ready or failed."""
        if record.state != "running":
            return record
        # One step at a time per import: the card polls every few seconds and a download can take
        # longer, so a second poll (or tab) would otherwise repeat the step.
        import_id = record.id  # can't be read any more after a database error
        with self._lock:
            if import_id in self._advancing:
                return record
            self._advancing.add(import_id)
        try:
            # Another request may have moved it on between loading the record and getting here.
            current = db.get(WebnovelImport, import_id, populate_existing=True)
            if current is None or current.state != "running":
                return record
            db.commit()  # frees the connection: lncrawl can take a minute to answer
            return self._advance(db, record)
        finally:
            with self._lock:
                self._advancing.discard(import_id)

    def _advance(self, db: Session, record: WebnovelImport) -> WebnovelImport:
        client = self.client
        if client is None:
            _fail(db, record, "Web-novel fetching is not configured.")
            return record
        try:
            if not record.job_id:
                _submit(db, record, client)
                return record
            job = client.job(record.job_id)
            if not _still_running(db, record):
                return record
            db.commit()  # as in ``advance``: the next step may ask lncrawl again
            if not job.done:
                record.message = _running_message(record, job)
                db.commit()
                return record
            if job.status is not JobStatus.SUCCESS:
                # A failed crawl may still have created the novel in lncrawl: remember it, so
                # "Try again" continues that novel (only the missing chapters) instead of
                # starting from nothing.
                record.novel_id = record.novel_id or job.novel_id
                if job.error:
                    _fail(db, record, job.error, crawler=True)
                else:
                    _fail(db, record, "The crawl did not finish.")
                return record
            if record.stage == "fetch":
                _after_fetch(db, record, client, job)
            elif record.stage == "link":
                _after_link(db, record, client, job)
            else:
                self._ingest(db, record, client)
        except WebnovelUnavailable:
            if not _still_running(db, record):
                return record
            # A busy or briefly unreachable lncrawl: leave the import running and retry next poll,
            # rather than failing a crawl that lncrawl is finishing fine.
            lost = "Lost contact with the web-novel server; will retry."
            # The message only changes on the first failed poll, so ``updated_at`` is when contact
            # was lost: give up after a day instead of polling a dead server for ever.
            if record.message == lost and utcnow() - record.updated_at > LOST_CONTACT_LIMIT:
                _fail(db, record, "Lost contact with the web-novel server for too long.")
            else:
                record.message = lost
                db.commit()
        except WebnovelError as exc:
            if _still_running(db, record):
                _fail(db, record, str(exc))
        except OSError as error:  # retrying would download the EPUB again with every poll
            if _still_running(db, record):
                reason = error.strerror or error
                _fail(db, record, f"The server could not save the EPUB: {reason}.")
        return record

    def _ingest(
        self,
        db: Session,
        record: WebnovelImport,
        client: WebnovelClient,
    ) -> None:
        artifact = client.latest_epub(record.novel_id or "")
        temp = self._storage.new_temp_path()
        try:
            client.download_epub(artifact, temp)
            if not _still_running(db, record):
                return
            with temp.open("rb") as handle:
                if record.book_id is None:
                    self._create_book(db, record, artifact.file_name, handle)
                else:
                    self._replace_book(db, record, artifact.file_name, handle, temp)
        finally:
            temp.unlink(missing_ok=True)

    def _create_book(
        self,
        db: Session,
        record: WebnovelImport,
        filename: str,
        handle: BinaryIO,
    ) -> None:
        user = db.get(User, record.user_id)
        try:
            book = library.import_book(
                db, self._storage, user, filename, handle, max_bytes=self._max_bytes
            )
        except library.DuplicateBookError as exc:
            if for_book(db, user, exc.book.id) is None:
                record.book_id = exc.book.id
            else:  # added twice: the other import keeps the book up to date
                record.novel_id = None
            record.title = exc.book.title
            _finish(db, record, "This novel is already in your library.")
            return
        except library.LibraryError as exc:
            _fail(db, record, str(exc))
            return
        record.book_id = book.id
        record.title = book.title
        _finish(db, record, "Imported the EPUB.")

    def _replace_book(
        self,
        db: Session,
        record: WebnovelImport,
        filename: str,
        handle: BinaryIO,
        path: Path,
    ) -> None:
        book = db.get(Book, record.book_id)
        if book is None:
            _fail(db, record, "The book is no longer in your library.")
            return
        record.title = book.title
        old = chapters.outline_of(self._storage, book)
        new = chapters.outline_of_path(path)
        if old is not None and new is not None and old.spine_sizes == new.spine_sizes:
            # lncrawl renders a new EPUB on every update. When its chapters are the same as the
            # book's, keep the current file: a new one would only change the document hash, which
            # makes e-readers download the book again.
            _finish(db, record, f"No new chapters ({_chapters(new.chapter_total)}).")
            return
        try:
            library.replace_file(
                db, self._storage, book, filename, handle, max_bytes=self._max_bytes
            )
        except library.FileError as exc:
            _fail(db, record, str(exc))
            return
        except library.LibraryError as exc:
            # The fresh EPUB may be identical (no new chapters): not a failure.
            _finish(db, record, str(exc))
            return
        _finish(db, record, _update_message(old, new))


def _still_running(db: Session, record: WebnovelImport) -> bool:
    """False if it was canceled or removed while we were talking to lncrawl."""
    with db.no_autoflush:
        state = db.scalar(select(WebnovelImport.state).where(WebnovelImport.id == record.id))
    return state == "running"


def _submit(db: Session, record: WebnovelImport, client: WebnovelClient) -> None:
    """Send a queued import (``refresh``, ``retry``) to lncrawl."""
    if record.novel_id:
        job_id = client.submit_fetch_latest(record.novel_id)
    else:
        job_id = client.submit_fetch(record.source_url, full=record.stage != "link")
    if _follow(db, record, client, job_id):
        db.commit()


def _follow(db: Session, record: WebnovelImport, client: WebnovelClient, job_id: str) -> bool:
    """Make a job just submitted the import's current one. If the import was canceled or removed
    meanwhile, the job is canceled as well (False)."""
    if not _still_running(db, record):
        client.cancel_job(job_id)
        return False
    record.job_id = job_id
    return True


def _after_fetch(db: Session, record: WebnovelImport, client: WebnovelClient, job: Job) -> None:
    novel_id = job.novel_id or record.novel_id
    if not novel_id:
        _fail(db, record, "The crawl finished without a novel id.")
        return
    record.novel_id = novel_id
    if not _follow(db, record, client, client.submit_make_epub(novel_id)):
        return
    record.stage = "render"
    _log(record, "Crawl finished; building the EPUB.")
    db.commit()


def _after_link(db: Session, record: WebnovelImport, client: WebnovelClient, job: Job) -> None:
    novel_id = job.novel_id or record.novel_id
    if not novel_id:
        _fail(db, record, "The source was read without a novel id.")
        return
    record.novel_id = novel_id
    if not _follow(db, record, client, client.submit_fetch_latest(novel_id)):
        return
    record.stage = "update"
    _log(record, "Found the novel; fetching the chapters lncrawl doesn't have yet.")
    db.commit()


def _chapters(count: int) -> str:
    return f"{count} chapter{'s' if count != 1 else ''}"


def _update_message(old: chapters.Outline | None, new: chapters.Outline | None) -> str:
    """What an update brought, as far as the two files' tables of contents tell."""
    if old is None or new is None:
        return "Updated the book with a new EPUB."
    added = new.chapter_total - old.chapter_total
    if added > 0:
        return f"Added {_chapters(added)} (now {new.chapter_total})."
    if added < 0:
        return (
            f"Updated; the source now has {_chapters(new.chapter_total)} (was {old.chapter_total})."
        )
    return f"Updated the existing chapters; no new ones ({_chapters(new.chapter_total)})."


_STAGE_LABELS = {
    "fetch": "Crawling chapters",
    "link": "Reading the source",
    "update": "Checking for new chapters",
}


def _running_message(record: WebnovelImport, job: Job) -> str:
    what = _STAGE_LABELS.get(record.stage, "Building the EPUB")
    return f"{what}… {job.progress}%"


def _finish(db: Session, record: WebnovelImport, message: str) -> None:
    record.state = "ready"
    record.stage = "done"
    record.job_id = None
    _log(record, message)
    db.commit()


def _fail(db: Session, record: WebnovelImport, message: str, *, crawler: bool = False) -> None:
    """Mark the import failed. ``crawler`` says ``message`` is the web-novel server's own
    error text: the log keeps it apart from Bookshelf's lines (see ``_log``)."""
    record.state = "failed"
    record.job_id = None
    if crawler:
        _log(record, "The web-novel server reported an error.", detail=message)
        record.message = message[:500]
    else:
        _log(record, message)
    db.commit()


def _log(record: WebnovelImport, message: str, detail: str = "") -> None:
    """Add a line to the import's log, stamped with the server's local time. ``detail`` is text
    from the web-novel server: its lines are stored without a stamp, which is how the log
    display tells them from Bookshelf's own (``templating.log_entries``)."""
    record.message = message[:500]
    stamp = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M")
    lines = record.log.splitlines() if record.log else []
    lines.append(f"{stamp} {message}")
    lines.extend(line for line in detail.splitlines() if line.strip())
    text = "\n".join(lines[-_LOG_LINES:])
    if len(text) > _LOG_CHARS:  # keep the newest: a long error names its cause at the end
        kept = text[-_LOG_CHARS:]
        if text[-_LOG_CHARS - 1] != "\n":  # the first line was cut in half
            kept = kept.partition("\n")[2] or kept
        text = kept
    record.log = text
