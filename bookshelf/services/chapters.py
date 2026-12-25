"""Which chapter a reading position is in, for the progress shown on book pages (EPUB only).

Sync records hold either a KOReader XPointer (``/body/DocFragment[12]/body/...``, written by
KOReader, Readest and the web reader) or an EPUB CFI (``epubcfi(/6/24!...)``, older web reader
records). Both name the spine item, which is matched against the book's table of contents.

Some books keep several chapters in one file, with table-of-contents entries pointing at anchors
(``part0.html#ch5``). For those, the element path of an XPointer is matched against the anchors'
positions in the file (see ``Section``), so the right chapter is found and set.
"""

from __future__ import annotations

import contextlib
import html.entities
import posixpath
import re
import zipfile
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from urllib.parse import unquote
from xml.etree import ElementTree as ET

from ..models import Book
from ..positions import is_xpointer, spine_index
from ..storage import Storage
from .metadata.base import read_member
from .metadata.epub import NS, package_path

_NCX = "{http://www.daisy.org/z3986/2005/ncx/}"
_NCX_TYPE = "application/x-dtbncx+xml"
_XHTML = "{http://www.w3.org/1999/xhtml}"
_EPUB_TYPE = "{http://www.idpf.org/2007/ops}type"
# Positions are written at block level, like the web reader (static/js/reader/xpointer.js).
_INLINE = frozenset(
    {"a", "abbr", "b", "bdi", "bdo", "big", "br", "cite", "code", "del", "dfn", "em", "font", "i"}
    | {"img", "ins", "kbd", "mark", "q", "rp", "rt", "ruby", "s", "samp", "small", "span"}
    | {"strike", "strong", "sub", "sup", "time", "tt", "u", "var", "wbr"}
)
_PICTURES = frozenset({"img", "svg"})
_XML_ENTITIES = frozenset({"amp", "lt", "gt", "quot", "apos"})
_ENTITY = re.compile(r"&([A-Za-z][A-Za-z0-9]*);")
_PATH_SEGMENT = re.compile(r"^([^[\].()]+)(?:\[(\d+)\])?(?:\.\d+)?$")
# Table-of-contents titles of front matter: leading entries named like this are not counted as
# chapters. Keep in step with FRONT_MATTER in static/js/reader/elements/progress.js.
FRONT_MATTER = re.compile(
    r"^(?:cover|(?:half[- ]|full[- ])?title(?: page)?|copyright|table of contents|contents"
    r"|dedication|epigraph|acknowledge?ments?|about (?:the|this) (?:author|book)|also by|praise"
    r"|newsletter|maps?|characters|dramatis personae|front matter|colophon|credits"
    r"|information)\b",  # lncrawl's web novels open with an "Information" page
    re.IGNORECASE,
)


