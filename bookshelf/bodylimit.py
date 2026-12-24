"""Caps how much of a request body is accepted.

FastAPI reads the whole body (JSON into memory, uploads into a temporary file) before it runs the
endpoint's dependencies, the login check among them. Without a cap, anyone who can reach the server
could fill its memory or disk with one request. So only signed-in users get the cap for uploads.
"""

from __future__ import annotations

from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from .deps import optional_user
from .services.metadata.base import MAX_COVER_BYTES

MB = 1024 * 1024
MAX_BODY_BYTES = 4 * MB  # everything but uploads: forms, reader config, sync and statistics JSON


def _signed_in(scope: Scope) -> bool:
    request = Request(scope)
    state = request.app.state
    try:
        with state.sessionmaker() as db:
            return optional_user(request, db, state.settings) is not None
    except HTTPException:  # the login header didn't come from a listed proxy
        return False


class BodyLimit:
    """Refuses bodies over the limit with a 413 when the app reads them. The rest of the body is
    received and dropped first: browsers only show an answer once they have sent everything.
    An upload without a login is cut off instead, so that the login check answers it."""

    def __init__(self, app: ASGIApp, max_upload_bytes: int) -> None:
        self.app = app
        self.max_upload_bytes = max(max_upload_bytes, MAX_COVER_BYTES) + MB  # multipart framing

    def _limit(self, path: str) -> int | None:
        if path.startswith("/webdav"):
            return None  # checks the login first, then counts what it writes
        if path == "/api/books" or path.startswith("/books/"):  # book files and covers
            return self.max_upload_bytes
        return MAX_BODY_BYTES

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        limit = self._limit(scope["path"]) if scope["type"] == "http" else None
        if limit is None:
            await self.app(scope, receive, send)
            return
        upload = limit > MAX_BODY_BYTES and scope["method"] == "POST"
        cut_off = upload and not await run_in_threadpool(_signed_in, scope)
        if cut_off:
            limit = MAX_BODY_BYTES
        length = dict(scope["headers"]).get(b"content-length", b"")
        too_large = length.isdigit() and int(length) > limit
        size = 0

        async def limited() -> Message:
            nonlocal size
            message = await receive()
            size += len(message.get("body", b""))
            if not too_large and size <= limit:
                return message
            while message["type"] == "http.request" and message.get("more_body"):
                message = await receive()
            if message["type"] == "http.disconnect":
                return message
            if cut_off:
                return {"type": "http.request", "body": b"", "more_body": False}
            raise HTTPException(413, "The upload is larger than the server allows.")

        await self.app(scope, limited, send)
