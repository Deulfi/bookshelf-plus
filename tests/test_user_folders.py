"""Per-user library folders (no BOOKSHELF_INGEST_DIR): layout and scanning."""

from __future__ import annotations

import errno
import os
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from bookshelf.models import Book, User

from .conftest import ADMIN, make_epub, upload


def _wait_for_scanner(client: TestClient) -> None:
    scanner = client.app.state.scanner
    deadline = time.time() + 10
    while scanner.running and time.time() < deadline:
        time.sleep(0.02)


def _user(client: TestClient, username: str) -> User:
    with client.app.state.sessionmaker() as db:
        user = db.query(User).filter_by(username=username).one()
        db.expunge(user)
        return user


def _drop(folder: Path, relative: str, data: bytes) -> Path:
    path = folder / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    os.utime(path, (time.time() - 60,) * 2)
    return path


def test_upload_is_stored_as_author_series_title(admin_client: TestClient) -> None:
    book_id = upload(admin_client, "whatever.epub", make_epub()).json()["id"]
    storage = admin_client.app.state.storage
    with admin_client.app.state.sessionmaker() as db:
        book = db.get(Book, book_id)
        # the folders come from the metadata, the file keeps the name it was uploaded with
        assert book.file_path == "Ada Lovelace/Engines/Vol 2 - The Test Book/whatever.epub"
        assert (storage.books_dir / str(book.user_id) / book.file_path).is_file()
    assert admin_client.get(f"/books/{book_id}/file").status_code == 200


def test_series_equal_to_the_title_is_not_a_series(admin_client: TestClient) -> None:
    # lightnovel-crawler EPUBs set calibre:series to the book's own title with no volume number;
    # that is not a real series and must not add a redundant folder level.
    data = make_epub(
        title="Might As Well", author="Kecskepasztor", series="Might As Well", series_index=None
    )
    book_id = upload(admin_client, "novel.epub", data).json()["id"]
    with admin_client.app.state.sessionmaker() as db:
        book = db.get(Book, book_id)
        assert book.series is None
        assert book.file_path == "Kecskepasztor/Might As Well/novel.epub"


def test_scan_imports_files_dropped_into_the_users_folder(admin_client: TestClient) -> None:
    _wait_for_scanner(admin_client)
    admin = _user(admin_client, "admin")
    folder = admin_client.app.state.storage.library_root(admin.id)
    _drop(folder, "Mary Shelley/Frankenstein.epub", make_epub(title="Frankenstein", series=None))

    result = admin_client.app.state.scanner.run_scan(admin.id)
    assert result is not None and result.imported == 1
    assert result.error is None
    page = admin_client.get("/").text
    assert "Frankenstein" in page


def test_scan_is_per_user(admin_client: TestClient) -> None:
    _wait_for_scanner(admin_client)
    admin_client.post("/admin/users", data={"username": "bob", "password": "bobpass1"})
    bob = _user(admin_client, "bob")
    folder = admin_client.app.state.storage.library_root(bob.id)
    _drop(folder, "Bob Author/Bobs Book.epub", make_epub(title="Bob's Book", series=None))

    scanner = admin_client.app.state.scanner
    assert scanner.run_scan(_user(admin_client, "admin").id).imported == 0  # not admin's folder
    assert scanner.run_scan(bob.id).imported == 1
    with admin_client.app.state.sessionmaker() as db:
        assert db.query(Book).filter_by(user_id=bob.id).count() == 1
        assert db.query(Book).filter(Book.user_id != bob.id).count() == 0


