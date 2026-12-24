"""The "finished" reading status: percentage for normal books, chapter position for long ones."""

from __future__ import annotations

import io
import os
import zipfile

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from bookshelf.models import Book, ReadingProgress, User
from bookshelf.services import chapters, library

from .conftest import make_chapter_epub, make_epub3, upload


@pytest.mark.parametrize(
    ("spine_length", "docfragment", "percentage", "status"),
    [
        # 421/426 chapters is 98.8%: past the percentage threshold, but not the last chapter.
        (426, 421, 0.988, "reading"),
        (426, 426, 0.99, "finished"),
        (10, 9, 0.985, "finished"),  # short books go by percentage
        (10, 5, 0.5, "reading"),
        (None, 300, 0.99, "finished"),
        (426, 1, 0.0, "unread"),
    ],
)
def test_status(
    admin_client: TestClient,
    spine_length: int | None,
    docfragment: int,
    percentage: float,
    status: str,
) -> None:
    book_id = upload(admin_client, "a.epub", make_chapter_epub("A", 3)).json()["id"]
    with admin_client.app.state.sessionmaker() as db:
        book = db.get(Book, book_id)
        book.spine_length = spine_length
        db.add(
            ReadingProgress(
                user_id=book.user_id,
                document=book.partial_md5,
                progress=f"/body/DocFragment[{docfragment}]/body/p[1]",
                percentage=percentage,
                timestamp=1,
            )
        )
        db.commit()
        user = db.get(User, book.user_id)
        assert library.get_entry(db, user, book_id).status == status


@pytest.mark.parametrize("scanned_by_older_version", [False, True])
def test_a_scanned_web_novel_is_not_finished_early(
    admin_client: TestClient, scanned_by_older_version: bool
) -> None:
    """Scans measure a book like uploads do, and fill in what older versions left out."""
    state = admin_client.app.state
    with state.sessionmaker() as db:
        user = db.scalar(select(User))
        path = state.storage.library_root(user.id) / "serial.epub"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(make_chapter_epub("Serial", 100, lines=3))
        book = library.import_from_disk(db, state.storage, user, path)
        if scanned_by_older_version:
            book.spine_length = None
            db.commit()
            updated_at = book.updated_at
            library.sync_library(db, state.storage, user)
            db.refresh(book)
            assert book.updated_at == updated_at
        assert book.spine_length == 100


@pytest.mark.parametrize("scanned_by_older_version", [False, True])
def test_a_damaged_epub_does_not_stop_the_scan(
    admin_client: TestClient, scanned_by_older_version: bool
) -> None:
    data = io.BytesIO(make_chapter_epub("Damaged", 3))
    with zipfile.ZipFile(data) as archive:
        opf = next(i for i in archive.infolist() if i.filename.endswith(".opf"))
    damaged = bytearray(data.getvalue())
    # An unknown compression method, in the archive's directory (the name's last occurrence).
    damaged[damaged.rfind(opf.filename.encode()) - 46 + 10] = 99
    state = admin_client.app.state
    with state.sessionmaker() as db:
        user = db.scalar(select(User))
        root = state.storage.library_root(user.id)
        root.mkdir(parents=True, exist_ok=True)
        files = {"a.epub": bytes(damaged), "b.epub": make_chapter_epub("Good", 3)}
        for name, content in files.items():
            (root / name).write_bytes(content)
            os.utime(root / name, (1, 1))  # not "still being written"
        if scanned_by_older_version:
            book = library.import_from_disk(db, state.storage, user, root / "a.epub")
            assert book.spine_length is None
        library.sync_library(db, state.storage, user)
        lengths = dict(db.execute(select(Book.original_filename, Book.spine_length)).all())
    assert lengths == {"a.epub": 0, "b.epub": 3}


@pytest.mark.parametrize("ncx", [True, False])
@pytest.mark.parametrize("nav", [None, "&nbsp;", " & "], ids=["missing", "entity", "ampersand"])
def test_a_bad_contents_file_does_not_hide_the_rest_of_the_book(
    admin_client: TestClient, nav: str | None, ncx: bool
) -> None:
    """The file is named in the book but missing, or has something in it that XML doesn't know."""
    data = make_epub3(chapters=60, nav=nav, ncx=ncx)
    book_id = upload(admin_client, "a.epub", data).json()["id"]
    with admin_client.app.state.sessionmaker() as db:
        book = db.get(Book, book_id)
        db.add(
            ReadingProgress(
                user_id=book.user_id,
                document=book.partial_md5,
                progress="/body/DocFragment[59]/body",
                percentage=0.985,
                timestamp=1,
            )
        )
        db.commit()
        assert library.get_entry(db, db.get(User, book.user_id), book_id).status == "reading"
        outline = chapters.outline_of(admin_client.app.state.storage, book)
        assert outline.spine_length == 60
        if ncx or nav == "&nbsp;":
            assert outline.chapter_titles == [f"Chapter {i}" for i in range(1, 61)]


def test_library_filter_keeps_a_long_mid_book_out_of_finished(admin_client: TestClient) -> None:
    book_id = upload(admin_client, "web.epub", make_chapter_epub("LongSerial", 3)).json()["id"]
    with admin_client.app.state.sessionmaker() as db:
        book = db.get(Book, book_id)
        book.spine_length = 426  # pretend it is a long web novel
        db.add(
            ReadingProgress(
                user_id=book.user_id,
                document=book.partial_md5,
                progress="/body/DocFragment[421]/body",
                percentage=0.988,
                timestamp=1,
            )
        )
        db.commit()
    assert "LongSerial" in admin_client.get("/?status=reading").text
    assert "LongSerial" not in admin_client.get("/?status=finished").text
