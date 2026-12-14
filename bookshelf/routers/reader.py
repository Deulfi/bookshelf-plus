"""Browser reader (foliate-js): the reader page, reading position and reader preferences."""

from __future__ import annotations

import secrets
from typing import Annotated, Any

from fastapi import APIRouter, Body, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from pydantic import BaseModel, Field

from ..deps import DB, AppStorage, CurrentUser
from ..formats import READABLE_FORMATS
from ..icons import reader_icons
from ..models import ReadingProgress, User
from ..services import library, offline, reader_config, reading, tap_patterns
from ..services.library import BookEntry
from ..storage import Storage
from ..templating import render, timestamp

router = APIRouter()


def _entry_or_404(db: DB, user: User, book_id: int) -> BookEntry:
    entry = library.get_entry(db, user, book_id)
    if entry is None:
        raise HTTPException(status_code=404, detail="Book not found.")
    return entry


def _reader_book(entry: BookEntry) -> dict[str, Any]:
    """What the reader needs to know about a book (also kept by the app for offline reading)."""
    book = entry.book
    return {
        "id": book.id,
        "document": book.partial_md5,
        "size": book.file_size,
        "title": book.title,
        "author": book.author,
        "fileUrl": f"/books/{book.id}/file",
        "exitUrl": f"/books/{book.id}",
        "format": book.format,
        "positionUrl": f"/api/books/{book.id}/position",
        "position": _position(entry.progress),
    }


def _bootstrap(db: DB, storage: Storage, user: User) -> dict[str, Any]:
    """The reader page's data, apart from the book."""
    return {
        "userId": user.id,
        "prefsUrl": "/api/reader/prefs",
        "layoutUrl": "/api/reader/layout",
        "layoutSaveUrl": "/settings/reader/layout",
        "fontsUrl": "/reader/fonts/",
        "config": reader_config.effective_config(storage, user),
        "prefs": reader_config.get_prefs(db, user),
        "plugins": reader_config.plugin_urls(storage),
        "tapPatterns": tap_patterns.load_patterns(storage),
    }


def _render_reader(request: Request, **context: object) -> Response:
    """The reader page. Book pages are frames of our own origin that inherit its policy: only
    the page's own scripts (which carry the nonce) and what those import may run, so a script
    in a book can't act as the signed-in user. 'self' is for browsers without strict-dynamic.
    Not stored: the page has the reading position, and a restored tab must not show an old one."""
    nonce = secrets.token_urlsafe(16)
    policy = (
        f"script-src 'nonce-{nonce}' 'strict-dynamic' 'self'; worker-src 'self'; object-src 'none'"
    )
    return render(
        request,
        "read.html",
        headers={"Content-Security-Policy": policy, "Cache-Control": "no-store"},
        nonce=nonce,
        reader_icons=reader_icons(),
        **context,
    )


@router.get("/read/{book_id}")
def read_book(
    request: Request,
    db: DB,
    user: CurrentUser,
    storage: AppStorage,
    book_id: int,
    at: str = "",
    fraction: Annotated[float | None, Query(allow_inf_nan=False)] = None,
) -> Response:
    """Read a book in the browser. Everything the reader needs is inlined as JSON.

    ``at`` (a position) and/or ``fraction`` open the book there instead of at the synced
    position, which they then replace: "resume" on a reading session of the book page."""
    entry = _entry_or_404(db, user, book_id)
    book = entry.book
    if book.format not in READABLE_FORMATS:
        raise HTTPException(status_code=404, detail="This format can't be read in the browser.")
    bootstrap = {"book": _reader_book(entry), **_bootstrap(db, storage, user)}
    if at or fraction is not None:
        bootstrap["resume"] = {
            "progress": at[:4000],
            "percentage": min(max(fraction or 0.0, 0.0), 1.0),
        }
    return _render_reader(request, user=user, book=book, bootstrap=bootstrap)


# --- Offline reading in the installed app (static/sw.js) ---------------------------------------


@router.get("/offline/read")
def offline_reader(request: Request, db: DB, user: CurrentUser, storage: AppStorage) -> Response:
    """The reader page without a book. The service worker keeps it and shows it for
    ``/read/<id>`` while the server is slow or can't be reached; the reader then opens its saved
    copy."""
    bootstrap = {"offline": True, **_bootstrap(db, storage, user)}
    return _render_reader(request, user=user, book=None, bootstrap=bootstrap)


@router.get("/offline")
def offline_page(request: Request, _user: CurrentUser) -> Response:
    """The books saved on this device, filled in by the browser; shown without a connection."""
    return render(request, "offline.html")


def _offline_book(entry: BookEntry) -> dict[str, Any]:
    book = entry.book
    cover = f"/books/{book.id}/cover?v={timestamp(book.updated_at)}" if book.has_cover else None
    return {**_reader_book(entry), "cover": cover}


@router.get("/api/offline")
def offline_books(
    db: DB,
    user: CurrentUser,
    storage: AppStorage,
    opened: Annotated[list[int] | None, Query()] = None,
) -> JSONResponse:
    """The books the app should keep; ``opened`` are those it opened last, newest first."""
    entries = offline.books_to_keep(db, user, opened or [])
    return JSONResponse(
        {
            "user": user.id,
            "fonts": reader_config.font_urls(storage),
            "books": [_offline_book(entry) for entry in entries],
        },
        headers={"Cache-Control": "no-store"},
    )


