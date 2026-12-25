"""Replacing a book's file with a new version (web novels that gain chapters)."""

from __future__ import annotations

import errno
import os
import shutil
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.exc import OperationalError

from bookshelf.models import Book, ReadingProgress, ReadingSession, User, WebReadingTime
from bookshelf.security import md5_hex
from bookshelf.services import library
from bookshelf.services.reading_log import add_time

from .conftest import ADMIN, make_chapter_epub, make_epub, make_epub3, upload
from .test_queries import card_titles

SYNC = {"x-auth-user": ADMIN[0], "x-auth-key": md5_hex(ADMIN[1])}
POSITION = "/body/DocFragment[3]/body/p[12]"


def _book(client: TestClient, book_id: int) -> Book:
    with client.app.state.sessionmaker() as db:
        book = db.get(Book, book_id)
        db.expunge(book)
        return book


def _replace(client: TestClient, book_id: int, filename: str, data: bytes):
    return client.post(
        f"/books/{book_id}/file",
        files={"file": (filename, data, "application/octet-stream")},
        follow_redirects=False,
    )


def _read_old_version(client: TestClient, book: Book) -> None:
    """A position from KOReader and some web reader time, all under the old document ID."""
    body = {"document": book.partial_md5, "progress": POSITION, "percentage": 0.6}
    assert client.put("/syncs/progress", json=body, headers=SYNC).status_code == 200
    with client.app.state.sessionmaker() as db:
        user_id = db.scalar(select(User.id))
        add_time(db, user_id, book.partial_md5, 300, 1_800_000_000, fraction=0.6)


def test_replace_keeps_the_book_and_moves_progress_and_time(admin_client: TestClient) -> None:
    v1 = make_chapter_epub(title="Web Novel", chapters=3)
    book_id = upload(admin_client, "novel.epub", v1).json()["id"]
    old = _book(admin_client, book_id)
    _read_old_version(admin_client, old)

    response = _replace(admin_client, book_id, "novel-ch1-5.epub", make_chapter_epub("X", 5))
    assert response.status_code == 303
    new = _book(admin_client, book_id)
    assert new.partial_md5 != old.partial_md5
    assert new.title == "Web Novel"  # metadata stays
    assert new.original_filename == "novel-ch1-5.epub"
    assert new.file_path == old.file_path
    assert new.file_size > old.file_size
    assert admin_client.get(f"/books/{book_id}/file").content == make_chapter_epub("X", 5)

    # KOReader opening the new file finds the old position under the new document ID.
    synced = admin_client.get(f"/syncs/progress/{new.partial_md5}", headers=SYNC).json()
    assert synced["progress"] == POSITION
    # The percentage is measured again on the new file: chapter 3 of 5, not 60% of 3.
    assert 0.4 < synced["percentage"] < 0.5
    assert admin_client.get(f"/syncs/progress/{old.partial_md5}", headers=SYNC).json() == {}
    with admin_client.app.state.sessionmaker() as db:
        assert {r.document for r in db.scalars(select(WebReadingTime))} == {new.partial_md5}
        assert {r.document for r in db.scalars(select(ReadingSession))} == {new.partial_md5}
    page = admin_client.get(f"/books/{book_id}").text
    assert "5 min read" in page
    assert "Reading sessions" in page


def test_what_was_read_in_the_new_file_already_is_kept(admin_client: TestClient) -> None:
    book_id = upload(admin_client, "novel.epub", make_chapter_epub("N", 3)).json()["id"]
    old = _book(admin_client, book_id)
    _read_old_version(admin_client, old)
    v2 = make_chapter_epub("N", 4)
    # Read on the device already, before the book was replaced here.
    with admin_client.app.state.sessionmaker() as db:
        from bookshelf.services.hashing import partial_md5

        path = admin_client.app.state.storage.tmp_dir / "v2.epub"
        path.write_bytes(v2)
        new_hash = partial_md5(path)
        path.unlink()
        db.add(
            ReadingProgress(
                user_id=db.scalar(select(User.id)),
                document=new_hash,
                progress="/body/DocFragment[4]",
                percentage=0.9,
                timestamp=int(time.time()) + 60,
            )
        )
        db.commit()
        add_time(db, db.scalar(select(User.id)), new_hash, 60, 1_800_000_060)  # in the same hour
    assert _replace(admin_client, book_id, "novel.epub", v2).status_code == 303
    synced = admin_client.get(f"/syncs/progress/{new_hash}", headers=SYNC).json()
    assert synced["percentage"] == 0.9
    with admin_client.app.state.sessionmaker() as db:
        [hour] = db.scalars(select(WebReadingTime))
        assert (hour.document, hour.seconds, hour.last_read) == (new_hash, 360, 1_800_000_060)


