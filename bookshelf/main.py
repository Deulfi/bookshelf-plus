"""Application factory: wires settings, database, storage, routers and error handling."""

from __future__ import annotations

from pathlib import Path
from urllib.parse import quote, urlsplit

from fastapi import FastAPI, Request
from fastapi.exception_handlers import http_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.datastructures import Headers
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.gzip import GZipMiddleware
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from . import __version__
from .bodylimit import BodyLimit
from .config import Settings
from .db import init_database
from .deps import PEER_KEY, LoginRequired
from .routers import (
    account,
    admin,
    auth,
    bookorbit,
    kosync,
    library,
    opds,
    reader,
    renaming,
    stats,
    webdav,
    webnovels,
)
from .services.lncrawl import WebnovelClient
from .services.renaming import Renamer
from .services.scanner import LibraryScanner
from .services.webnovels import WebnovelImports
from .storage import Storage
from .templating import render
from .throttle import LoginThrottle

STATIC_DIR = Path(__file__).parent / "static"


class VersionedStaticFiles(StaticFiles):
    """Static files. URLs with ``?v=<content hash>`` (see ``templating.static_url``) never change
    their content, so browsers may keep them without asking again."""

    async def get_response(self, path: str, scope: Scope) -> Response:
        response = await super().get_response(path, scope)
        if response.status_code == 200 and b"v=" in scope.get("query_string", b""):
            response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        return response


class KeepPeer:
    """Remembers the connection's own address before uvicorn's proxy middleware replaces
    ``client`` with ``X-Forwarded-For``: header logins must come from a listed proxy."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] in ("http", "websocket"):
            client = scope.get("client")
            scope[PEER_KEY] = client[0] if client else ""
        await self.app(scope, receive, send)


class GZipPages:
    """gzip for what the server writes itself (pages, JSON, feeds). Files (books, covers, fonts,
    WebDAV) offer byte ranges and go out as they are. Their media type can't tell them apart:
    HTML and TXT books have the types of pages."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        async def behind_gzip(scope: Scope, receive: Receive, gzip_send: Send) -> None:
            target = gzip_send

            async def choose(message: Message) -> None:
                nonlocal target
                start = message["type"] == "http.response.start"
                if start and "accept-ranges" in Headers(raw=message["headers"]):
                    target = send  # a file: past the compression
                await target(message)

            await self.app(scope, receive, choose)

        await GZipMiddleware(behind_gzip, minimum_size=1024, compresslevel=6)(scope, receive, send)


def create_server() -> ASGIApp:
    """The app as ``python -m bookshelf serve`` runs it: proxy headers are handled here (as
    uvicorn would, trusting ``BOOKSHELF_FORWARDED_ALLOW_IPS``), after keeping the connection
    address."""
    from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

    settings = Settings.from_env()
    app = create_app(settings)
    return KeepPeer(ProxyHeadersMiddleware(app, trusted_hosts=settings.forwarded_allow_ips))


SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


