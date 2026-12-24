"""What the web UI, the web reader and the OPDS catalog share: looking up a book, page links and
file responses."""

from __future__ import annotations

from urllib.parse import quote

from fastapi import HTTPException, Request
from fastapi.responses import FileResponse, Response
from sqlalchemy.orm import Session

from ..formats import mime_type
from ..models import Book, User
from ..services import library
from ..storage import Storage


def entry_or_404(db: Session, user: User, book_id: int) -> library.BookEntry:
    entry = library.get_entry(db, user, book_id)
    if entry is None:
        raise HTTPException(status_code=404, detail="Book not found.")
    return entry


def next_page_url(request: Request, result: library.BookPage, page: int) -> str | None:
    """The URL of the page after ``page``, or None on the last one."""
    if not result.has_more:
        return None
    url = request.url.include_query_params(page=page + 1)
    return f"{url.path}?{url.query}"


def book_file_response(storage: Storage, book: Book, request: Request | None = None) -> Response:
    """The book file. With ``request``, a browser that already has this version of the file
    (the web reader opening the book again) gets a 304 instead of the whole file."""
    path = storage.find_book_file(book)
    if path is None:
        raise HTTPException(status_code=404, detail="The book file is missing.")
    try:
        stat_result = path.stat()
    except OSError as error:
        raise HTTPException(status_code=404, detail="The book file is missing.") from error
    response = FileResponse(
        path,
        media_type=mime_type(book.format),
        stat_result=stat_result,
        headers={
            "Content-Disposition": _attachment(book.original_filename),
            "Cache-Control": "private, no-cache",  # keep a copy, but always revalidate
            "X-Content-Type-Options": "nosniff",  # a .txt book must not load as a script
        },
    )
    etag = response.headers.get("etag")
    if request is not None and etag:
        wanted = request.headers.get("if-none-match", "")
        if etag in {tag.strip().removeprefix("W/") for tag in wanted.split(",")}:
            return Response(
                status_code=304, headers={"ETag": etag, "Cache-Control": "private, no-cache"}
            )
    return response


def _attachment(name: str) -> str:
    """Browsers use ``filename*``. KOReader only reads ``filename``, and decodes the escapes."""
    plain = quote(name, safe=" !#$&'()+,;=@[]")
    return f"attachment; filename=\"{plain}\"; filename*=utf-8''{quote(name, safe='')}"


def cover_response(storage: Storage, book: Book) -> FileResponse:
    path = storage.cover_path(book.id)
    if not book.has_cover or not path.is_file():
        raise HTTPException(status_code=404, detail="No cover.")
    # Cover URLs carry a version parameter, so they can be cached for a long time.
    return FileResponse(
        path, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=31536000"}
    )