def test_replace_errors(admin_client: TestClient) -> None:
    v1 = make_epub(title="One")
    book_id = upload(admin_client, "one.epub", v1).json()["id"]
    other = make_epub(title="Two")
    upload(admin_client, "two.epub", other)

    same = _replace(admin_client, book_id, "one.epub", v1)
    assert same.status_code == 422
    assert "same file" in same.text
    assert (
        'id="replace-dialog" class="dialog dialog-sm" aria-labelledby="replace-title" data-open'
        in same.text
    )

    taken = _replace(admin_client, book_id, "two.epub", other)
    assert taken.status_code == 422
    assert "Already in your library as “Two”" in taken.text

    assert _replace(admin_client, book_id, "setup.exe", b"MZ").status_code == 422
    assert _replace(admin_client, 9999, "one.epub", v1).status_code == 404
    assert _book(admin_client, book_id).original_filename == "one.epub"


def test_replace_with_another_format_renames_the_file(admin_client: TestClient) -> None:
    book_id = upload(admin_client, "novel.epub", make_epub(title="Novel")).json()["id"]
    old = _book(admin_client, book_id)
    storage = admin_client.app.state.storage
    old_path = storage.find_book_file(old)
    fb2 = b"<?xml version='1.0'?><FictionBook><body><p>Hi</p></body></FictionBook>"
    assert _replace(admin_client, book_id, "novel.fb2", fb2).status_code == 303
    new = _book(admin_client, book_id)
    assert new.format == "fb2"
    assert new.file_path == old.file_path.removesuffix(".epub") + ".fb2"
    assert storage.find_book_file(new).read_bytes() == fb2
    assert not old_path.exists()
    assert [p.name for p in old_path.parent.iterdir()] == ["novel.fb2"]  # no staging leftovers


