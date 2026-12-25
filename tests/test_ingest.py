"""Tests for library-folder ingestion: in-place import, sync, and cleanup."""

from __future__ import annotations

import errno
import io
import os
import sys
import time
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from bookshelf.config import Settings
from bookshelf.db import init_database
from bookshelf.models import Book, User
from bookshelf.services import covers, renaming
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


def test_a_moved_file_is_followed_when_another_user_has_the_same_book(env):
    db, storage, admin, ingest = env
    _upload(env, admin, _dune(1))
    bobs = _upload(env, _bob(db), _dune(1))
    moved = storage.find_book_file(bobs).rename(ingest / "Moved.epub")
    os.utime(moved, (time.time() - 60,) * 2)
    assert library_service.sync_library(db, storage, admin) == 0
    assert storage.find_book_file(bobs) == moved


def test_a_book_is_kept_while_its_moved_file_is_still_new(env):
    """Moving a file to another drive or share copies it, so its date can be from just now."""
    db, storage, user, ingest = env
    book, gone = (
        library_service.import_from_disk(
            db, storage, user, _drop(ingest, f"{title}.epub", make_epub(title=title, series=None))
        )
        for title in ("Moved", "Gone")
    )
    library_service.update_metadata(db, storage, book, title="My title")
    old = storage.find_book_file(book)
    new = _drop(ingest, "New/Book.epub", old.read_bytes(), age=0)
    old.unlink()
    storage.find_book_file(gone).unlink()

    assert library_service.sync_library(db, storage, user) == 0
    assert len(library_service.find_books(db, user).entries) == 2
    os.utime(new, (time.time() - 60,) * 2)
    assert library_service.sync_library(db, storage, user) == 0
    (entry,) = library_service.find_books(db, user).entries
    assert (entry.book.title, entry.book.file_path) == ("My title", "New/Book.epub")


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


@pytest.mark.parametrize("age", [0, -60], ids=["now", "file server a minute ahead"])
def test_sync_skips_files_that_are_still_being_written(env, age):
    db, storage, user, ingest = env
    _drop(ingest, "A/Fresh.epub", make_epub(title="Fresh", series=None), age=age)
    assert library_service.sync_library(db, storage, user) == 0
    os.utime(ingest / "A/Fresh.epub", (time.time() - 60,) * 2)
    assert library_service.sync_library(db, storage, user) == 1


def test_an_empty_file_is_not_a_book_yet(env):
    """A download that has just begun, or a copy to a full disk."""
    db, storage, user, ingest = env
    logs: list[str] = []
    _drop(ingest, "Dune.epub", b"")
    assert library_service.sync_library(db, storage, user, log=logs.append) == 0
    assert logs == ["skipped Dune.epub: The file is empty."]
    _drop(ingest, "Dune.epub", make_epub(title="Dune Messiah"))
    assert library_service.sync_library(db, storage, user) == 1
    book = db.scalar(select(Book))
    assert book.title == "Dune Messiah" and book.has_cover


def test_an_empty_file_is_not_a_new_version(env):
    """The book would lose its document ID, and with it the devices that sync it."""
    db, storage, user, ingest = env
    epub = make_epub()
    _drop(ingest, "Dune.epub", epub)
    library_service.sync_library(db, storage, user)
    book = db.scalar(select(Book))
    document = book.partial_md5
    logs: list[str] = []
    _drop(ingest, "Dune.epub", b"")
    library_service.sync_library(db, storage, user, log=logs.append)
    assert logs == ["skipped the new version of Dune.epub: The file is empty."]
    assert book.partial_md5 == document
    _drop(ingest, "Dune.epub", epub)
    library_service.sync_library(db, storage, user)
    assert book.file_updated_at is None


def test_files_dated_in_the_future_are_imported_and_updated(env):
    """From a USB stick or a file server in another time zone."""
    db, storage, user, ingest = env
    _drop(ingest, "A/Later.epub", make_epub(title="Later", series=None), age=-7200)
    assert library_service.sync_library(db, storage, user) == 1
    path = _drop(ingest, "A/Later.epub", make_epub(title="Later"), age=-7200)
    library_service.sync_library(db, storage, user)
    assert db.get(Book, 1).file_size == path.stat().st_size


@pytest.mark.skipif(sys.platform != "linux", reason="needs names that are not valid UTF-8")
def test_a_name_that_is_not_utf8_does_not_stop_the_scan(env):
    db, storage, user, ingest = env
    _drop(ingest, os.fsdecode(b"A/broken " + bytes([0xFF]) + b".epub"), make_epub(title="Broken"))
    _drop(ingest, "B/Fine.epub", make_epub(title="Fine", series=None))
    messages: list[str] = []
    assert library_service.sync_library(db, storage, user, log=messages.append) == 1
    assert any("not valid UTF-8" in m and m.encode() for m in messages)


# --- Books in the user's own folder, from before the shared folder was set up --------------------

DUNE = "Frank Herbert/Dune/dune.epub"


def _dune(version: int) -> bytes:
    """Files of different sizes that all belong at ``DUNE``."""
    return make_epub(title="Dune", author="Frank Herbert" + " " * version, series=None)


def _upload(env, user: User, data: bytes, *, own_folder: bool = False) -> Book:
    db, storage, _admin, ingest = env
    storage.ingest_dir = None if own_folder else ingest
    try:
        source = io.BytesIO(data)
        return library_service.import_book(
            db, storage, user, "dune.epub", source, max_bytes=len(data)
        )
    finally:
        storage.ingest_dir = ingest