@dataclass(frozen=True)
class Outline:
    """Spine length and the table of contents as (spine index, title), in reading order.
    ``spine_sizes`` (uncompressed bytes per spine item) turns positions into percentages.
    ``anchors`` holds each TOC entry's ``#fragment`` (or None); ``source`` and ``spine_hrefs``
    let ``section`` read a spine file when anchors need resolving. ``fixed_pages`` is a picture
    book, where every spine item is a page of a fixed size."""

    spine_length: int
    toc: tuple[tuple[int, str], ...]
    spine_sizes: tuple[int, ...] = ()
    anchors: tuple[str | None, ...] = ()
    spine_hrefs: tuple[str, ...] = field(default=(), compare=False)
    source: tuple[str, int, int] | None = field(default=None, compare=False)
    fixed_pages: bool = False

    @property
    def front_matter(self) -> int:
        """Leading TOC entries that are front matter by title (cover, contents, copyright…).
        Chapter numbers start after them; at least one entry always stays a chapter."""
        skip = 0
        while skip < len(self.toc) - 1 and FRONT_MATTER.match(self.toc[skip][1].strip()):
            skip += 1
        return skip

    @property
    def chapter_total(self) -> int:
        return len(self.toc) - self.front_matter if self.toc else self.spine_length

    @property
    def chapter_kind(self) -> str:
        """What is counted: chapters, or "Section" (spine items) without a table of contents."""
        return "Chapter" if self.toc else "Section"

    def chapter_at(
        self, position: str | None = None, fraction: float | None = None
    ) -> Chapter | None:
        """The chapter at a sync position, or without one, at ``fraction`` of the book. None
        before the first chapter and for positions that don't name a place in this book."""
        if position:
            index = spine_index(position)
        elif fraction is not None:
            # Only read the chapter's file when the table of contents points inside it.
            fraction = min(max(fraction, 0.0), 1.0)
            index = self.index_at(fraction)
            if _has_anchors(self, index):
                position = position_at(self, fraction)
        else:
            index = None
        return None if index is None else _chapter_in(self, index, position)

    @property
    def chapter_titles(self) -> list[str]:
        """Titles of the chapters, in the order they are numbered; empty without a TOC."""
        return [title for _, title in self.toc[self.front_matter :]]

    def fraction_at(self, index: int, share: float = 0.0) -> float:
        """Share of the book before spine item ``index`` (plus ``share`` of that item)."""
        total = sum(self.spine_sizes)
        if not total:
            return (index + share) / self.spine_length if self.spine_length else 0.0
        return (sum(self.spine_sizes[:index]) + share * self.spine_sizes[index]) / total

    def index_at(self, fraction: float) -> int:
        """Spine item that contains ``fraction`` of the book."""
        total = sum(self.spine_sizes)
        if not total:
            return min(self.spine_length - 1, max(0, int(fraction * self.spine_length)))
        position = fraction * total
        for index, size in enumerate(self.spine_sizes):
            position -= size
            if position < 0:
                return index
        return len(self.spine_sizes) - 1

    def share_in(self, index: int, fraction: float) -> float:
        """Which share (0–1) of spine item ``index`` lies at ``fraction`` of the book."""
        total = sum(self.spine_sizes)
        if not total or not self.spine_sizes[index]:
            return 0.0
        before = sum(self.spine_sizes[:index])
        return min(1.0, max(0.0, (fraction * total - before) / self.spine_sizes[index]))

    def anchor(self, number: int) -> str | None:
        """The ``#fragment`` of TOC entry ``number`` (1-based, front matter included), if any."""
        return self.anchors[number - 1] if len(self.anchors) >= number else None

    def section(self, index: int) -> Section | None:
        """Block elements of spine item ``index``, or None if it can't be read."""
        if self.source is None or index >= len(self.spine_hrefs) or not self.spine_hrefs[index]:
            return None
        path, mtime_ns, size = self.source
        try:
            return _section(path, mtime_ns, size, self.spine_hrefs[index])
        except Exception:  # zipfile raises many types for damaged files; they must not stop a scan
            return None


@dataclass(frozen=True)
class Section:
    """The block elements of one spine file in document order, as KOReader XPointer paths
    relative to ``<body>`` (``"div/p[3]"``), and which block holds each ``id``."""

    paths: tuple[str, ...]
    ids: dict[str, int] = field(compare=False)
    orders: dict[str, int] = field(compare=False)  # path -> position in ``paths``
    # How many texts and pictures come before each block, and in all. Chapters are found by this:
    # with nothing to see in between, an empty line and the block after it are the same place.
    starts: tuple[int, ...] = field(compare=False)

    def order_of(self, path: str) -> int | None:
        """Order of the deepest block an XPointer path (after ``.../body``) points into."""
        segments = []
        for segment in path.strip("/").split("/"):
            if not segment or segment.startswith("text()"):
                break
            match = _PATH_SEGMENT.match(segment)
            if not match:
                break
            name, number = match.group(1).lower(), match.group(2)
            segments.append(f"{name}[{number}]" if number else name)
        orders = self.orders
        while segments:
            order = orders.get("/".join(segments))
            if order is not None:
                return order
            # Readers differ on [1] for a single child of its name; try without it too.
            last = segments[-1]
            if last.endswith("[1]"):
                order = orders.get("/".join([*segments[:-1], last[:-3]]))
                if order is not None:
                    return order
            segments.pop()
        return None

    def share(self, order: int) -> float:
        return order / len(self.paths) if self.paths else 0.0

    def path_at(self, share: float) -> str:
        if not self.paths:
            return ""
        return self.paths[min(len(self.paths) - 1, max(0, int(share * len(self.paths))))]


