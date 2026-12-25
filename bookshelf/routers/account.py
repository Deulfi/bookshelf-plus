"""Account settings: password change and device setup (KOReader sync, OPDS, statistics)."""

from __future__ import annotations

import json
from dataclasses import replace
from typing import Annotated, Any

from fastapi import APIRouter, Body, Form, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response
from sqlalchemy import select

from ..deps import DB, SESSION_COOKIE, AdminUser, AppStorage, CurrentUser
from ..icons import reader_icons
from ..models import Book, User
from ..services import library, naming, reader_config, sessions, users
from ..services import scanner as scanner_service
from ..templating import render

router = APIRouter()


def _render_settings(request: Request, db: DB, user: User, status_code: int = 200, **extra: object):
    server_url = str(request.base_url).rstrip("/")
    storage = request.app.state.storage
    config_path = reader_config.user_config_path(storage, user)
    try:
        config_text = reader_config.user_config_text(storage, user)
    except reader_config.ReaderConfigError:  # reader_file_error says why
        config_text = ""
    extra.setdefault("reader_config_text", config_text)
    extra.setdefault("reader_file_error", reader_config.user_config_error(storage, user))
    if user.is_admin:
        extra.setdefault("server_config_text", reader_config.server_config_text(storage))
        extra.setdefault("naming_pattern", request.app.state.scanner.naming_pattern)
        extra.setdefault("naming_preview", _naming_preview(db, user, extra["naming_pattern"]))
        extra.setdefault("naming_books", _naming_books(db, user))
        extra.setdefault("naming_tokens", naming.TOKENS)
        extra.setdefault(
            "server_config_dir", storage.reader_dir.relative_to(storage.root).as_posix()
        )
    extra.setdefault("reader_config_file", config_path.relative_to(storage.root).as_posix())
    return render(
        request,
        "settings.html",
        status_code=status_code,
        user=user,
        nav="settings",
        server_url=server_url,
        auth_mode=request.app.state.settings.auth,
        opds_url=f"{server_url}/opds",
        webdav_url=f"{server_url}/webdav",
        sync_feeds=[
            ("sync-marked", "Marked books", f"{server_url}/opds/sync"),
            ("sync-all", "All books", f"{server_url}/opds/books?sort=recent"),
            ("sync-unread", "Unread books", f"{server_url}/opds/books?status=unread&sort=recent"),
        ],
        device_count=library.count_device_books(db, user),
        scanner=request.app.state.scanner,
        scan_choices=scanner_service.INTERVAL_CHOICES,
        reader_icons=reader_icons(),
        **extra,
    )


def _done(action: str) -> str:
    """The query flag that picks the message after a save or reset ("?naming=reset")."""
    return "reset" if action == "reset" else "saved"


@router.get("/settings")
def settings_page(request: Request, db: DB, user: CurrentUser) -> Response:
    return _render_settings(request, db, user)


@router.post("/settings/password")
def change_password(
    request: Request,
    db: DB,
    user: CurrentUser,
    new_password: Annotated[str, Form()] = "",
    new_password_confirm: Annotated[str, Form()] = "",
    current_password: Annotated[str, Form()] = "",
) -> Response:
    error = None
    # Without a login page the account has no password the user knows; it's set here for
    # devices, by whoever the web UI already trusts (single user or the proxy's sign-in).
    needs_current = request.app.state.settings.auth == "password"
    if needs_current and users.authenticate(db, user.username, current_password) is None:
        error = "Your current password is incorrect."
    elif new_password != new_password_confirm:
        error = "The new passwords don’t match."
    else:
        try:
            users.set_password(db, user, new_password)
        except users.UserError as exc:
            error = str(exc)
    if error:
        return _render_settings(request, db, user, status_code=422, password_error=error)

    sessions.end_other_sessions(db, user, keep_token=request.cookies.get(SESSION_COOKIE))
    return _render_settings(
        request,
        db,
        user,
        password_notice="Password changed. Remember to log in again on your KOReader devices.",
    )


@router.post("/settings/reader")
def save_reader_config(
    request: Request,
    db: DB,
    user: CurrentUser,
    config: Annotated[str, Form()] = "",
    action: Annotated[str, Form()] = "save",
) -> Response:
    """Save the user's web reader override JSON (or clear it with ``action=reset``)."""
    text = "" if action == "reset" else config
    try:
        reader_config.save_user_config(request.app.state.storage, user, text)
    except reader_config.ReaderConfigError as exc:
        return _render_settings(
            request, db, user, status_code=422, reader_error=str(exc), reader_config_text=config
        )
    return RedirectResponse(f"/settings?reader={_done(action)}#web-reader", status_code=303)


@router.post("/settings/reader/layout")
def save_reader_layout(
    user: CurrentUser, storage: AppStorage, body: Annotated[Any, Body()] = None
) -> JSONResponse:
    """Save the bar editor: ``{"layout": {...}}``, or ``{"layout": null}`` to reset the bars."""
    if not isinstance(body, dict) or "layout" not in body:
        return JSONResponse({"error": "Expected an object with “layout”."}, status_code=422)
    try:
        reader_config.save_user_layout(storage, user, body["layout"])
    except reader_config.ReaderConfigError as exc:
        return JSONResponse({"error": str(exc)}, status_code=422)
    return JSONResponse({"layout": reader_config.effective_config(storage, user)["layout"]})