def test_a_new_format_deletes_the_old_file_only_after_the_save(
    admin_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without its file, the next scan would drop the entry and everything edited in it."""
    book_id = upload(admin_client, "novel.epub", make_epub()).json()["id"]
    old = _book(admin_client, book_id)
    path = admin_client.app.state.storage.find_book_file(old)

    def locked(*args: object) -> None:
        assert path.exists()  # the server can be killed here
        raise OperationalError("UPDATE", {}, Exception("database is locked"))

    with monkeypatch.context() as patch:
        patch.setattr(library.reading_log, "move_document", locked)
        with pytest.raises(OperationalError):
            _replace(admin_client, book_id, "novel.txt", b"new")
    assert [p.name for p in path.parent.iterdir()] == ["novel.epub"]
    assert _book(admin_client, book_id).file_path == old.file_path

    assert _replace(admin_client, book_id, "novel.txt", b"new").status_code == 303
    assert [p.name for p in path.parent.iterdir()] == ["novel.txt"]


def test_an_old_file_that_cannot_be_deleted_is_no_error(
    admin_client: TestClient, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    book_id = upload(admin_client, "novel.epub", make_epub()).json()["id"]
    path = admin_client.app.state.storage.find_book_file(_book(admin_client, book_id))
    unlink = Path.unlink

    def in_use(self: Path, missing_ok: bool = False) -> None:
        if self == path:
            raise PermissionError(errno.EACCES, "Permission denied")
        unlink(self, missing_ok)

    monkeypatch.setattr(Path, "unlink", in_use)
    assert _replace(admin_client, book_id, "novel.txt", b"new").status_code == 303
    assert admin_client.get(f"/books/{book_id}/file").content == b"new"
    assert f"Could not delete {path}" in caplog.text


def test_the_ending_of_a_replaced_file_can_be_in_capitals(admin_client: TestClient) -> None:
    """On a disk that ignores case, "Novel.EPUB" and "Novel.epub" are one file: the new one."""
    storage = admin_client.app.state.storage
    path = storage.library_root(1) / "A" / "Novel.EPUB"
    path.parent.mkdir(parents=True)
    path.write_bytes(make_epub(title="Old"))
    os.utime(path, (time.time() - 60,) * 2)
    with admin_client.app.state.sessionmaker() as db:
        library.sync_library(db, storage, db.scalar(select(User)))
        book_id = db.scalar(select(Book.id))

    new = make_epub(title="New")
    assert _replace(admin_client, book_id, "new.epub", new).status_code == 303
    assert _book(admin_client, book_id).file_path == "A/Novel.epub"
    assert [(p.name, p.read_bytes()) for p in path.parent.iterdir()] == [("Novel.epub", new)]


def test_scan_picks_up_a_file_replaced_in_the_library_folder(admin_client: TestClient) -> None:
    book_id = upload(admin_client, "novel.epub", make_chapter_epub("S", 3)).json()["id"]
    old = _book(admin_client, book_id)
    _read_old_version(admin_client, old)
    storage = admin_client.app.state.storage
    path = storage.find_book_file(old)
    path.write_bytes(make_chapter_epub("S", 6))
    os.utime(path, (time.time() - 60,) * 2)

    logs: list[str] = []
    with admin_client.app.state.sessionmaker() as db:
        user = db.scalar(select(User))
        assert library.sync_library(db, storage, user, log=logs.append) == 0
    new = _book(admin_client, book_id)
    assert new.partial_md5 != old.partial_md5
    assert new.file_size == path.stat().st_size
    assert any("the file changed" in line for line in logs)
    synced = admin_client.get(f"/syncs/progress/{new.partial_md5}", headers=SYNC).json()
    assert synced["progress"] == POSITION

    # A file still being written is left for the next scan.
    path.write_bytes(make_chapter_epub("S", 7))
    with admin_client.app.state.sessionmaker() as db:
        library.sync_library(db, storage, db.scalar(select(User)))
    assert _book(admin_client, book_id).partial_md5 == new.partial_md5


def test_recently_updated_order(admin_client: TestClient) -> None:
    ids = [
        upload(admin_client, f"{title}.epub", make_chapter_epub(title, 3)).json()["id"]
        for title in ("One", "Two", "Other")
    ]
    assert "Recently updated" not in admin_client.get("/").text  # it would be "Recently added"

    assert _replace(admin_client, ids[0], "1.epub", make_chapter_epub("One", 4)).status_code == 303
    assert "Recently updated" in admin_client.get("/").text
    assert card_titles(admin_client.get("/?sort=updated").text) == ["One", "Other", "Two"]
    assert card_titles(admin_client.get("/?sort=recent").text) == ["Other", "Two", "One"]

    with admin_client.app.state.sessionmaker() as db:  # a series counts by its newest file
        db.get(Book, ids[0]).series = db.get(Book, ids[1]).series = "Saga"
        db.commit()
    grouped = "group_set=true&group=true"
    assert card_titles(admin_client.get(f"/?sort=updated&{grouped}").text) == ["Saga", "Other"]
    assert card_titles(admin_client.get(f"/?sort=recent&{grouped}").text) == ["Other", "Saga"]


def test_book_page_has_the_replace_dialog(admin_client: TestClient) -> None:
    book_id = upload(admin_client, "a.epub", make_epub()).json()["id"]
    page = admin_client.get(f"/books/{book_id}").text
    assert 'data-dialog-open="replace-dialog"' in page
    assert f'action="/books/{book_id}/file"' in page


def test_a_finished_web_novel_is_no_longer_finished_after_new_chapters(
    admin_client: TestClient,
) -> None:
    book_id = upload(admin_client, "novel.epub", make_chapter_epub("Serial", 4)).json()["id"]
    old = _book(admin_client, book_id)
    body = {"document": old.partial_md5, "progress": "/body/DocFragment[4]", "percentage": 1.0}
    assert admin_client.put("/syncs/progress", json=body, headers=SYNC).status_code == 200

    assert _replace(admin_client, book_id, "novel.epub", make_chapter_epub("S", 8)).status_code
    new = _book(admin_client, book_id)
    synced = admin_client.get(f"/syncs/progress/{new.partial_md5}", headers=SYNC).json()
    assert synced["progress"] == "/body/DocFragment[4]"
    assert synced["percentage"] == 0.375  # the start of chapter 4 of 8 equal chapters
    page = admin_client.get(f"/books/{book_id}").text
    assert "Chapter 4 of 8" in page
    assert "38%" in page


@pytest.mark.parametrize(
    ("page", "pages", "percentage"), [(5, 10, 0.5), (10, 10, 1.0), (10, 12, 10 / 12)]
)
def test_a_fixed_page_counts_up_to_its_end_in_a_new_file_too(
    admin_client: TestClient, page: int, pages: int, percentage: float
) -> None:
    """Like in the web reader: a picture book that was read to the end stays finished."""
    old, new = make_epub3(10, fixed=True), make_epub3(pages, nav=" (new)", fixed=True)
    book_id = upload(admin_client, "pictures.epub", old).json()["id"]
    url = f"/api/books/{book_id}/position"
    position = {"progress": f"/body/DocFragment[{page}]/body", "fraction": page / 10}
    assert admin_client.put(url, json=position).status_code == 200
    assert _replace(admin_client, book_id, "pictures.epub", new).status_code == 303
    assert admin_client.get(url).json()["percentage"] == pytest.approx(percentage, abs=0.01)


def test_a_new_format_never_overwrites_a_file_that_took_the_name_meanwhile(
    admin_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    book_id = upload(admin_client, "dune.epub", make_epub()).json()["id"]
    storage, book = admin_client.app.state.storage, _book(admin_client, book_id)
    other = storage.find_book_file(book).with_suffix(".txt")
    copyfile = shutil.copyfile

    def upload_meanwhile(source, target):
        other.write_bytes(b"theirs")
        return copyfile(source, target)

    monkeypatch.setattr(shutil, "copyfile", upload_meanwhile)
    assert _replace(admin_client, book_id, "dune.txt", b"mine").status_code == 303
    assert other.read_bytes() == b"theirs"
    assert admin_client.get(f"/books/{book_id}/file").content == b"mine"


def test_the_temporary_name_does_not_grow_with_the_books_name(
    admin_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A name near the limit of 255 bytes would pass it with anything added."""
    book_id = upload(admin_client, "one.epub", make_epub()).json()["id"]
    copied: list[Path] = []
    copyfile = shutil.copyfile

    def note(source, target):
        copied.append(Path(target))
        return copyfile(source, target)

    monkeypatch.setattr(shutil, "copyfile", note)
    assert _replace(admin_client, book_id, "one.epub", make_epub(title="New")).status_code == 303
    [staging] = copied
    assert staging.name.startswith(".") and len(staging.name) == len(".") + 32 + len(".part")