@dataclass(frozen=True)
class Chapter:
    number: int  # 1-based
    total: int
    title: str | None  # None when the book has no usable table of contents


def outline_of(storage: Storage, book: Book) -> Outline | None:
    """Spine and table of contents of an EPUB, or None for other formats and broken files."""
    if book.format != "epub":
        return None
    path = storage.find_book_file(book)
    return None if path is None else outline_of_path(path)


def outline_of_path(path: Path) -> Outline | None:
    """``outline_of`` for an EPUB file that isn't (yet) a book's, e.g. a download to compare."""
    try:
        stat = path.stat()
        outline = _outline(str(path), stat.st_mtime_ns, stat.st_size)
    except Exception:  # zipfile raises many types for damaged files; they must not stop a scan
        return None
    return outline if outline.spine_length else None


def xpointer(index: int, path: str = "") -> str:
    """KOReader XPointer for the start of spine item ``index`` (or a block inside it)."""
    return f"/body/DocFragment[{index + 1}]/body" + (f"/{path}" if path else "")


def chapter_start(outline: Outline, number: int) -> int:
    """Spine item where chapter ``number`` (1-based, see ``Outline.chapter_at``) starts."""
    if outline.toc:
        return outline.toc[number - 1 + outline.front_matter][0]
    return number - 1


def chapter_position(outline: Outline, number: int) -> tuple[str, float]:
    """XPointer and book fraction of the start of chapter ``number`` (1-based). Chapters that
    start at an anchor inside a file start at that anchor's block."""
    index = chapter_start(outline, number)
    anchor = outline.anchor(number + outline.front_matter) if outline.toc else None
    section = outline.section(index) if anchor else None
    order = section.ids.get(anchor) if section and anchor else None
    if order is None or order == 0:
        return xpointer(index), outline.fraction_at(index)
    return xpointer(index, section.paths[order]), outline.fraction_at(index, section.share(order))


def position_at(outline: Outline, fraction: float) -> str:
    """XPointer of the block at ``fraction`` of the book (100% is the last block)."""
    index = outline.index_at(fraction)
    section = outline.section(index)
    if section is None or not section.paths:
        return xpointer(index)
    return xpointer(index, section.path_at(outline.share_in(index, fraction)))


def _path_in_file(progress: str) -> str:
    """The element path of an XPointer inside its spine file ("/div/p[3]")."""
    return progress.partition("]/body")[2]


def fraction_of(outline: Outline, progress: str | None) -> float | None:
    """Book fraction (0–1) at a KOReader XPointer, or None for other position formats and
    positions past the end of the book. Used when a book's file is replaced: the position
    still fits the new file, but the percentage saved with it was measured on the old one."""
    if not is_xpointer(progress):
        return None
    index = spine_index(progress)
    if index is None or index >= outline.spine_length:
        return None
    if outline.fixed_pages:  # a page on the screen counts as read, like in the web reader
        return outline.fraction_at(index, 1.0)
    path = _path_in_file(progress)
    section = outline.section(index) if path.strip("/") else None
    order = section.order_of(path) if section else None
    share = section.share(order) if section and order else 0.0
    return min(1.0, max(0.0, outline.fraction_at(index, share)))


def _chapter_in(outline: Outline, index: int, progress: str | None = None) -> Chapter | None:
    if index >= outline.spine_length:
        return None
    if not outline.toc:
        return Chapter(index + 1, outline.spine_length, None)
    here = _order_in(outline, index, progress)
    # Several entries can point into one file (anchors). With a position inside the file, the
    # last entry whose anchor is at or before it wins; without one, the file's first entry.
    number = 0
    first_in_file = 0
    for position, (spine, _title) in enumerate(outline.toc, start=1):
        if spine < index:
            number = position
        elif spine == index:
            if here is None:
                number = position
                break
            first_in_file = first_in_file or position
            if _anchor_order(outline, index, position) <= here:
                number = position
        else:
            break
    if here is not None and first_in_file and number < first_in_file:
        number = number or first_in_file  # before the file's first anchor: previous chapter
    skip = outline.front_matter
    if number <= skip:
        return None  # before the first chapter (cover, title page, contents)
    return Chapter(number - skip, len(outline.toc) - skip, outline.toc[number - 1][1])


