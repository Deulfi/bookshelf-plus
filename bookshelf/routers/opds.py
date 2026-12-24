"""OPDS 1.2 catalog, so e-readers (e.g. KOReader) can browse and download books.

Authentication is HTTP Basic with the regular Bookshelf username and password.
"""

from __future__ import annotations

import re
from typing import Annotated

from fastapi import APIRouter, Query, Request
from fastapi.responses import Response

from ..db import utcnow
from ..deps import DB, AppStorage, BasicAuthUser
from ..formats import mime_type
from ..services import library
from ..templating import isotime, render
from ._common import book_file_response, cover_response, entry_or_404, next_page_url

router = APIRouter(prefix="/opds", tags=["opds"])

NAVIGATION = "application/atom+xml;profile=opds-catalog;kind=navigation"
ACQUISITION = "application/atom+xml;profile=opds-catalog;kind=acquisition"
PAGE_SIZE = 50


# (id, title, description, query string) of the sections on the catalog start page.
_SECTIONS = [
    (
        "device",
        "Marked for e-reader",
        "Books you marked with “Send to reader”",
        "device=1&sort=device",
    ),
    (
        "reading",
        "Continue reading",
        "Books you are currently reading",
        "status=reading&sort=last_read",
    ),
    ("recent", "Recently added", "Newest books first", "sort=recent"),
    ("title", "All books by title", "Your whole library A–Z", "sort=title"),
    ("author", "All books by author", "Sorted by author and series", "sort=author"),
    ("unread", "Unread", "Books you haven’t started yet", "status=unread&sort=title"),
]


# Characters XML doesn't allow, not even escaped: some books have them in their title.
_NOT_XML = re.compile(rb"[\x00-\x08\x0b\x0c\x0e-\x1f]|\xef\xbf[\xbe\xbf]")


def _render_xml(request: Request, template: str, *, media_type: str, **context: object) -> Response:
    body = bytes(render(request, template, **context).body)
    return Response(_NOT_XML.sub(b"", body), media_type=media_type)


@router.get("")
def catalog_root(request: Request, user: BasicAuthUser) -> Response:
    return _render_xml(
        request,
        "opds/navigation.xml",
        media_type=NAVIGATION,
        sections=_SECTIONS,
        now=isotime(utcnow()),
        navigation_type=NAVIGATION,
        acquisition_type=ACQUISITION,
    )


@router.get("/books")
def catalog_books(
    request: Request,
    db: DB,
    user: BasicAuthUser,
    q: str = "",
    status: str = "all",
    sort: str = "recent",
    device: bool = False,
    page: Annotated[int, Query(ge=1, le=100_000)] = 1,
) -> Response:
    titles = {key: section_title for key, section_title, *_ in _SECTIONS}
    if q:
        title = f"Search: {q}"
    elif device:
        title = titles["device"]
    else:
        title = titles.get(status) or titles.get(sort) or "Books"
    return _acquisition_feed(request, db, user, title, q, status, sort, device, page)


@router.get("/sync")
def catalog_sync(
    request: Request,
    db: DB,
    user: BasicAuthUser,
    page: Annotated[int, Query(ge=1, le=100_000)] = 1,
) -> Response:
    """Books marked for e-readers, most recently marked first (for KOReader's OPDS sync)."""
    title = "Marked for e-reader"
    return _acquisition_feed(request, db, user, title, "", "all", "device", True, page)


def _acquisition_feed(
    request: Request,
    db: DB,
    user: BasicAuthUser,
    title: str,
    q: str,
    status: str,
    sort: str,
    device: bool,
    page: int,
) -> Response:
    result = library.find_books(
        db,
        user,
        text=q,
        status=status,
        sort=sort,
        device_only=device,
        limit=PAGE_SIZE,
        offset=(page - 1) * PAGE_SIZE,
    )
    return _render_xml(
        request,
        "opds/feed.xml",
        media_type=ACQUISITION,
        title=title,
        feed_id=f"{request.url.path}:{request.url.query or 'all'}",
        self_url=f"{request.url.path}?{request.url.query}",
        next_url=next_page_url(request, result, page),
        entries=result.entries,
        mime_type=mime_type,
        now=isotime(utcnow()),
        navigation_type=NAVIGATION,
        acquisition_type=ACQUISITION,
    )


@router.get("/search.xml")
def opensearch(request: Request, user: BasicAuthUser) -> Response:
    return _render_xml(
        request,
        "opds/opensearch.xml",
        media_type="application/opensearchdescription+xml",
        base_url=str(request.base_url).rstrip("/"),
        acquisition_type=ACQUISITION,
    )


@router.api_route("/books/{book_id}/file", methods=["GET", "HEAD"])  # HEAD: KOReader, for the name
def download(db: DB, user: BasicAuthUser, storage: AppStorage, book_id: int) -> Response:
    return book_file_response(storage, entry_or_404(db, user, book_id).book)


@router.get("/books/{book_id}/cover")
def cover(db: DB, user: BasicAuthUser, storage: AppStorage, book_id: int) -> Response:
    return cover_response(storage, entry_or_404(db, user, book_id).book)
