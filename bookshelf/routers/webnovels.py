"""The Web novels tab: fetch novels from a remote lncrawl server and keep them updated.

Thin HTTP layer over ``services.webnovels``. Adding a novel submits a crawl and returns at
once; each running card polls ``/webnovels/{id}/status`` (htmx: once when the tab loads, then
every few seconds) to advance its import and render its banner. The tab itself never waits for
lncrawl, so a busy or unreachable server can't hold up the page."""

from __future__ import annotations

import json
import re
from typing import Annotated

from fastapi import APIRouter, BackgroundTasks, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse, Response

from ..deps import DB, CurrentUser
from ..models import WebnovelImport
from ..services import webnovels
from ..services.webnovels import WebnovelError, WebnovelImports
from ..templating import render

router = APIRouter()


def _back(next_url: str) -> RedirectResponse:
    """Back to the book page the button was on (a path under /books/ only), else the tab."""
    ok = re.fullmatch(r"/books/\d+", next_url) is not None
    return RedirectResponse(next_url if ok else "/webnovels", status_code=303)


def _imports(request: Request) -> WebnovelImports:
    return request.app.state.webnovels


Imports = Annotated[WebnovelImports, Depends(_imports)]


def _import_or_404(db: DB, user: CurrentUser, import_id: int) -> WebnovelImport:
    record = webnovels.get_import(db, user, import_id)
    if record is None:
        raise HTTPException(status_code=404, detail="Web novel not found.")
    return record


ImportRecord = Annotated[WebnovelImport, Depends(_import_or_404)]


def _page(
    request: Request,
    db: DB,
    user: CurrentUser,
    *,
    error: str | None = None,
    status_code: int = 200,
) -> Response:
    return render(
        request,
        "webnovels.html",
        status_code=status_code,
        user=user,
        nav="webnovels",
        configured=_imports(request).client is not None,
        imports=webnovels.list_imports(db, user),
        error=error,
    )


@router.get("/webnovels")
def webnovels_page(request: Request, db: DB, user: CurrentUser) -> Response:
    # Running imports catch up through their cards, which poll once as soon as the page loads.
    return _page(request, db, user)


@router.post("/webnovels")
def add_webnovel(
    request: Request,
    db: DB,
    user: CurrentUser,
    imports: Imports,
    url: Annotated[str, Form()] = "",
) -> Response:
    try:
        imports.start(db, user, url)
    except WebnovelError as exc:
        return _page(request, db, user, error=str(exc), status_code=422)
    return RedirectResponse("/webnovels", status_code=303)


@router.post("/webnovels/{import_id}/status")
def webnovel_status(
    request: Request,
    db: DB,
    imports: Imports,
    record: ImportRecord,
    view: Annotated[str, Form()] = "card",
) -> Response:
    """Advance one import and return its card (htmx polling target), or with ``view=book`` the
    book page's buttons once the fetch has ended, with the result as a toast."""
    imports.advance(db, record)
    if view == "book":
        if record.state == "running":
            return Response(status_code=204)  # nothing to swap; keeps polling
        response = render(request, "partials/book_webnovel.html", webnovel=record)
        if record.message:
            toast = {"message": record.message, "error": record.state == "failed"}
            response.headers["HX-Trigger"] = json.dumps({"toast": toast})
        return response
    return render(request, "partials/webnovel_card.html", item=record)


@router.post("/webnovels/{import_id}/refresh")
def refresh_webnovel(
    request: Request,
    db: DB,
    user: CurrentUser,
    imports: Imports,
    record: ImportRecord,
    background: BackgroundTasks,
    next: Annotated[str, Form()] = "",
) -> Response:
    try:
        imports.refresh(db, record, background.add_task)
    except WebnovelError as exc:
        return _page(request, db, user, error=str(exc), status_code=422)
    return _back(next)


@router.post("/webnovels/{import_id}/retry")
def retry_webnovel(
    db: DB,
    imports: Imports,
    record: ImportRecord,
    background: BackgroundTasks,
    next: Annotated[str, Form()] = "",
) -> Response:
    imports.retry(db, record, background.add_task)
    return _back(next)


@router.post("/webnovels/{import_id}/cancel")
def cancel_webnovel(
    db: DB,
    imports: Imports,
    record: ImportRecord,
    background: BackgroundTasks,
    next: Annotated[str, Form()] = "",
) -> Response:
    imports.cancel(db, record, background.add_task)
    return _back(next)


@router.post("/webnovels/{import_id}/delete")
def delete_webnovel(
    db: DB, user: CurrentUser, imports: Imports, background: BackgroundTasks, import_id: int
) -> Response:
    record = webnovels.get_import(db, user, import_id)
    if record is not None:
        imports.delete(db, record, background.add_task)
    return RedirectResponse("/webnovels", status_code=303)