def test_the_scan_button_is_answered_for_the_users_own_folder(admin_client: TestClient) -> None:
    """Only one scan runs at a time: while the page waits, it can be another user's."""
    _wait_for_scanner(admin_client)
    admin_client.post("/admin/users", data={"username": "bob", "password": "bobpass1"})
    admin, bob = _user(admin_client, "admin"), _user(admin_client, "bob")
    folder = admin_client.app.state.storage.library_root(admin.id)
    _drop(folder, "A/Mine.epub", make_epub(title="Mine", series=None))
    scanner = admin_client.app.state.scanner

    def status() -> dict:
        return admin_client.get("/api/library/scan").json()

    before = status()
    with scanner.lock:
        asked = admin_client.post("/api/library/scan").json()
    assert asked == {**before, "running": True, "started": False}
    scanner.run_scan(bob.id)
    assert status() == before  # so the page asks again

    asked = admin_client.post("/api/library/scan").json()
    assert asked == {**before, "running": True, "started": True}
    deadline = time.time() + 10
    while status()["finished"] == before["finished"] and time.time() < deadline:
        time.sleep(0.02)
    _wait_for_scanner(admin_client)
    mine = status()
    assert mine["imported"] == 1 and mine["finished"] != before["finished"]
    scanner.run_scan(bob.id)
    assert status() == mine
    scanner.run_scan()  # of all folders
    assert status()["finished"] != mine["finished"]


def test_same_file_in_two_users_folders_is_imported_for_both(admin_client: TestClient) -> None:
    _wait_for_scanner(admin_client)
    admin_client.post("/admin/users", data={"username": "bob", "password": "bobpass1"})
    storage = admin_client.app.state.storage
    data = make_epub(title="Shared", series=None)
    for name in ("admin", "bob"):
        _drop(storage.library_root(_user(admin_client, name).id), "A/Shared.epub", data)
    result = admin_client.app.state.scanner.run_scan()
    assert result.imported == 2


def test_scan_prunes_deleted_files(admin_client: TestClient) -> None:
    _wait_for_scanner(admin_client)
    book_id = upload(admin_client, "a.epub", make_epub()).json()["id"]
    storage = admin_client.app.state.storage
    with admin_client.app.state.sessionmaker() as db:
        book = db.get(Book, book_id)
        (storage.library_root(book.user_id) / book.file_path).unlink()
        user_id = book.user_id
    result = admin_client.app.state.scanner.run_scan(user_id)
    assert result.removed == 1


def test_scan_api(admin_client: TestClient, client: TestClient) -> None:
    _wait_for_scanner(admin_client)
    response = admin_client.post("/api/library/scan")
    assert response.status_code == 202
    _wait_for_scanner(admin_client)
    status = admin_client.get("/api/library/scan").json()
    assert status["running"] is False and status["error"] is None
    admin_client.post("/logout")
    assert client.post("/api/library/scan").status_code == 401


def test_scan_skips_dot_folders_and_ignore_patterns(admin_client: TestClient) -> None:
    _wait_for_scanner(admin_client)
    admin = _user(admin_client, "admin")
    storage = admin_client.app.state.storage
    folder = storage.library_root(admin.id)
    _drop(folder, ".stversions/Old.epub", make_epub(title="Old Version", series=None))
    _drop(folder, "A/.hidden.epub", make_epub(title="Hidden File", series=None))
    _drop(folder, "@eaDir/Thumb.epub", make_epub(title="Synology Junk", series=None))
    _drop(folder, "A/Real.epub", make_epub(title="Real Book", series=None))
    storage.scan_ignore = ("@eadir",)
    try:
        result = admin_client.app.state.scanner.run_scan(admin.id)
    finally:
        storage.scan_ignore = ()
    assert result is not None and result.imported == 1
    page = admin_client.get("/").text
    assert "Real Book" in page
    assert "Old Version" not in page and "Hidden File" not in page and "Synology" not in page


def test_ignore_pattern_keeps_entries_but_hidden_folders_are_dropped(
    admin_client: TestClient,
) -> None:
    """A mistyped ignore pattern must not delete entries of files that are still there; names
    starting with "." (never scanned) still lose their entries."""
    _wait_for_scanner(admin_client)
    admin = _user(admin_client, "admin")
    storage = admin_client.app.state.storage
    folder = storage.library_root(admin.id)
    path = _drop(folder, "Sync/Book.epub", make_epub(title="Synced Copy", series=None))
    assert admin_client.app.state.scanner.run_scan(admin.id).imported == 1
    storage.scan_ignore = ("sync",)
    try:
        result = admin_client.app.state.scanner.run_scan(admin.id)
    finally:
        storage.scan_ignore = ()
    assert result.removed == 0
    assert "Synced Copy" in admin_client.get("/").text
    assert path.is_file()
    assert storage.is_hidden(".stfolder/x.epub") and not storage.is_hidden("Sync/Book.epub")