def _has_anchors(outline: Outline, index: int) -> bool:
    return any(
        spine == index and outline.anchor(n) for n, (spine, _) in enumerate(outline.toc, start=1)
    )


def _order_in(outline: Outline, index: int, progress: str | None) -> int | None:
    """Place (``Section.starts``) of an XPointer position inside spine item ``index``, when that
    file holds anchored TOC entries (otherwise None: the file's first entry is good enough)."""
    if not is_xpointer(progress) or not _has_anchors(outline, index):
        return None
    section = outline.section(index)
    if section is None:
        return None
    return section.starts[section.order_of(_path_in_file(progress)) or 0]


def _anchor_order(outline: Outline, index: int, number: int) -> int:
    anchor = outline.anchor(number)
    section = outline.section(index) if anchor else None
    return section.starts[section.ids.get(anchor, 0)] if section else 0


@lru_cache(maxsize=8)  # a web novel's can take half a megabyte
def _outline(path: str, mtime_ns: int, size: int) -> Outline:
    """Parsed once per file version; web novels can have thousands of TOC entries."""
    with zipfile.ZipFile(path) as archive:
        opf_path = package_path(archive)
        base = posixpath.dirname(opf_path)
        package = ET.fromstring(read_member(archive, opf_path))
        manifest = {
            item.get("id"): item for item in package.findall(".//opf:manifest/opf:item", NS)
        }
        spine_ids = [ref.get("idref") for ref in package.findall(".//opf:spine/opf:itemref", NS)]
        # shortcut: misses older books that say it only in Apple's or Kobo's display-options.xml,
        # read that file too if one turns up
        layout = package.findtext(".//opf:meta[@property='rendition:layout']", "", NS)
        sizes = {info.filename: info.file_size for info in archive.infolist()}
        position = {}
        spine_sizes = []
        spine_hrefs = []
        for i, idref in enumerate(spine_ids):
            item = manifest.get(idref)
            href = _join(base, item.get("href", "")) if item is not None else ""
            if href:
                position.setdefault(href, i)
            spine_hrefs.append(href)
            spine_sizes.append(sizes.get(href, 0))

        entries: list[tuple[str, str, str | None]] = []  # (archive path, title, fragment)
        nav = next(
            (i for i in manifest.values() if "nav" in (i.get("properties") or "").split()), None
        )
        if nav is not None:
            with contextlib.suppress(Exception):  # missing or damaged: the spine still counts
                entries = _nav_entries(archive, _join(base, nav.get("href", "")))
        if not entries:
            spine = package.find(".//opf:spine", NS)
            ncx = manifest.get(spine.get("toc") if spine is not None else None)
            if ncx is None:
                ncx = next(
                    (i for i in manifest.values() if i.get("media-type") == _NCX_TYPE),
                    None,
                )
            if ncx is not None:
                with contextlib.suppress(Exception):
                    entries = _ncx_entries(archive, _join(base, ncx.get("href", "")))

    kept = [(href, title, fragment) for href, title, fragment in entries if href in position]
    return Outline(
        len(spine_ids),
        tuple((position[href], title) for href, title, _ in kept),
        tuple(spine_sizes),
        anchors=tuple(fragment for _, _, fragment in kept),
        spine_hrefs=tuple(spine_hrefs),
        source=(path, mtime_ns, size),
        fixed_pages=layout.strip() == "pre-paginated",
    )


@lru_cache(maxsize=32)
def _section(path: str, _mtime_ns: int, _size: int, href: str) -> Section:
    """Block elements of one spine file, parsed once per file version."""
    with zipfile.ZipFile(path) as archive:
        root = _xhtml(archive, href)
    body = next((el for el in root.iter() if _local(el.tag) == "body"), None)
    paths: list[str] = []
    ids: dict[str, int] = {}
    orders: dict[str, int] = {}
    starts = [0]
    if body is not None:
        _walk(body, "", paths, ids, orders, starts, None)
    last = max(len(paths) - 1, 0)  # for a mark after the last block
    ids = {name: min(order, last) for name, order in ids.items()}
    return Section(tuple(paths), ids, orders, tuple(starts))


