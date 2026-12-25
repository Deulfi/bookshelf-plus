"""Tests for "Match existing books" and for the files that move along with a book."""

from __future__ import annotations

import html
import re
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from bookshelf.models import Book
from bookshelf.services import library as library_service
from bookshelf.services import renaming

from .conftest import make_epub, upload

PATTERN = "{author}/{title}/{title}"


def _add(client: TestClient, title: str, filename: str, author: str = "Ann") -> int:
    data = make_epub(title=title, author=author, series=None)
    return upload(client, filename, data).json()["id"]


def _path(client: TestClient, book_id: int) -> str:
    with client.app.state.sessionmaker() as db:
        return db.get(Book, book_id).file_path


def _root(client: TestClient, user_id: int = 1) -> Path:
    return client.app.state.storage.library_root(user_id)


def _files(root: Path) -> set[str]:
    return {p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file()}


def _set_pattern(client: TestClient, pattern: str = PATTERN) -> None:
    assert client.post("/settings/naming", data={"pattern": pattern}).status_code == 200


def _submit(client: TestClient, mode: str, ids: str = "", user_id: int = 1, **changes: str):
    page = client.get("/settings/rename").text
    fields = {
        name: html.unescape(re.search(rf'name="{name}" value="([^"]*)"', page)[1])
        for name in ("pattern", "newest")
    }
    response = client.post("/settings/rename", data={**fields, "mode": mode, "ids": ids, **changes})
    job = client.app.state.renamer.job(user_id)
    deadline = time.monotonic() + 10
    while job is not None and not job.finished:
        assert time.monotonic() < deadline
        time.sleep(0.01)
    return response


def test_moves_ticked_books_only(admin_client: TestClient):
    one, two, three = (_add(admin_client, t, f"{t.lower()}x.epub") for t in ("One", "Two", "Three"))
    assert "All your books match" in admin_client.get("/settings/rename").text
    _set_pattern(admin_client)
    page = admin_client.get("/settings/rename").text
    assert "Ann/One/onex.epub" in page and "Ann/One/One.epub" in page

    assert _submit(admin_client, "only", str(one)).status_code == 200
    assert _path(admin_client, one) == "Ann/One/One.epub"
    assert _path(admin_client, two) == "Ann/Two/twox.epub"

    _submit(admin_client, "all", str(two))  # everything else
    assert _path(admin_client, two) == "Ann/Two/twox.epub"
    assert _path(admin_client, three) == "Ann/Three/Three.epub"
    assert "Moved 1 book." in admin_client.get("/settings/rename?done=1").text

    _submit(admin_client, "all")
    assert "All your books match" in admin_client.get("/settings/rename").text
    assert _files(_root(admin_client)) == {
        "Ann/One/One.epub",
        "Ann/Two/Two.epub",
        "Ann/Three/Three.epub",
    }


def test_stale_or_empty_requests_move_nothing(admin_client: TestClient):
    book = _add(admin_client, "One", "onex.epub")
    _set_pattern(admin_client)
    for mode, changes in (
        ("all", {"pattern": "{title}"}),  # the pattern changed after the preview
        ("all", {"newest": "0"}),  # the book was added after the preview
        ("only", {}),
        ("", {}),
    ):
        assert _submit(admin_client, mode, **changes).status_code == 422
    assert _path(admin_client, book) == "Ann/One/onex.epub"


def test_a_taken_name_gets_a_number_and_counts_as_matching(admin_client: TestClient):
    _add(admin_client, "Same", "a.epub")
    data = make_epub(title="Same", author="Ann", series=None, with_cover=False)
    assert upload(admin_client, "b.epub", data).status_code < 300
    _set_pattern(admin_client)
    _submit(admin_client, "all")
    assert _files(_root(admin_client)) == {"Ann/Same/Same.epub", "Ann/Same/Same (2).epub"}
    assert "All your books match" in admin_client.get("/settings/rename").text


def test_users_only_move_their_own_books(admin_client: TestClient):
    mine = _add(admin_client, "Private", "secretx.epub")
    _set_pattern(admin_client)
    admin_client.post("/admin/users", data={"username": "bob", "password": "bobpass1"})
    admin_client.post("/logout")
    admin_client.post("/login", data={"username": "bob", "password": "bobpass1"})
    assert 'id="rename-books"' in admin_client.get("/settings").text
    assert "Private" not in admin_client.get("/settings/rename").text
    assert "Private" not in admin_client.get("/settings/rename/rows?newest=99").text
    data = {"pattern": PATTERN, "newest": "99", "mode": "only", "ids": str(mine)}
    assert admin_client.post("/settings/rename", data=data).status_code == 422
    assert _path(admin_client, mine) == "Ann/Private/secretx.epub"


