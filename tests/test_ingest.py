"""Tests for library-folder ingestion: in-place import, sync, and cleanup."""

from __future__ import annotations

import errno
import os
import sys
import time
from pathlib import Path

import pytest
from sqlalchemy.orm import Session

from bookshelf.config import Settings
from bookshelf.db import init_database
from bookshelf.models import Book, User
from bookshelf.services import covers
from bookshelf.services import library as library_service
from bookshelf.services.naming import DEFAULT_PATTERN, BookFields, render
from bookshelf.storage import Storage

from .conftest import make_epub


@pytest.fixture
def env(tmp_path: Path):
    """Data dir, library folder, database session, and one user."""
    settings = Settings(data_dir=tmp_path / "data")
    ingest = tmp_path / "library"
    ingest.mkdir()
    storage = Storage(settings.data_dir, ingest)
    storage.ensure_dirs()
    sessionmaker = init_database(settings.database_url)
    with sessionmaker() as db:
        user = User(username="admin", password_hash="x", is_admin=True)
        db.add(user)
        db.commit()
        yield db, storage, user, ingest


def _drop(ingest: Path, relative: str, data: bytes, *, age: float = 60) -> Path:
    """Write a file; ``age`` seconds old so the sync does not treat it as half-written."""
    path = ingest / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    stamp = time.time() - age
    os.utime(path, (stamp, stamp))
    return path


def test_import_from_disk_registers_in_place(env):
    db, storage, user, ingest = env
    path = _drop(ingest, "Ada Lovelace/Engines/The Test Book.epub", make_epub())
    book = library_service.import_from_disk(db, storage, user, path)
    assert book.file_path == "Ada Lovelace/Engines/The Test Book.epub"
    assert path.is_file()  # registered in place, not copied
    assert not (storage.books_dir / str(user.id) / book.file_path).exists()


def test_sync_library_imports_new_and_skips_known(env):
    db, storage, user, ingest = env
    emma = make_epub(title="Emma")
    _drop(ingest, "Ada Lovelace/Engines/Emma.epub", emma)
    dune = make_epub(title="Dune", author="Frank Herbert", series=None)
    _drop(ingest, "Frank Herbert/Dune.epub", dune)
    assert library_service.sync_library(db, storage, user) == 2
    assert library_service.sync_library(db, storage, user) == 0
    # Same content under a new name: duplicate hash, skipped.
    _drop(ingest, "Nobody/Emma-copy.epub", emma)
    assert library_service.sync_library(db, storage, user) == 0
    # Unsupported files are ignored, not errors.
    _drop(ingest, "notes.bin", b"hello")
    assert library_service.sync_library(db, storage, user) == 0


def test_update_metadata_moves_file_and_prunes_empty_dirs(env):
    db, storage, user, ingest = env
    path = _drop(ingest, "Ada Lovelace/Engines/The Test Book.epub", make_epub())
    book = library_service.import_from_disk(db, storage, user, path)
    library_service.update_metadata(db, storage, book, author="Someone New", series="")
    assert book.file_path == "Someone New/The Test Book/The Test Book.epub"
    assert (ingest / book.file_path).is_file()
    assert not path.exists()
    assert not (ingest / "Ada Lovelace").exists()  # empty author + series chain pruned


def test_orphan_cover_removed_and_live_cover_kept(env):
    db, storage, user, ingest = env
    path = _drop(ingest, "Kept Author/Kept.epub", make_epub(title="Kept", series=None))
    book = library_service.import_from_disk(db, storage, user, path)
    storage.cover_path(book.id).write_bytes(b"cover")
    orphan = storage.cover_path(9999)
    orphan.write_bytes(b"orphan")
    storage.remove_orphan_covers(db)
    assert not orphan.exists()
    assert storage.cover_path(book.id).exists()


def test_a_scan_keeps_the_covers_of_books_added_meanwhile(env, monkeypatch):
    db, storage, user, ingest = env

    def add(title: str) -> Book:
        path = _drop(ingest, f"{title}.epub", make_epub(title=title, with_cover=True))
        return library_service.import_from_disk(db, storage, user, path)

    with Session(db.get_bind()) as scan:
        save_cover, read_ids = covers.save_cover, scan.scalars

        def save_then_scan(data, target):
            saved = save_cover(data, target)
            storage.remove_orphan_covers(scan)
            return saved

        with monkeypatch.context() as patched:
            patched.setattr(covers, "save_cover", save_then_scan)
            first = add("First")

        def read_then_add(statement):
            ids = read_ids(statement).all()
            add("Second")
            return ids

        monkeypatch.setattr(scan, "scalars", read_then_add)
        storage.remove_orphan_covers(scan)

    assert first.has_cover
    assert len(list(storage.covers_dir.glob("*.jpg"))) == 2


def test_sync_does_not_delete_unrelated_empty_folders(env):
    db, storage, user, ingest = env
    _drop(ingest, "A/Book.epub", make_epub(title="A", series=None))
    keep = ingest / "My empty folder"
    keep.mkdir()
    library_service.sync_library(db, storage, user)
    assert keep.exists()


def test_sync_prunes_books_whose_file_is_gone(env):
    db, storage, user, ingest = env
    gone = _drop(ingest, "Gone/Gone.epub", make_epub(title="Gone", author="Gone", series=None))
    stay = _drop(ingest, "Stay/Stay.epub", make_epub(title="Stay", author="Stay", series=None))
    book = library_service.import_from_disk(db, storage, user, gone)
    library_service.import_from_disk(db, storage, user, stay)
    storage.cover_path(book.id).write_bytes(b"cover")
    gone.unlink()
    assert library_service.prune_missing(db, storage) == 1
    assert not storage.cover_path(book.id).exists()
    assert library_service.find_books(db, user).entries[0].book.title == "Stay"