@router.post("/settings/reader/server")
def save_server_reader_config(
    request: Request,
    db: DB,
    admin: AdminUser,
    config: Annotated[str, Form()] = "",
    action: Annotated[str, Form()] = "save",
) -> Response:
    """Admins: replace the server-wide reader defaults (or clear them with ``action=reset``)."""
    text = "" if action == "reset" else config
    try:
        reader_config.save_server_config(request.app.state.storage, text)
    except reader_config.ReaderConfigError as exc:
        return _render_settings(
            request, db, admin, status_code=422, server_error=str(exc), server_config_text=config
        )
    return RedirectResponse(f"/settings?server={_done(action)}#server-reader", status_code=303)


@router.post("/settings/reader/server/layout")
def save_server_reader_layout(
    _admin: AdminUser, storage: AppStorage, body: Annotated[Any, Body()] = None
) -> JSONResponse:
    """Admins: save the bar editor's result as the server-wide default bars."""
    if not isinstance(body, dict) or "layout" not in body:
        return JSONResponse({"error": "Expected an object with “layout”."}, status_code=422)
    try:
        reader_config.save_server_layout(storage, body["layout"])
    except reader_config.ReaderConfigError as exc:
        return JSONResponse({"error": str(exc)}, status_code=422)
    return JSONResponse({"layout": reader_config.effective_config(storage, None)["layout"]})


@router.get("/settings/reader/defaults")
def reader_defaults(_user: CurrentUser, storage: AppStorage) -> Response:
    """The effective configuration without the user's override, as a reference to copy from."""
    config = reader_config.effective_config(storage, None)
    return Response(json.dumps(config, indent=2, ensure_ascii=False), media_type="application/json")


@router.post("/settings/scan")
def scan_library(request: Request, _admin: AdminUser) -> Response:
    request.app.state.scanner.scan_in_background()
    return RedirectResponse("/settings#library-folder", status_code=303)


@router.post("/settings/scan-interval")
def set_scan_interval(
    request: Request, _admin: AdminUser, minutes: Annotated[int, Form()]
) -> Response:
    try:
        request.app.state.scanner.set_interval(minutes)
    except ValueError:
        return Response("Unsupported interval.", status_code=422)
    return RedirectResponse("/settings#library-folder", status_code=303)


@router.post("/settings/scan-ignore")
def set_scan_ignore(
    request: Request, _admin: AdminUser, patterns: Annotated[str, Form()] = ""
) -> Response:
    request.app.state.scanner.set_ignore(patterns)
    return RedirectResponse("/settings#library-folder", status_code=303)


# --- File naming ------------------------------------------------------------------------------

_PREVIEW_BOOKS = 20


def _naming_books(db: DB, user: User) -> list[tuple[int, str]]:
    """The admin's most recently added books, offered as preview examples."""
    statement = (
        select(Book.id, Book.title)
        .where(Book.user_id == user.id)
        .order_by(Book.created_at.desc(), Book.id.desc())
        .limit(_PREVIEW_BOOKS)
    )
    return [(row.id, row.title) for row in db.execute(statement)]


def _naming_preview(db: DB, user: User, pattern: str, book_id: int | None = None) -> dict:
    """What the preview partial shows: the example book's path as folders and a file, and the
    paths it would get with its series, number or author missing."""
    fields, fmt = naming.SAMPLE, "epub"
    if book_id is not None:
        book = db.scalar(select(Book).where(Book.user_id == user.id, Book.id == book_id))
        if book is not None:
            fields = naming.BookFields.of(book)
            fmt = book.format
    try:
        naming.validate(pattern)
        folders, name = naming.split(pattern, fields)
    except naming.NamingError as exc:
        return {"error": str(exc)}
    full = naming.render(pattern, fields, fmt)
    missing = []
    for label, change in (
        ("No series", {"series": None, "series_index": None}),
        ("No number", {"series_index": None}),
        ("No author", {"author": None}),
    ):
        path = naming.render(pattern, replace(fields, **change), fmt)
        if path != full:  # only values the pattern uses (and the book has) make a difference
            missing.append((label, path))
    return {"folders": folders, "name": name, "ext": fmt, "missing": missing}


@router.post("/settings/naming/preview")
def naming_preview(
    request: Request,
    db: DB,
    admin: AdminUser,
    pattern: Annotated[str, Form()] = "",
    book: Annotated[str, Form()] = "",
) -> Response:
    """The preview partial for the pattern being typed (errors are shown in it, not as 422:
    htmx does not swap error responses)."""
    book_id = int(book) if book.isdigit() else None
    return render(
        request,
        "partials/naming_preview.html",
        preview=_naming_preview(db, admin, pattern, book_id),
    )


@router.post("/settings/naming")
def save_naming_pattern(
    request: Request,
    db: DB,
    admin: AdminUser,
    pattern: Annotated[str, Form()] = "",
    action: Annotated[str, Form()] = "save",
) -> Response:
    scanner = request.app.state.scanner
    try:
        scanner.set_naming_pattern(None if action == "reset" else pattern)
    except naming.NamingError as exc:
        return _render_settings(
            request,
            db,
            admin,
            status_code=422,
            naming_error=str(exc),
            naming_pattern=pattern,
            naming_preview=_naming_preview(db, admin, pattern),
        )
    return RedirectResponse(f"/settings?naming={_done(action)}#file-naming", status_code=303)
