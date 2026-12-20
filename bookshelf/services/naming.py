"""File naming patterns: where a book's file goes below the library root.

A pattern is text with three kinds of markup:

    {title}                 a token, replaced by the book's value
    {author|Unknown Author} a token with a fallback for an empty value
    [Vol {seriesIndex} - ]  an optional group, dropped when a token inside it is empty
    /                       starts a new folder

The extension is always appended, so the last part of the pattern is the file name; when that
comes out empty, the title is used. Values are cleaned before they are inserted (no "/" or
Windows-invalid characters), so a value can never add a folder level or escape the library root,
and every folder and file name is cleaned again after rendering. Empty folder names are left out.

Pure functions: no FastAPI, no file system.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from functools import lru_cache

from ..models import Book

# Audiobookshelf's folders (it reads the volume number from "Vol 2 - Title"); the file keeps the
# name it was uploaded with.
DEFAULT_PATTERN = "[{author}/][{series}/][Vol {seriesIndex} - ]{title}/{originalFilename}"
MAX_PATTERN_LENGTH = 500

# Token name -> label shown on the settings page.
TOKENS: dict[str, str] = {
    "title": "Title",
    "author": "Author",
    "series": "Series",
    "seriesIndex": "Series number",
    "language": "Language",
    "publisher": "Publisher",
    "originalFilename": "Uploaded file name",
}

# Characters that cannot appear in a Windows file or directory name.
_INVALID_CHARS = re.compile(r"[\\/:*?\"<>|\x00-\x1f\x7f]")
_VALUE_LIMIT = 100
_SEGMENT_LIMIT = 110
# Linux allows 255 bytes per name, and a Chinese character takes 3, an emoji 4. This leaves room
# for " (2)", the extension and the temporary name of ``Storage.replace_book_file``.
_SEGMENT_BYTES = 200
# Device names Windows and SMB shares refuse, with or without an extension.
_RESERVED = re.compile(r"(con|prn|aux|nul|com[0-9¹²³]|lpt[0-9¹²³]) *(\.|$)", re.IGNORECASE)


class NamingError(ValueError):
    """A pattern that cannot be used; the message is shown to the user."""


def clean(value: str | None, limit: int = _VALUE_LIMIT) -> str:
    """A string that is safe as (part of) one file or folder name."""
    # One spelling for "é", which can be one character or two: the same author, one folder.
    value = unicodedata.normalize("NFC", value or "")
    value = _INVALID_CHARS.sub(" ", value)
    value = " ".join(value.split())[:limit]
    # Windows/SMB shares reject names ending in a dot or space; "." and ".." must never
    # survive, or an author called ".." would escape the library folder.
    return value.strip(" .")


def _clean_segment(value: str) -> str:
    """A complete folder or file name (without extension) that every file system accepts."""
    value = clean(value, _SEGMENT_LIMIT)
    value = value.encode()[:_SEGMENT_BYTES].decode(errors="ignore").strip(" .")
    return f"_{value}" if _RESERVED.match(value) else value


@dataclass(frozen=True)
class BookFields:
    title: str | None = None
    author: str | None = None
    series: str | None = None
    series_index: float | None = None
    language: str | None = None
    publisher: str | None = None
    original_filename: str | None = None

    @classmethod
    def of(cls, book: Book) -> BookFields:
        return cls(
            title=book.title,
            author=book.author,
            series=book.series,
            series_index=book.series_index,
            language=book.language,
            publisher=book.publisher,
            original_filename=book.original_filename,
        )

    def values(self) -> dict[str, str]:
        """Cleaned token values ("" when missing)."""
        title = clean(self.title) or "book"
        series = clean(self.series)
        index = self.series_index
        # A series named exactly like the book, with no volume number, is just a redundant
        # folder level (Author/Title/Title/Title.ext); treat it as no series at all.
        if series == title and index is None:
            series = ""
        number = ""
        # A number means nothing without its series.
        if series and index is not None:
            number = str(int(index) if float(index).is_integer() else index)
        stem = (self.original_filename or "").rsplit("/", 1)[-1]
        if "." in stem:
            stem = stem.rsplit(".", 1)[0]
        return {
            "title": title,
            "author": clean(self.author),
            "series": series,
            "seriesIndex": number,
            "language": clean(self.language),
            "publisher": clean(self.publisher),
            "originalFilename": clean(stem),
        }


# --- Parsing ------------------------------------------------------------------------------------

# Nodes: a str (a literal character), a _Token, or a _Group.


@dataclass(frozen=True)
class _Token:
    name: str
    fallback: str | None


@dataclass(frozen=True)
class _Group:
    nodes: tuple


@lru_cache(maxsize=32)  # a bulk rename renders one pattern for every book
def parse(pattern: str) -> tuple:
    """The pattern as nodes; raises NamingError with a readable message."""
    if len(pattern) > MAX_PATTERN_LENGTH:
        raise NamingError(f"The pattern is too long (at most {MAX_PATTERN_LENGTH} characters).")
    stack: list[list] = [[]]
    i = 0
    while i < len(pattern):
        char = pattern[i]
        if char == "{":
            end = pattern.find("}", i)
            if end < 0:
                raise NamingError("A “{” is not closed with “}”.")
            inner = pattern[i + 1 : end]
            if "{" in inner or "[" in inner or "]" in inner:
                raise NamingError("A “{” is not closed with “}”.")
            name, sep, fallback = inner.partition("|")
            name = name.strip()
            if name not in TOKENS:
                known = ", ".join("{" + t + "}" for t in TOKENS)
                raise NamingError(f"Unknown token “{{{name}}}”. Available: {known}.")
            stack[-1].append(_Token(name, fallback if sep else None))
            i = end + 1
            continue
        if char == "}":
            raise NamingError("A “}” has no matching “{”.")
        if char == "[":
            stack.append([])
        elif char == "]":
            if len(stack) == 1:
                raise NamingError("A “]” has no matching “[”.")
            group = _Group(tuple(stack.pop()))
            stack[-1].append(group)
        else:
            stack[-1].append(char)
        i += 1
    if len(stack) > 1:
        raise NamingError("A “[” is not closed with “]”.")
    return tuple(stack[0])


def _expand(nodes: tuple, values: dict[str, str], *, in_group: bool = False) -> str:
    """The nodes as text. An empty token empties the optional group it is in; outside any group
    it just leaves its place empty."""
    out = []
    for node in nodes:
        if isinstance(node, str):
            out.append(node)
        elif isinstance(node, _Group):
            out.append(_expand(node.nodes, values, in_group=True))
        else:
            value = values[node.name] or clean(node.fallback)
            if in_group and not value:
                return ""
            out.append(value)
    return "".join(out)


def split(pattern: str, fields: BookFields) -> tuple[list[str], str]:
    """The folders and the file name (without extension) for ``fields``."""
    values = fields.values()
    text = _expand(parse(pattern), values)
    parts = [_clean_segment(part) for part in text.split("/")]
    name = parts.pop() or _clean_segment(values["title"])
    return [p for p in parts if p], name


def render(pattern: str, fields: BookFields, fmt: str) -> str:
    """The relative path ("Author/Title/Title.epub") for ``fields`` and the extension ``fmt``."""
    folders, name = split(pattern, fields)
    return "/".join([*folders, f"{name}.{fmt}"])


SAMPLE = BookFields(
    title="Ancillary Sword",
    author="Ann Leckie",
    series="Imperial Radch",
    series_index=2,
    language="en",
    publisher="Orbit",
    original_filename="ancillary-sword.epub",
)


def validate(pattern: str) -> str:
    """The pattern, stripped, if it can be used; raises NamingError otherwise."""
    pattern = pattern.strip()
    if not pattern:
        raise NamingError("The pattern is empty.")
    nodes = parse(pattern)
    if not any(isinstance(n, (_Token, _Group)) for n in nodes):
        raise NamingError("The pattern has no tokens, so every book would get the same name.")
    if not clean(_expand(nodes, SAMPLE.values()).rsplit("/", 1)[-1]):
        raise NamingError("The pattern must end with a file name, not with “/”.")
    return pattern