class LateReadingBody(BaseModel):
    """See ``reading.LateReading``."""

    book_id: int
    document: str = Field(max_length=128)
    title: str = ""
    progress: str = Field(max_length=4000)
    fraction: float = Field(allow_inf_nan=False)
    start_progress: str = Field(default="", max_length=4000)
    start_fraction: float = Field(default=0, allow_inf_nan=False)
    seconds: float = Field(default=0, allow_inf_nan=False)
    ended: int = Field(gt=0)
    device: str = "Web reader"
    device_id: str = ""
    time_only: bool = False


class OfflineReadingBody(BaseModel):
    user_id: int
    items: list[LateReadingBody] = Field(max_length=200)


@router.post("/api/offline/reading")
def offline_reading(
    body: OfflineReadingBody, db: DB, user: CurrentUser, storage: AppStorage
) -> JSONResponse:
    """Reading done while the server was out of reach, oldest first."""
    if body.user_id != user.id:  # someone else signed in on the device since
        return JSONResponse({"error": "Read by another user."}, status_code=409)
    added = [
        reading.add_late_reading(db, storage, user, reading.LateReading(**item.model_dump()))
        for item in body.items
    ]
    return JSONResponse({"added": sum(added)})


# --- Position and preferences ------------------------------------------------------------------


class PositionBody(BaseModel):
    """Position reported by the browser reader. ``progress`` is a KOReader XPointer for EPUBs
    (so KOReader and Readest can open it) or a foliate CFI; ``cfi`` is the older field name."""

    progress: str = Field(default="", max_length=4000)
    cfi: str = Field(default="", max_length=4000)
    fraction: float = Field(allow_inf_nan=False)
    device: str = "Web reader"
    device_id: str = ""
    # Active reading time since the last successful update, for the reading statistics.
    seconds: float = Field(default=0, allow_inf_nan=False)
    time_only: bool = False  # the position was reported before, see reading.add_reading


def _position(record: ReadingProgress | None) -> dict[str, Any]:
    if record is None:
        return {"progress": None, "cfi": None, "percentage": None}
    return {
        "progress": record.progress,
        "cfi": record.progress,  # older reader scripts
        "percentage": record.percentage,
        "device": record.device,
        "device_id": record.device_id,
        "timestamp": record.timestamp,
    }


@router.get("/api/books/{book_id}/position")
def get_position(db: DB, user: CurrentUser, book_id: int) -> JSONResponse:
    """Saved reading position for the browser reader, if any, and the file it belongs to."""
    entry = _entry_or_404(db, user, book_id)
    return JSONResponse({**_position(entry.progress), "document": entry.book.partial_md5})


@router.put("/api/books/{book_id}/position")
def put_position(body: PositionBody, db: DB, user: CurrentUser, book_id: int) -> JSONResponse:
    """Save the reader position into the KOReader sync record. Foliate's 0–1 fraction becomes
    the record's percentage, in the same units the KOReader sync protocol uses."""
    entry = _entry_or_404(db, user, book_id)
    position = body.progress or body.cfi
    if not position:
        return JSONResponse({"error": "No position given."}, status_code=422)
    record = reading.add_reading(
        db,
        entry,
        position=position,
        fraction=body.fraction,
        seconds=body.seconds,
        device=body.device.strip() or "Web reader",
        device_id=body.device_id.strip(),
        time_only=body.time_only,
    )
    return JSONResponse(_position(record))


@router.put("/api/reader/prefs")
def put_prefs(db: DB, user: CurrentUser, prefs: Any = Body()) -> JSONResponse:
    """Save the values chosen in the reader's settings panel."""
    try:
        saved = reader_config.save_prefs(db, user, prefs)
    except reader_config.ReaderConfigError as exc:
        return JSONResponse({"error": str(exc)}, status_code=422)
    return JSONResponse(saved)


@router.get("/api/reader/layout")
def layout_editor_data(user: CurrentUser, storage: AppStorage, scope: str = "user") -> JSONResponse:
    """Everything the bar editor on the settings page needs. ``scope=server`` (admins) edits
    the server-wide bars, which start from the built-in defaults instead of the user's file."""
    server = scope == "server" and user.is_admin
    server_layout = reader_config.effective_config(storage, None)["layout"]
    own_layout = reader_config.effective_config(storage, user)["layout"]
    return JSONResponse(
        {
            "layout": server_layout if server else own_layout,
            "defaultLayout": reader_config.load_defaults()["layout"] if server else server_layout,
            "plugins": reader_config.plugin_urls(storage),
            "limits": reader_config.LAYOUT_NUMBERS,
        }
    )


@router.get("/reader/plugins/{name}")
def reader_plugin(_user: CurrentUser, storage: AppStorage, name: str) -> Response:
    """Bar element plugins the server owner placed in ``<data_dir>/reader/plugins/``."""
    path = reader_config.plugin_file(storage, name)
    if path is None:
        raise HTTPException(status_code=404, detail="Plugin not found.")
    return FileResponse(
        path, media_type="text/javascript", headers={"Cache-Control": "private, max-age=86400"}
    )


@router.get("/reader/fonts/{name}")
def reader_font(_user: CurrentUser, storage: AppStorage, name: str) -> Response:
    """Fonts the server owner placed in ``<data_dir>/reader/fonts/`` for use in the config."""
    path = reader_config.font_file(storage, name)
    if path is None:
        raise HTTPException(status_code=404, detail="Font not found.")
    return FileResponse(path, headers={"Cache-Control": "private, max-age=86400"})