def test_preview_is_paged(admin_client: TestClient, monkeypatch: pytest.MonkeyPatch):
    for title in ("One", "Two", "Three"):
        _add(admin_client, title, f"{title}x.epub")
    _set_pattern(admin_client)
    monkeypatch.setattr(renaming, "PAGE_SIZE", 2)
    page = admin_client.get("/settings/rename").text
    assert page.count("data-rename-book") == 2 and 'data-total="3"' in page
    more = html.unescape(re.search(r'hx-get="(/settings/rename/rows[^"]+)"', page)[1])
    rest = admin_client.get(more).text
    assert rest.count("data-rename-book") == 1 and "hx-get" not in rest


def test_one_failure_does_not_stop_the_rest_and_scans_wait(
    admin_client: TestClient, monkeypatch: pytest.MonkeyPatch
):
    one, two = _add(admin_client, "One", "onex.epub"), _add(admin_client, "Two", "twox.epub")
    _set_pattern(admin_client)
    storage, scanner = admin_client.app.state.storage, admin_client.app.state.scanner
    move = storage.move_book
    scans = []

    def flaky(book, relative):
        scans.append(scanner.run_scan())
        if book.id == one:
            raise PermissionError(13, "Permission denied")
        return move(book, relative)

    monkeypatch.setattr(storage, "move_book", flaky)
    _submit(admin_client, "all")
    assert scans == [None, None]  # refused while books move
    assert _path(admin_client, one) == "Ann/One/onex.epub"
    assert _path(admin_client, two) == "Ann/Two/Two.epub"
    page = admin_client.get("/settings/rename?done=1").text
    assert "Moved 1 book." in page and "One: Permission denied" in page


# --- Files that belong to a book ------------------------------------------------------------------


def _edit(client: TestClient, book_id: int, **changes: object) -> None:
    with client.app.state.sessionmaker() as db:
        library_service.update_metadata(
            db, client.app.state.storage, db.get(Book, book_id), **changes
        )


def _write(root: Path, *names: str) -> None:
    for name in names:
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(name)


def test_an_edit_moves_everything_in_the_books_own_folder(admin_client: TestClient):
    _set_pattern(admin_client)
    book = _add(admin_client, "Old", "x.epub")
    root = _root(admin_client)
    _write(root, "Ann/Old/cover.jpg", "Ann/Old/Old.opf", "Ann/Old/Old.sdr/metadata.epub.lua")
    _edit(admin_client, book, title="New")
    assert _files(root) == {
        "Ann/New/New.epub",
        "Ann/New/cover.jpg",
        "Ann/New/New.opf",  # files named after the book follow its name
        "Ann/New/New.sdr/metadata.epub.lua",
    }
    assert not (root / "Ann/Old").exists()


def test_shared_folders_only_give_up_files_named_after_the_book(admin_client: TestClient):
    _set_pattern(admin_client, "{author}/{title}")
    vol, _other = _add(admin_client, "Vol", "a.epub"), _add(admin_client, "Vol. 1", "b.epub")
    root = _root(admin_client)
    _write(root, "Ann/author.jpg", "Ann/Vol.jpg", "Ann/Vol. 1.jpg")
    _edit(admin_client, vol, author="Bob")
    assert _files(root) == {
        "Bob/Vol.epub",
        "Bob/Vol.jpg",
        "Ann/author.jpg",
        "Ann/Vol. 1.epub",
        "Ann/Vol. 1.jpg",
    }


def test_subfolders_of_other_works_stay(admin_client: TestClient):
    _set_pattern(admin_client, "{author}/{title}")
    book = _add(admin_client, "Solo", "a.epub")
    root = _root(admin_client)
    _write(root, "Ann/Audiobook/part1.mp3", "Ann/author.jpg")
    _edit(admin_client, book, author="Bob")
    assert _files(root) == {"Bob/Solo.epub", "Ann/Audiobook/part1.mp3", "Ann/author.jpg"}


