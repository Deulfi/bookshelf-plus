"""File storage layout below the data directory.

<data_dir>/books/<user_id>/...   each user's library folder (Author/Series/Vol 1 - Title/...)
<data_dir>/covers/<book_id>.jpg  cover thumbnails
<data_dir>/tmp/                 in-progress uploads
<data_dir>/files/<user_id>/     WebDAV files (e.g. KOReader statistics)
<data_dir>/reader/              optional web reader overrides (*.json) and fonts/

By default books are stored like Audiobookshelf expects them, one folder per book, below the
user's library root (an administrator can change this with a pattern, see services/naming.py):

    <Author>/<Series>/Vol <n> - <Title>/<file>   (in a series; "<Title>" without a number)
    <Author>/<Title>/<file>                       (no series)
    <Title>/<file>                                (no author)

<file> is the name the book was uploaded with (the title if that name is unusable).

The library root is books/<user_id>/ by default, or the shared ingest_dir (e.g. a NAS share)
when it is set. Files already in a library root are registered in place by a scan, whatever
their layout; only uploads and metadata edits use the one above. Book.file_path is always
relative to the library root the file lives in.

Scans skip files and folders whose name starts with "." (e.g. Syncthing's .stfolder) and names
matching the ``scan_ignore`` patterns (BOOKSHELF_SCAN_IGNORE) or the ones an administrator set on
the settings page (``extra_ignore``).
"""

from __future__ import annotations

import contextlib
import errno
import logging
import os
import re
import shutil
import stat
import time
import uuid
from collections.abc import Iterator
from fnmatch import fnmatchcase
from pathlib import Path, PurePosixPath
from typing import Protocol

from sqlalchemy import select
from sqlalchemy.orm import Session

from .formats import detect_format
from .models import Book
from .services import naming

logger = logging.getLogger(__name__)


class BookFile(Protocol):
    """What locating a book's file needs: a ``Book``, or a row of just these columns."""

    @property
    def id(self) -> int: ...
    @property
    def user_id(self) -> int: ...
    @property
    def file_path(self) -> str: ...
    @property
    def file_size(self) -> int: ...


# Usernames as allowed by services/users.py; safe to use as a file name.
_SAFE_FILE_NAME = re.compile(r"^[a-z0-9][a-z0-9._@-]{0,63}$")