def _cross_site(request: Request) -> bool:
    """A browser request started by another site. Device clients send neither header."""
    fetch_site = request.headers.get("sec-fetch-site")
    if fetch_site:
        return fetch_site not in ("same-origin", "none")
    origin = request.headers.get("origin")
    if not origin:
        return False
    host = request.headers.get("x-forwarded-host") or request.headers.get("host", "")
    return origin == "null" or urlsplit(origin).netloc != host.split(",")[0].strip()


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings.from_env()
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    storage = Storage(settings.data_dir, settings.ingest_dir, settings.scan_ignore)
    storage.ensure_dirs()
    storage.remove_stale_uploads()

    app = FastAPI(title="Bookshelf", version=__version__, openapi_url=None)  # no API docs either
    app.state.settings = settings
    app.state.storage = storage
    app.state.throttle = LoginThrottle()
    app.state.sessionmaker = init_database(settings.database_url)

    static = VersionedStaticFiles(directory=STATIC_DIR)
    app.mount("/static", GZipMiddleware(static, minimum_size=1024), name="static")

    # PWA: the manifest and the service worker are public and must sit at the site root
    # (the worker's scope is the path it is served from, and it has to control "/").
    @app.get("/manifest.webmanifest", include_in_schema=False)
    async def web_manifest() -> FileResponse:
        return FileResponse(
            STATIC_DIR / "manifest.webmanifest", media_type="application/manifest+json"
        )

    @app.get("/sw.js", include_in_schema=False)
    async def service_worker() -> FileResponse:
        return FileResponse(
            STATIC_DIR / "sw.js",
            media_type="text/javascript",
            headers={"Cache-Control": "no-cache", "Service-Worker-Allowed": "/"},
        )

    routers = (
        auth,
        library,
        reader,
        stats,
        account,
        renaming,
        admin,
        kosync,
        bookorbit,
        opds,
        webdav,
        webnovels,
    )
    for module in routers:
        app.include_router(module.router)

    app.add_exception_handler(kosync.KosyncError, kosync.kosync_error_handler)
    app.add_exception_handler(LoginRequired, _login_required_handler)
    app.add_exception_handler(StarletteHTTPException, _http_error_handler)
    app.add_exception_handler(RequestValidationError, _validation_error_handler)

    # Added first, so innermost: the middleware below would hide its 413 from FastAPI.
    app.add_middleware(BodyLimit, max_upload_bytes=settings.max_upload_bytes)
    # Inside the check below, which would turn every response into a stream without a length.
    app.add_middleware(GZipPages)

    if settings.auth != "password":
        # Without a login cookie (SameSite=Lax), nothing else stops another website from
        # posting forms to Bookshelf in the user's browser. Requests that sign in with KOSync
        # headers are exempt: apps such as Readest send them from their own origin, and a web
        # page can't add a custom header to a cross-site request (that needs a CORS preflight,
        # which Bookshelf doesn't answer), so they can't be forged.
        @app.middleware("http")
        async def reject_cross_site(request: Request, call_next):
            if (
                request.method not in SAFE_METHODS
                and "x-auth-user" not in request.headers
                and _cross_site(request)
            ):
                return JSONResponse({"error": "Cross-site request refused."}, status_code=403)
            return await call_next(request)

    scanner = LibraryScanner(app.state.sessionmaker, storage, settings.data_dir / "scan.json")
    app.state.scanner = scanner
    app.state.renamer = Renamer(app.state.sessionmaker, storage, scanner.lock)
    app.state.webnovels = WebnovelImports(
        app.state.sessionmaker,
        storage,
        WebnovelClient.from_settings(settings),
        max_bytes=settings.max_upload_bytes,
    )
    scanner.start()  # scans once now, then on the interval chosen in the settings
    return app


async def _login_required_handler(request: Request, _exc: Exception) -> Response:
    if request.url.path.startswith("/api/"):
        return JSONResponse({"error": "Not logged in."}, status_code=401)
    settings: Settings = request.app.state.settings
    if settings.auth == "header":  # there is no login page; the proxy signs people in
        detail = f"Not signed in: the request has no {settings.auth_header} header from the proxy."
        return await _http_error_handler(request, StarletteHTTPException(401, detail))
    htmx = request.headers.get("HX-Request") == "true"
    # htmx fetches fragments: come back to the page the user is on, not to what was asked for.
    if htmx:
        page = urlsplit(request.headers.get("HX-Current-URL", ""))
    else:
        page = request.url if request.method == "GET" else urlsplit("")
    target = "/login"
    if page.path not in ("", "/"):
        target += "?next=" + quote(page.path + (f"?{page.query}" if page.query else ""))
    if htmx:
        return Response(status_code=204, headers={"HX-Redirect": target})
    return RedirectResponse(target, status_code=303)


async def _validation_error_handler(_request: Request, exc: RequestValidationError) -> Response:
    """FastAPI's 422, without echoing the rejected values: a NaN in them can't be written as
    JSON, which would turn the 422 into a 500."""
    errors = [{k: v for k, v in e.items() if k not in ("input", "ctx")} for e in exc.errors()]
    return JSONResponse({"detail": errors}, status_code=422)


async def _http_error_handler(request: Request, exc: StarletteHTTPException) -> Response:
    """Friendly HTML error pages for browsers; JSON for everything else."""
    if "text/html" in request.headers.get("accept", ""):
        return render(
            request,
            "error.html",
            status_code=exc.status_code,
            headers=getattr(exc, "headers", None),
            status=exc.status_code,
            message=exc.detail,
        )
    return await http_exception_handler(request, exc)