def test_scan_ignore_setting_from_env(monkeypatch) -> None:
    from bookshelf.config import Settings

    monkeypatch.setenv("BOOKSHELF_SCAN_IGNORE", " @eaDir , *.tmp,,")
    assert Settings.from_env().scan_ignore == ("@eaDir", "*.tmp")


def test_a_file_that_cannot_be_deleted_does_not_stop_deleting_the_user(
    admin_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    admin_client.post("/admin/users", data={"username": "bob", "password": "bobpass1"})
    admin_client.post("/logout")
    admin_client.post("/login", data={"username": "bob", "password": "bobpass1"})
    for title in ("One", "Two"):
        upload(admin_client, f"{title}.epub", make_epub(title=title))
    admin_client.post("/logout")
    admin_client.post("/login", data={"username": ADMIN[0], "password": ADMIN[1]})
    with admin_client.app.state.sessionmaker() as db:
        bob = db.scalar(select(User.id).where(User.username == "bob"))
    storage = admin_client.app.state.storage
    storage.user_files_dir(bob).mkdir(parents=True)
    # A folder where the reader config belongs: it can't be unlinked either.
    storage.user_reader_config(bob, "bob").mkdir(parents=True)

    delete = storage.delete_book_files
    calls = []

    def fail_first(book):
        calls.append(book)
        if len(calls) == 1:
            raise PermissionError(errno.EACCES, "Permission denied")
        delete(book)

    monkeypatch.setattr(storage, "delete_book_files", fail_first)
    response = admin_client.post(f"/admin/users/{bob}/delete", follow_redirects=False)
    assert response.status_code == 303
    assert len(calls) == 2
    assert not (storage.books_dir / str(bob)).exists()
    assert not storage.user_files_dir(bob).exists()


@pytest.mark.parametrize("delete", ["book", "user"])
def test_deleting_an_own_book_keeps_the_shared_file_at_its_path(
    admin_client: TestClient, tmp_path: Path, delete: str
) -> None:
    """Bob uploaded his "Dune" before the shared folder was set up. That folder has another file
    at the same path: it is the admin's book, not a new version of Bob's."""
    _wait_for_scanner(admin_client)
    admin_client.post("/admin/users", data={"username": "bob", "password": "bobpass1"})
    bob = _user(admin_client, "bob")
    own, other = (
        make_epub(title="Dune", author="Frank Herbert", series=None, with_cover=cover)
        for cover in (True, False)
    )
    admin_client.post("/logout")
    admin_client.post("/login", data={"username": "bob", "password": "bobpass1"})
    book_id = upload(admin_client, "dune.epub", own).json()["id"]
    storage = admin_client.app.state.storage
    storage.ingest_dir = tmp_path / "shared"
    shared = _drop(storage.ingest_dir, "Frank Herbert/Dune/dune.epub", other)

    assert admin_client.app.state.scanner.run_scan().imported == 1
    assert admin_client.get(f"/books/{book_id}/file").content == own
    if delete == "book":
        admin_client.post(f"/books/{book_id}/delete")
    admin_client.post("/logout")
    admin_client.post("/login", data={"username": ADMIN[0], "password": ADMIN[1]})
    if delete == "user":
        admin_client.post(f"/admin/users/{bob.id}/delete")

    assert not list((storage.books_dir / str(bob.id)).rglob("*.epub"))
    assert shared.read_bytes() == other
    with admin_client.app.state.sessionmaker() as db:
        book = db.scalars(select(Book)).one()
        assert book.user_id == _user(admin_client, "admin").id
        assert storage.find_book_file(book) == shared