def _walk(
    element: ET.Element,
    prefix: str,
    paths: list[str],
    ids: dict[str, int],
    orders: dict[str, int],
    starts: list[int],
    block: int | None,
) -> None:
    """Collect block paths in document order; the last of ``starts`` counts on. Inline elements
    and their ids belong to the block around them, or between two blocks to the next one: books
    converted from Kindle files mark chapters there. The web reader writes positions like this
    too; Readest names the mark itself."""
    children = [child for child in element if isinstance(child.tag, str)]
    counts: dict[str, int] = {}
    for child in children:
        counts[_local(child.tag)] = counts.get(_local(child.tag), 0) + 1
    seen: dict[str, int] = {}
    starts[-1] += _has_text(element.text)
    for child in children:
        name = _local(child.tag)
        seen[name] = seen.get(name, 0) + 1
        segment = f"{name}[{seen[name]}]" if counts[name] > 1 else name
        path = f"{prefix}/{segment}" if prefix else segment
        order = len(paths)
        if name in _INLINE:
            if order - 1 == block:
                order = block
            else:
                orders[path] = order
            _collect_ids(child, ids, order)
            starts[-1] += _shows_something(child)
        else:
            paths.append(path)
            orders[path] = order
            starts.append(starts[-1] + (name in _PICTURES))
            if child_id := child.get("id"):
                ids.setdefault(child_id, order)
            _walk(child, path, paths, ids, orders, starts, order)
        starts[-1] += _has_text(child.tail)


def _collect_ids(element: ET.Element, ids: dict[str, int], order: int) -> None:
    for inner in element.iter():
        if isinstance(inner.tag, str) and (inner_id := inner.get("id")):
            ids.setdefault(inner_id, order)


def _has_text(text: str | None) -> bool:
    return bool(text and text.strip())


def _shows_something(element: ET.Element) -> bool:
    return any(map(_has_text, element.itertext())) or any(
        _local(inner.tag) in _PICTURES for inner in element.iter()
    )


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower()


def _replace_entity(match: re.Match[str]) -> str:
    name = match.group(1)
    if name in _XML_ENTITIES:
        return match.group(0)
    char = html.entities.html5.get(name + ";")
    return char if char is not None else match.group(0)


def _xhtml(archive: zipfile.ZipFile, name: str) -> ET.Element:
    """The root element of an XHTML file or an NCX: these often use HTML entities (&nbsp;) that
    XML doesn't know."""
    data = read_member(archive, name)
    try:
        return ET.fromstring(data)
    except (ET.ParseError, LookupError, ValueError):  # the last two: encodings expat can't read
        return ET.fromstring(_ENTITY.sub(_replace_entity, data.decode("utf-8", "replace")))


def _join(base: str, href: str) -> str:
    return posixpath.normpath(posixpath.join(base, unquote(href.split("#", 1)[0])))


def _fragment(href: str) -> str | None:
    if "#" not in href:
        return None
    return unquote(href.split("#", 1)[1]) or None


def _nav_entries(archive: zipfile.ZipFile, nav_path: str) -> list[tuple[str, str, str | None]]:
    root = _xhtml(archive, nav_path)
    base = posixpath.dirname(nav_path)
    navs = list(root.iter(f"{_XHTML}nav"))
    toc = next((n for n in navs if n.get(_EPUB_TYPE) == "toc"), navs[0] if navs else None)
    if toc is None:
        return []
    return [
        (
            _join(base, a.get("href", "")),
            " ".join("".join(a.itertext()).split()),
            _fragment(a.get("href", "")),
        )
        for a in toc.iter(f"{_XHTML}a")
        if a.get("href")
    ]


def _ncx_entries(archive: zipfile.ZipFile, ncx_path: str) -> list[tuple[str, str, str | None]]:
    root = _xhtml(archive, ncx_path)
    base = posixpath.dirname(ncx_path)
    entries = []
    for point in root.iter(f"{_NCX}navPoint"):  # document order = reading order
        content = point.find(f"{_NCX}content")
        label = point.find(f"{_NCX}navLabel/{_NCX}text")
        if content is None or not content.get("src"):
            continue
        title = " ".join((label.text or "").split()) if label is not None else ""
        src = content.get("src", "")
        entries.append((_join(base, src), title, _fragment(src)))
    return entries
