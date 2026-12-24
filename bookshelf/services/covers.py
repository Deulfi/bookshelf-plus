"""Cover thumbnails: any image Pillow can read is normalized to a small JPEG."""

from __future__ import annotations

import contextlib
import io
import logging
from pathlib import Path

from PIL import Image, ImageOps

log = logging.getLogger(__name__)

COVER_MAX_SIZE = (600, 900)


def save_cover(data: bytes, target: Path) -> bool:
    """Write a JPEG thumbnail of ``data`` to ``target``. Returns False for unreadable images."""
    try:
        with Image.open(io.BytesIO(data)) as image:
            image.draft("RGB", COVER_MAX_SIZE)  # fast JPEG downscaling while decoding
            with contextlib.suppress(Exception):  # damaged EXIF data; the picture can be fine
                ImageOps.exif_transpose(image, in_place=True)  # phones store photos sideways
            image.thumbnail(COVER_MAX_SIZE)
            image = image.convert("RGB")
            target.parent.mkdir(parents=True, exist_ok=True)
            image.save(target, "JPEG", quality=85, optimize=True, progressive=True)
        return True
    except Exception:  # Pillow raises all sorts of errors for damaged images (SyntaxError, ...)
        log.info("Could not process cover image for %s", target.name, exc_info=True)
        return False