class Storage:
    def __init__(
        self, root: Path, ingest_dir: Path | None = None, scan_ignore: tuple[str, ...] = ()
    ) -> None:
        self.root = root
        self.books_dir = root / "books"
        self.covers_dir = root / "covers"
        self.tmp_dir = root / "tmp"
        self.files_dir = root / "files"
        self.reader_dir = root / "reader"  # optional web reader config and fonts
        self.ingest_dir = ingest_dir
        # From BOOKSHELF_SCAN_IGNORE.
        self.scan_ignore = tuple(p.casefold() for p in scan_ignore if p)
        # Set on the settings page (``LibraryScanner.set_ignore``), on top of the environment's.
        self.extra_ignore: tuple[str, ...] = ()
        # Set on the settings page (``LibraryScanner.set_naming_pattern``).
        self.naming_pattern = naming.DEFAULT_PATTERN

    def _ignored_name(self, name: str) -> bool:
        folded = name.casefold()
        return name.startswith(".") or any(
            fnmatchcase(folded, p) for p in (*self.scan_ignore, *self.extra_ignore)
        )

    @staticmethod
    def is_hidden(relative: str) -> bool:
        """True if a path below a library root has a part starting with "." (Syncthing's
        .stfolder, sync temp files): always skipped, whatever the ignore patterns say."""
        return any(part.startswith(".") for part in PurePosixPath(relative).parts)

    def library_files(self, root: Path) -> Iterator[Path]:
        """Files below ``root`` that scans look at, in a stable order; ignored folders are
        never entered."""
        for directory, folders, files in os.walk(root):
            folders[:] = sorted(f for f in folders if not self._ignored_name(f))
            for name in sorted(files):
                if not self._ignored_name(name):
                    yield Path(directory) / name

    def ensure_dirs(self) -> None:
        for directory in (self.books_dir, self.covers_dir, self.tmp_dir, self.files_dir):
            directory.mkdir(parents=True, exist_ok=True)
        with contextlib.suppress(OSError):  # optional: no reason not to start
            self.reader_dir.mkdir(exist_ok=True)

    def remove_stale_uploads(self) -> None:
        """Delete the temp files of uploads that a stopped server left behind. Only ones older
        than a day: another process may be writing into the same folders."""
        limit = time.time() - 86400
        for path in [*self.tmp_dir.glob("*"), *self.files_dir.glob("*/.upload-*")]:
            try:
                if path.is_file() and path.stat().st_mtime < limit:
                    path.unlink()
            except OSError as error:
                logger.warning("Could not delete %s: %s", path, error)

    def _roots(self, user_id: int) -> tuple[Path, ...]:
        """The folders a user's books can be in: those from before the shared folder was set up
        stay in the user's own."""
        own = self.books_dir / str(user_id)
        return (own,) if self.ingest_dir is None else (own, self.ingest_dir)

    def _locate(self, book: BookFile) -> tuple[Path, Path] | None:
        """The library root ``book``'s file is in, and the file. If both roots have a file at its
        path, the shared one can be someone else's: the file with the known size counts, or else
        the user's own."""
        found = None
        for root in self._roots(book.user_id):
            path = root / book.file_path
            size = _file_size(path)
            if size == book.file_size:
                return root, path
            if size is not None:
                found = found or (root, path)
        return found

    def own_file(self, book: BookFile) -> Path | None:
        """``book``'s file if it is in the user's own folder, whatever the shared one has."""
        path = self.books_dir / str(book.user_id) / book.file_path
        return path if _file_size(path) == book.file_size else None

    def library_root(self, user_id: int) -> Path:
        """Where a user's books live: the shared ingest folder, or ``books/<user_id>/``."""
        if self.ingest_dir is not None:
            return self.ingest_dir
        return self.books_dir / str(user_id)

    def book_relative_path(self, book: Book) -> str:
        """Where ``book`` belongs, following the file naming pattern."""
        return naming.render(self.naming_pattern, naming.BookFields.of(book), book.format)

    def new_temp_path(self) -> Path:
        return self.tmp_dir / uuid.uuid4().hex

    def is_taken(self, user_id: int, relative: str | Path, own: Path | None = None) -> bool:
        """True if one of the folders the user's books can be in has a file at ``relative``: a
        book's path doesn't say which folder it is in.

        ``own`` is the file being renamed; it does not count as a collision with itself.
        """
        targets = [root / relative for root in self._roots(user_id)]
        # Not t.exists(): it fails for a name that is too long and misses broken links.
        return any(
            os.path.lexists(t) and not (own is not None and _same_file(t, own)) for t in targets
        )

    def unique_relative(self, user_id: int, relative: str, own: Path | None = None) -> str:
        """``relative`` or, if that name is taken, "Name (2).ext", "Name (3).ext", ..."""
        candidate = Path(relative)
        number = 1
        while self.is_taken(user_id, candidate, own):
            number += 1
            candidate = Path(relative).with_name(
                f"{Path(relative).stem} ({number}){Path(relative).suffix}"
            )
        return candidate.as_posix()

    def _move_file(
        self, source: Path, root: Path, user_id: int, relative: str, own: Path | None
    ) -> str:
        """Move ``source`` below ``root`` without overwriting anything but ``own``; returns the
        path used (see ``unique_relative``)."""
        while True:
            free = self.unique_relative(user_id, relative, own)
            target = root / free
            target.parent.mkdir(parents=True, exist_ok=True)
            if own is not None and _same_file(target, own):
                if str(target) != str(source):  # another case, on a disk that ignores it
                    os.replace(source, target)
                return free
            try:
                # Hold the name: others can want it at the same moment.
                target.open("xb").close()
            except FileExistsError:
                continue
            except OSError:
                self.prune_empty_parents(target.parent, root)
                raise
            try:
                try:
                    os.replace(source, target)
                except OSError:  # on another disk
                    shutil.copy2(source, target)
                    source.unlink()
            except OSError:
                # A failed move may have copied the file already (it was open on Windows). If the
                # source is gone, such a copy stays, but not the empty file that held the name.
                with contextlib.suppress(OSError):
                    if source.exists() or not target.stat().st_size:
                        target.unlink()
                self.prune_empty_parents(target.parent, root)
                raise
            return free

    @contextlib.contextmanager
    def _staged(self, source: Path, root: Path, relative: str) -> Iterator[Path]:
        """A copy of ``source`` under a hidden name next to where it is going, so the move there
        is atomic: a scan never finds half a book, even if the server is killed meanwhile."""
        target = root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        staging = target.with_name(f".{uuid.uuid4().hex}.part")  # not longer for a long name
        try:
            shutil.copyfile(source, staging)
            yield staging
        finally:
            staging.unlink(missing_ok=True)
            self.prune_empty_parents(target.parent, root)

    def store_book(self, source: Path, user_id: int, relative: str) -> str:
        """Copy a temp file into the user's library without overwriting; returns the path used."""
        root = self.library_root(user_id)
        with self._staged(source, root, relative) as staging:
            return self._move_file(staging, root, user_id, relative, own=None)

    def replace_book_file(
        self, book: Book, source: Path, fmt: str
    ) -> tuple[str, Path | None, Path | None]:
        """Put ``source`` where ``book``'s file is (a new version of it) and return the path
        used: the same one, or the same name with the new extension if the format changed. In
        that case also the old file, to delete once the book is saved, and the new one, to
        delete if that fails."""
        located = self._locate(book)
        root, current = located if located else (self.library_root(book.user_id), None)
        relative = PurePosixPath(book.file_path).with_suffix(f".{fmt}").as_posix()
        with self._staged(source, root, relative) as staging:
            if relative == book.file_path:
                os.replace(staging, root / relative)
                return relative, None, None
            relative = self._move_file(staging, root, book.user_id, relative, own=current)
        target = root / relative
        if current is not None and _same_file(current, target):  # only "EPUB" became "epub"
            return relative, None, None
        return relative, current, target

    def find_book_file(self, book: Book) -> Path | None:
        located = self._locate(book)
        return located[1] if located else None

    def move_book(self, book: Book, relative: str) -> str | None:
        """Move a book, and the files that belong to it (``companions``), to ``relative`` below
        its library root; returns the final path or None if the book's file is missing."""
        located = self._locate(book)
        if located is None:
            return None
        root, source = located
        companions = self.companions(root, source)  # before the target adds a folder next to them
        relative = self._move_file(source, root, book.user_id, relative, own=source)
        target = root / relative
        if str(target) == str(source):
            return relative
        # A folder named after the book is its own ("Vol 2 - Title"); others may hold more books.
        title = naming.clean(book.title) or "book"
        own_folder = target.parent != root and title[:30] in target.parent.name
        self._move_companions(companions, source, target, own_folder)
        self.prune_empty_parents(source.parent, root)
        return relative

    def companions(self, root: Path, source: Path) -> list[Path]:
        """Files next to the book file ``source`` that belong to it and move with it.

        Any file named after the book does ("Title.opf", "Title.jpg"), and KOReader's folder
        "Title.sdr". So does every other file ("cover.jpg", "metadata.json") if the folder is the
        book's own: not the library root, no second book in it and no other subfolders, which
        could hold other books or audiobooks. What scans ignore (".stfolder", "@eaDir") stays."""
        try:
            entries = [e for e in source.parent.iterdir() if not self._ignored_name(e.name)]
        except OSError:
            return []
        others = [e for e in entries if e.name != source.name]
        books = [e for e in others if detect_format(e.name) is not None and e.is_file()]
        rest = [e for e in others if e not in books]
        # "Vol. 1.jpg" belongs to "Vol. 1.epub", not to "Vol.epub".
        longer = [b.stem for b in books if b.stem.startswith(f"{source.stem}.")]
        named = [
            e
            for e in rest
            if e.name.startswith(f"{source.stem}.")
            and not any(e.name.startswith(f"{stem}.") for stem in longer)
            # "C. S. Lewis" is not a folder of "C.epub".
            and (e.name == f"{source.stem}.sdr" or not e.is_dir())
        ]
        unnamed = [e for e in rest if e not in named]
        own_folder = source.parent != root and not books and not any(e.is_dir() for e in unnamed)
        return sorted([*named, *unnamed] if own_folder else named)

    def count_companions(self, book: BookFile) -> int:
        located = self._locate(book)
        return len(self.companions(*located)) if located else 0

    @staticmethod
    def _move_companions(
        companions: list[Path], source: Path, target: Path, own_folder: bool
    ) -> None:
        """Move ``companions`` next to ``target``. Files named after the book follow its new
        name. In a folder that is not the book's own, "cover.jpg" becomes "<book>.cover.jpg", so
        it can still be told whose it is. Nothing is overwritten, and a file that can't be moved
        stays where it is."""
        for path in companions:
            if path.name.startswith(f"{source.stem}."):
                names = [target.stem + path.name[len(source.stem) :]]
            elif source.parent == target.parent:
                continue
            else:
                names = [f"{target.stem}.{path.name}"]
                if own_folder:
                    names.insert(0, path.name)
            with contextlib.suppress(OSError):  # even exists() fails for a name that is too long
                for name in names:
                    new = target.with_name(name)
                    if new.exists() and not _same_file(new, path):
                        continue
                    if str(new) != str(path):
                        shutil.move(str(path), str(new))
                    break

    def prune_empty_parents(self, directory: Path, root: Path) -> None:
        """Remove ``directory`` and its parents while they are empty, never ``root`` itself."""
        root = root.resolve()
        directory = directory.resolve()
        while directory != root and root in directory.parents:
            try:
                directory.rmdir()  # fails (and we stop) as soon as a directory is not empty
            except OSError:
                return
            directory = directory.parent

    def remove_orphan_covers(self, db: Session) -> None:
        """Delete cover files whose book no longer exists (one query, not one per cover)."""
        # The covers first: an upload saves its book before the cover, so its book is known then.
        covers = list(self.covers_dir.glob("*.jpg"))
        live = set(db.scalars(select(Book.id)))
        for cover in covers:
            if not cover.stem.isdigit() or int(cover.stem) not in live:
                cover.unlink(missing_ok=True)

    def cover_path(self, book_id: int) -> Path:
        return self.covers_dir / f"{book_id}.jpg"

    def delete_book_files(self, book: BookFile) -> None:
        located = self._locate(book)
        if located is not None:
            root, path = located
            path.unlink(missing_ok=True)
            self.prune_empty_parents(path.parent, root)
        self.cover_path(book.id).unlink(missing_ok=True)

    def user_files_dir(self, user_id: int) -> Path:
        return self.files_dir / str(user_id)

    def user_reader_config(self, user_id: int, username: str) -> Path:
        """A user's web reader override file, named after the user (falls back to the id
        for a name that is not a safe file name)."""
        safe = bool(_SAFE_FILE_NAME.match(username))
        return self.reader_dir / "users" / (f"{username}.json" if safe else f"user-{user_id}.json")

    def delete_user_dir(self, user_id: int) -> None:
        shutil.rmtree(self.books_dir / str(user_id), ignore_errors=True)
        shutil.rmtree(self.user_files_dir(user_id), ignore_errors=True)


def _file_size(path: Path) -> int | None:
    """The size of a file, None if there is none. Raises if the disk can't be read:
    ``path.is_file()`` says False then since Python 3.14, and a scan would remove the book."""
    try:
        result = path.stat()
    except OSError as error:
        # The last: a name can fit the shared folder's disk, but not the one of the user's own.
        if error.errno in (errno.ENOENT, errno.ENOTDIR, errno.ENAMETOOLONG):
            return None
        raise
    return result.st_size if stat.S_ISREG(result.st_mode) else None


def _same_file(a: Path, b: Path) -> bool:
    try:
        if a.resolve() == b.resolve():
            return True
        # A case-insensitive share mounted on Linux: two spellings of one file.
        return str(a).casefold() == str(b).casefold() and a.samefile(b)
    except OSError:
        return False