def test_a_folder_whose_name_only_starts_like_the_book_stays(admin_client: TestClient):
    _set_pattern(admin_client, "{title}")
    book = _add(admin_client, "C", "a.epub")
    root = _root(admin_client)
    _write(root, "C.jpg", "C.sdr/metadata.epub.lua", "C. S. Lewis/Narnia/Narnia.jpg")
    _edit(admin_client, book, title="D")
    assert _files(root) == {
        "D.epub",
        "D.jpg",
        "D.sdr/metadata.epub.lua",
        "C. S. Lewis/Narnia/Narnia.jpg",
    }


def test_covers_stay_with_their_book_through_a_shared_folder(admin_client: TestClient):
    _set_pattern(admin_client)
    _add(admin_client, "One", "1.epub")
    _add(admin_client, "Two", "2.epub")
    root = _root(admin_client)
    _write(root, "Ann/One/cover.jpg", "Ann/Two/cover.jpg")
    _set_pattern(admin_client, "{author}/{title}")
    _submit(admin_client, "all")
    shared = {"Ann/One.epub", "Ann/One.cover.jpg", "Ann/Two.epub", "Ann/Two.cover.jpg"}
    assert _files(root) == shared
    _set_pattern(admin_client)
    _submit(admin_client, "all")
    for title in ("One", "Two"):  # and back again
        cover = root / f"Ann/{title}/{title}.cover.jpg"
        assert cover.read_text() == f"Ann/{title}/cover.jpg"


def test_companions_never_overwrite(admin_client: TestClient):
    _set_pattern(admin_client)
    book = _add(admin_client, "Old", "x.epub")
    root = _root(admin_client)
    _write(root, "Ann/Old/cover.jpg", "Ann/Old/Old.opf", "Ann/New/cover.jpg", "Ann/New/New.opf")
    _edit(admin_client, book, title="New")
    assert _files(root) == {
        "Ann/New/New.epub",
        "Ann/New/cover.jpg",
        "Ann/New/New.cover.jpg",
        "Ann/New/New.opf",
        "Ann/Old/Old.opf",  # its name is taken
    }
    assert (root / "Ann/New/cover.jpg").read_text() == "Ann/New/cover.jpg"
    assert (root / "Ann/New/New.opf").read_text() == "Ann/New/New.opf"


def test_a_change_of_case_renames_the_file(admin_client: TestClient):
    book = _add(admin_client, "Novel", "novel.epub")
    _set_pattern(admin_client)
    _submit(admin_client, "only", str(book))
    assert _path(admin_client, book) == "Ann/Novel/Novel.epub"
    assert [p.name for p in (_root(admin_client) / "Ann/Novel").iterdir()] == ["Novel.epub"]


NASTY = [
    'a<b>c:d"e/f\\g|h?i*j',
    "CON",
    "nul.txt",
    "Com1 ",
    "..",
    "???",
    ".hidden",
    "Ends with dots...",
    "tab\tnew\nline\x01\x7f",
    "[{title}] 100% #1 & 'quoted' $HOME",
    "龍" * 120,
    "😀" * 120,
    "é" * 60,
    "‮right to left",
]


def test_nasty_names_move_and_then_match(admin_client: TestClient):
    """Every book ends up at a name any file system accepts, its file is there, and the list is
    empty afterwards (nothing is offered again and again)."""
    ids = [_add(admin_client, f"Book {i}", f"b{i}.epub") for i in range(len(NASTY))]
    with admin_client.app.state.sessionmaker() as db:
        for book_id, name in zip(ids, NASTY, strict=True):
            book = db.get(Book, book_id)
            book.title = book.author = name
            book.original_filename = f"{name}.epub"
        db.commit()
    root = _root(admin_client)
    for pattern in ("{author}/x{title}", "{title}", "{author}/{originalFilename}"):
        _set_pattern(admin_client, pattern)
        _submit(admin_client, "all")
        assert admin_client.app.state.renamer.job(1).errors == []
        assert "All your books match" in admin_client.get("/settings/rename").text
        for book_id in ids:
            path = _path(admin_client, book_id)
            assert (root / path).is_file()
            for part in path.split("/"):
                assert len(part.encode()) <= 215  # Linux allows 255 bytes
                assert not re.search(r'[\\:*?"<>|\x00-\x1f\x7f]', part)
                assert part == part.strip(" .")
                assert part.split(".")[0].strip().upper() not in {"CON", "NUL", "COM1"}
        assert len(_files(root)) == len(ids)
    result = admin_client.app.state.scanner.run_scan()
    assert (result.imported, result.removed, result.error) == (0, 0, None)
