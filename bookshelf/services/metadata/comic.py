"""Comic book archives (CBZ): first page as cover, ComicInfo.xml if present."""

from __future__ import annotations

import re
import zipfile
from pathlib import Path, PurePosixPath
from xml.etree import ElementTree as ET

from .base import BookMetadata, parse_float, read_cover, read_member, register

_IMAGE_SUFFIXES = (".jpg", ".jpeg", ".png", ".webp", ".gif")


def _natural_key(name: str) -> list[int | str]:
    return [int(part) if part.isdecimal() else part for part in re.split(r"(\d+)", name.lower())]


@register("cbz")
def extract_cbz(path: Path) -> BookMetadata:
    with zipfile.ZipFile(path) as archive:
        pages = sorted(
            (
                info
                for info in archive.infolist()
                if info.filename.lower().endswith(_IMAGE_SUFFIXES)
                and not PurePosixPath(info.filename).name.startswith(".")
            ),
            key=lambda info: _natural_key(info.filename),
        )
        metadata = BookMetadata(cover=read_cover(archive, pages[0]) if pages else None)
        if "ComicInfo.xml" in archive.namelist():
            try:
                info = ET.fromstring(read_member(archive, "ComicInfo.xml"))
            except Exception:  # damaged: the cover still counts
                return metadata

            def text(tag: str) -> str | None:
                value = info.findtext(tag)
                return value.strip() if value and value.strip() else None

            metadata.title = text("Title")
            metadata.series = text("Series")
            metadata.series_index = parse_float(text("Number"))
            metadata.author = text("Writer")
            metadata.description = text("Summary")
            metadata.language = text("LanguageISO")
            metadata.publisher = text("Publisher")
            if not metadata.title and metadata.series:
                number = f" #{text('Number')}" if text("Number") else ""
                metadata.title = f"{metadata.series}{number}"
        return metadata