def test_a_disk_error_does_not_remove_books(env, monkeypatch):
    db, storage, user, ingest = env
    path = _drop(ingest, "A/Book.epub", make_epub(title="A", series=None))
    library_service.import_from_disk(db, storage, user, path)
    read_stat = Path.stat

    def unreadable(self: Path, **kwargs: bool) -> os.stat_result:
        if self == path:
            raise OSError(errno.EIO, "Input/output error")
        return read_stat(self, **kwargs)

    with monkeypatch.context() as patched:
        patched.setattr(Path, "stat", unreadable)
        patched.setattr(Path, "is_file", lambda self: self != path)  # as in Python 3.14
        with pytest.raises(OSError):
            library_service.prune_missing(db, storage)
    assert len(library_service.find_books(db, user).entries) == 1


def test_prune_is_skipped_when_library_folder_is_empty(env):
    db, storage, user, ingest = env
    path = _drop(ingest, "A/Book.epub", make_epub(title="A", series=None))
    library_service.import_from_disk(db, storage, user, path)
    path.unlink()  # looks like an unmounted share: nothing left at all
    assert library_service.prune_missing(db, storage) == 0
    assert len(library_service.find_books(db, user).entries) == 1


def test_renamed_file_is_relinked_instead_of_left_broken(env):
    db, storage, user, ingest = env
    path = _drop(ingest, "Old/Book.epub", make_epub(title="Moved", series=None))
    book = library_service.import_from_disk(db, storage, user, path)
    new = ingest / "New" / "Book.epub"
    new.parent.mkdir()
    path.rename(new)
    os.utime(new, (time.time() - 60,) * 2)
    library_service.sync_library(db, storage, user)
    db.refresh(book)
    assert book.file_path == "New/Book.epub"
    assert storage.find_book_file(book) is not None


def test_metadata_move_never_overwrites_another_book(env):
    db, storage, user, ingest = env
    a = _drop(ingest, "X/Same/Same.epub", make_epub(title="Same", author="X", series=None))
    # The file keeps its name (the default pattern), so "Y/Same.epub" would land on "X/Same/Same.epub".
    b = _drop(ingest, "Y/Same.epub", make_epub(title="Other", author="Y", series=None))
    book_a = library_service.import_from_disk(db, storage, user, a)
    book_b = library_service.import_from_disk(db, storage, user, b)
    library_service.update_metadata(db, storage, book_b, title="Same", author="X")
    assert book_b.file_path == "X/Same/Same (2).epub"
    assert (ingest / book_a.file_path).is_file()
    assert (ingest / book_b.file_path).is_file()


def test_layout_is_one_folder_per_book_like_audiobookshelf():
    def path(author, series, title, fmt, index=None):
        return render(DEFAULT_PATTERN, BookFields(title, author, series, index), fmt)

    assert path("Ann Leckie", "Imperial Radch", "Ancillary Sword", "epub", 2.0) == (
        "Ann Leckie/Imperial Radch/Vol 2 - Ancillary Sword/Ancillary Sword.epub"
    )
    assert path("A", "S", "Novella", "epub", 1.5) == "A/S/Vol 1.5 - Novella/Novella.epub"
    assert path("A", "S", "No Number", "epub") == "A/S/No Number/No Number.epub"
    assert path("A", None, "Alone", "pdf", 3) == "A/Alone/Alone.pdf"
    assert path(None, None, "Anonymous", "epub") == "Anonymous/Anonymous.epub"
    # A series named like the book with no volume number is redundant, not a real series.
    assert path("Kecskepasztor", "Might As Well", "Might As Well", "epub") == (
        "Kecskepasztor/Might As Well/Might As Well.epub"
    )
    # ...but with a volume number it is kept (e.g. Dune #1 titled "Dune").
    assert path("F. Herbert", "Dune", "Dune", "epub", 1) == "F. Herbert/Dune/Vol 1 - Dune/Dune.epub"


def test_path_segments_cannot_escape_the_library():
    fields = BookFields(title="../../evil", author="..", series=".")
    relative = render(DEFAULT_PATTERN, fields, "epub")
    assert ".." not in relative.split("/")
    assert not relative.startswith("/")


def test_sync_skips_files_that_are_still_being_written(env):
    db, storage, user, ingest = env
    _drop(ingest, "A/Fresh.epub", make_epub(title="Fresh", series=None), age=0)
    assert library_service.sync_library(db, storage, user) == 0
    os.utime(ingest / "A/Fresh.epub", (time.time() - 60,) * 2)
    assert library_service.sync_library(db, storage, user) == 1


@pytest.mark.skipif(sys.platform != "linux", reason="needs names that are not valid UTF-8")
def test_a_name_that_is_not_utf8_does_not_stop_the_scan(env):
    db, storage, user, ingest = env
    _drop(ingest, os.fsdecode(b"A/broken " + bytes([0xFF]) + b".epub"), make_epub(title="Broken"))
    _drop(ingest, "B/Fine.epub", make_epub(title="Fine", series=None))
    messages: list[str] = []
    assert library_service.sync_library(db, storage, user, log=messages.append) == 1
    assert any("not valid UTF-8" in m and m.encode() for m in messages)