def _bob(db: Session) -> User:
    bob = User(username="bob", password_hash="x")
    db.add(bob)
    db.commit()
    return bob


def test_a_shared_file_at_the_path_of_an_own_book_is_skipped_with_a_message(env):
    db, storage, admin, ingest = env
    mine = _upload(env, admin, _dune(1), own_folder=True)
    own = storage.find_book_file(mine)
    shared = _drop(ingest, DUNE, _dune(2))
    messages: list[str] = []
    assert library_service.sync_library(db, storage, admin, log=messages.append) == 0
    assert messages == [f"skipped {DUNE}: books/{admin.id} has another file at this path"]
    assert storage.find_book_file(mine) == own and own.read_bytes() == _dune(1)

    library_service.delete_book(db, storage, mine)
    assert not own.exists() and shared.is_file()
    assert library_service.sync_library(db, storage, admin) == 1


def test_a_copy_of_an_own_book_in_the_shared_folder_is_not_worth_a_message(env):
    db, storage, admin, ingest = env
    _upload(env, admin, _dune(1), own_folder=True)
    _drop(ingest, DUNE, _dune(1))
    messages: list[str] = []
    assert library_service.sync_library(db, storage, admin, log=messages.append) == 0
    assert messages == []


def test_a_scan_gives_back_a_book_that_earlier_versions_switched_to_the_shared_file(env):
    db, storage, admin, ingest = env
    bobs = _upload(env, _bob(db), _dune(1), own_folder=True)
    own, document = storage.find_book_file(bobs), bobs.partial_md5
    shared = _drop(ingest, DUNE, _dune(2))
    os.utime(own, (time.time() - 60,) * 2)
    library_service.refresh_from_disk(db, storage, bobs, shared)
    assert bobs.partial_md5 != document

    assert library_service.sync_library(db, storage, admin) == 1  # now it is the admin's
    db.refresh(bobs)
    assert bobs.partial_md5 == document and storage.find_book_file(bobs) == own


def test_a_library_copied_to_the_shared_folder_still_gets_new_versions(env):
    """The old copy in the user's own folder doesn't count once the book was updated."""
    db, storage, admin, ingest = env
    book = _upload(env, admin, _dune(1), own_folder=True)
    shared = _drop(ingest, DUNE, _dune(2))
    library_service.refresh_from_disk(db, storage, book, shared)  # by an earlier version
    assert storage.find_book_file(book) == shared
    _drop(ingest, DUNE, _dune(3))
    assert library_service.sync_library(db, storage, admin) == 0
    db.refresh(book)
    assert book.file_size == len(_dune(3)) and storage.find_book_file(book) == shared


def test_a_name_too_long_for_the_own_folder_does_not_stop_the_scan(env, monkeypatch):
    """Disks on Linux allow 255 bytes per name, a share from Windows 255 letters."""
    db, storage, admin, ingest = env
    bob = _bob(db)
    read_stat = Path.stat

    def short_names_only(self: Path, **kwargs: bool) -> os.stat_result:
        if self.is_relative_to(storage.books_dir) and len(self.name.encode()) > 100:
            raise OSError(errno.ENAMETOOLONG, "File name too long")
        return read_stat(self, **kwargs)

    monkeypatch.setattr(Path, "stat", short_names_only)
    name = "Ж" * 60 + ".epub"
    _drop(ingest, name, _dune(1))
    assert library_service.sync_library(db, storage, bob) == 1
    assert library_service.sync_library(db, storage, admin) == 0
    _drop(ingest, name, _dune(2))
    library_service.sync_library(db, storage, admin)
    book = db.scalars(select(Book)).one()
    assert book.file_size == len(_dune(2))
    library_service.update_metadata(db, storage, book, title="Emma")
    assert storage.find_book_file(book) == ingest / "Frank Herbert/Emma" / name


def test_two_books_at_the_same_path_keep_their_own_files(env):
    """Earlier versions stored an upload in the shared folder at the path of an own book."""
    db, storage, admin, ingest = env
    old = _upload(env, admin, _dune(1), own_folder=True)
    shared = _drop(ingest, DUNE, _dune(2))
    new = library_service.import_from_disk(db, storage, admin, shared)
    assert old.file_path == new.file_path
    messages: list[str] = []
    assert library_service.sync_library(db, storage, admin, log=messages.append) == 0
    assert messages == []
    library_service.delete_book(db, storage, old)
    assert storage.find_book_file(new) == shared


def test_a_new_path_is_free_in_both_folders(env):
    db, storage, admin, ingest = env
    own = _upload(env, admin, _dune(1), own_folder=True)
    uploaded = _upload(env, admin, _dune(2))
    scanned = library_service.import_from_disk(
        db, storage, admin, _drop(ingest, "Unsorted/dune.epub", make_epub(title="?", author="?"))
    )
    library_service.update_metadata(
        db, storage, scanned, title="Dune", author="Frank Herbert", series=None
    )
    assert [b.file_path for b in (own, uploaded, scanned)] == [
        DUNE,
        "Frank Herbert/Dune/dune (2).epub",
        "Frank Herbert/Dune/dune (3).epub",
    ]
    assert storage.find_book_file(uploaded).read_bytes() == _dune(2)
    # "Match existing books" has nothing to do.
    assert renaming.pending_ids(db, storage, admin.id, scanned.id) == []
