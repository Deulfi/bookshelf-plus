"""Jinja2 environment: template filters, globals and the ``render`` helper."""

from __future__ import annotations

import hashlib
import re
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path

from fastapi import Request
from fastapi.templating import Jinja2Templates
from markupsafe import Markup, escape
from starlette.responses import HTMLResponse

from . import __version__
from .db import utcnow
from .formats import READABLE_FORMATS, SUPPORTED_FORMATS
from .icons import icon

TEMPLATES_DIR = Path(__file__).parent / "templates"

STATUS_LABELS = {
    "all": "All",
    "unfinished": "Unfinished",
    "reading": "Reading",
    "unread": "Unread",
    "finished": "Finished",
}
SORT_LABELS = {
    "recent": "Recently added",
    "updated": "Recently updated",
    "title": "Title",
    "author": "Author",
    "last_read": "Last read",
}


def filesize(num_bytes: int) -> str:
    size = float(num_bytes)
    for unit in ("B", "KB", "MB"):
        if size < 1024:
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} GB"


def timeago(value: datetime | None) -> str:
    if value is None:
        return "never"
    seconds = (utcnow() - value).total_seconds()
    if seconds < 60:
        return "just now"
    for limit, divisor, unit in (
        (3600, 60, "minute"),
        (86400, 3600, "hour"),
        (604800, 86400, "day"),
    ):
        if seconds < limit:
            count = int(seconds // divisor)
            return f"{count} {unit}{'s' if count != 1 else ''} ago"
    return date(value)


def date(value: datetime) -> str:
    return f"{value:%b} {value.day}, {value.year}"


_LOG_STAMP = re.compile(r"^((?:\d{4}-\d\d-\d\d )?\d\d:\d\d) (.*)$")


def log_entries(text: str | None) -> list[tuple[str, str, str]]:
    """A web novel's log as (kind, stamp, text): "ours" for Bookshelf's own lines (they start
    with a time) and "crawler" for the web-novel server's text, consecutive lines together."""
    entries: list[tuple[str, str, str]] = []
    for line in (text or "").splitlines():
        if match := _LOG_STAMP.match(line):
            entries.append(("ours", match.group(1), match.group(2)))
        elif entries and entries[-1][0] == "crawler":
            kind, stamp, body = entries[-1]
            entries[-1] = (kind, stamp, f"{body}\n{line}")
        else:
            entries.append(("crawler", "", line))
    return entries


def isotime(value: datetime) -> str:
    return value.strftime("%Y-%m-%dT%H:%M:%SZ")


def number(value: float | None) -> str:
    if value is None:
        return ""
    return str(int(value)) if float(value).is_integer() else f"{value:g}"


def hue(text: str) -> int:
    """A stable hue (0–359) derived from text, for generated placeholder covers."""
    return int(hashlib.md5(text.encode()).hexdigest()[:4], 16) % 360


def paragraphs(text: str | None) -> Markup:
    parts = [part.strip() for part in re.split(r"\n\s*\n", text or "") if part.strip()]
    return Markup("".join(f"<p>{escape(part)}</p>" for part in parts))


def timestamp(value: datetime) -> int:
    return int(value.replace(tzinfo=UTC).timestamp())


def duration(seconds: int | float | None) -> str:
    """Human reading time: "45 min", "3 h 20 min", "120 h"."""
    minutes = round((seconds or 0) / 60)
    if minutes < 1:
        return "<1 min" if seconds else "0 min"
    hours, minutes = divmod(minutes, 60)
    if not hours:
        return f"{minutes} min"
    if minutes == 0 or hours >= 100:
        return f"{hours} h"
    return f"{hours} h {minutes} min"


def thousands(value: int) -> str:
    return f"{value:,}"


STATIC_DIR = Path(__file__).parent / "static"


@lru_cache(maxsize=64)
def _static_version(path: str) -> str:
    """Content hash, so browsers fetch assets again whenever they change."""
    try:
        return hashlib.md5((STATIC_DIR / path).read_bytes()).hexdigest()[:10]
    except OSError:
        return __version__


def static_url(path: str) -> str:
    return f"/static/{path}?v={_static_version(path)}"


@lru_cache(maxsize=1)
def reader_import_map() -> dict[str, dict[str, str]]:
    """Map every browser reader module (ours and the vendored foliate-js ones they import) to
    its content-hashed URL. Modules imported by other modules are then cached for good and
    still fetched again after an update, just like the entry point. foliate also imports a
    polyfill by its npm name, which no browser that knows import maps needs: it gets an empty
    module."""
    paths = sorted(
        p.relative_to(STATIC_DIR).as_posix()
        for folder in ("reader", "foliate")
        for p in (STATIC_DIR / "js" / folder).rglob("*.js")
    )
    imports = {f"/static/{path}": static_url(path) for path in paths}
    return {"imports": imports | {"construct-style-sheets-polyfill": "data:text/javascript,"}}


templates = Jinja2Templates(directory=TEMPLATES_DIR)
templates.env.filters.update(
    filesize=filesize,
    timeago=timeago,
    log_entries=log_entries,
    date=date,
    isotime=isotime,
    number=number,
    hue=hue,
    paragraphs=paragraphs,
    timestamp=timestamp,
    duration=duration,
    thousands=thousands,
)
templates.env.globals.update(
    icon=icon,
    static=static_url,
    reader_import_map=reader_import_map,
    version=__version__,
    readable_formats=READABLE_FORMATS,
    status_labels=STATUS_LABELS,
    sort_labels=SORT_LABELS,
    upload_accept=",".join(f".{ext}" for ext in SUPPORTED_FORMATS),
)


def render(
    request: Request,
    template: str,
    *,
    status_code: int = 200,
    headers: dict[str, str] | None = None,
    media_type: str | None = None,
    **context: object,
) -> HTMLResponse:
    return templates.TemplateResponse(
        request,
        template,
        context,
        status_code=status_code,
        headers=headers,
        media_type=media_type,
    )
