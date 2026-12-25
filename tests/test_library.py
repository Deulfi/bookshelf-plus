import errno
import io
import os
import shutil
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from bookshelf.services.metadata.base import parse_float
from bookshelf.storage import Storage

from .conftest import make_epub, make_epub3, upload


def test_upload_epub_extracts_metadata(admin_client: TestClient) -> None:
    epub = make_epub()
    response = upload(admin_client, "whatever.epub", epub)
    assert response.status_code == 201
    book_id = response.json()["id"]

    page = admin_client.get(f"/books/{book_id}")
    assert page.status_code == 200
    assert "The Test Book" in page.text
    assert "Ada Lovelace" in page.text
    assert "Some Illustrator" not in page.text  # only authors, not illustrators
    assert "Engines · Book 2" in page.text
    assert "<p>Second paragraph.</p>" in page.text

    cover = admin_client.get(f"/books/{book_id}/cover")
    assert cover.status_code == 200
    assert cover.headers["content-type"] == "image/jpeg"

    download = admin_client.get(f"/books/{book_id}/file")
    assert download.status_code == 200
    assert download.content == epub


def test_upload_epub_3_extracts_metadata(admin_client: TestClient) -> None:
    book_id = upload(admin_client, "whatever.epub", make_epub3(chapters=3)).json()["id"]
    page = admin_client.get(f"/books/{book_id}").text
    assert "A Modern Book" in page
    assert "Grace Hopper" in page and "Some Illustrator" not in page
    assert "Compilers · Book 3" in page
    chapters = admin_client.get(f"/books/{book_id}/chapters").text
    assert "Chapter 3" in chapters and "Start of the text" not in chapters  # not the landmarks
    assert admin_client.get(f"/books/{book_id}/cover").headers["content-type"] == "image/jpeg"


def test_replace_the_cover(admin_client: TestClient) -> None:
    book_id = upload(admin_client, "a.epub", make_epub(with_cover=False)).json()["id"]
    assert admin_client.get(f"/books/{book_id}/cover").status_code == 404

    def send(picture: bytes):
        form = {"title": "The Test Book"}
        files = {"cover": ("cover.png", picture)}
        return admin_client.post(
            f"/books/{book_id}", data=form, files=files, follow_redirects=False
        )

    picture = io.BytesIO()
    Image.new("RGB", (30, 45), "red").save(picture, "PNG")
    assert send(picture.getvalue()).status_code == 303
    cover = admin_client.get(f"/books/{book_id}/cover")
    assert cover.status_code == 200 and cover.headers["content-type"] == "image/jpeg"

    response = send(b"not a picture")
    assert response.status_code == 422
    assert "The cover image could not be read." in response.text
    assert admin_client.get(f"/books/{book_id}/cover").content == cover.content


def test_duplicate_upload_is_rejected(admin_client: TestClient) -> None:
    epub = make_epub()
    assert upload(admin_client, "a.epub", epub).status_code == 201
    duplicate = upload(admin_client, "b.epub", epub)
    assert duplicate.status_code == 409
    assert duplicate.json()["duplicate"] is True


def test_unsupported_and_empty_files(admin_client: TestClient) -> None:
    assert upload(admin_client, "virus.exe", b"MZ").status_code == 422
    assert upload(admin_client, "empty.epub", b"").status_code == 422


def test_filename_fallback_for_unparseable_files(admin_client: TestClient) -> None:
    response = upload(admin_client, "Jane Austen - Emma.mobi", b"not really a mobi file")
    assert response.status_code == 201
    page = admin_client.get(response.json()["url"])
    assert "Emma" in page.text and "Jane Austen" in page.text


def test_search_filter_and_fragment(admin_client: TestClient) -> None:
    upload(admin_client, "a.epub", make_epub(title="Dune", author="Frank Herbert", series=None))
    upload(admin_client, "b.epub", make_epub(title="Emma", author="Jane Austen", series=None))

    full = admin_client.get("/?q=herbert")
    assert "Dune" in full.text and "Emma" not in full.text
    assert "<html" in full.text

    fragment = admin_client.get("/?q=austen", headers={"HX-Request": "true"})
    assert "Emma" in fragment.text and "Dune" not in fragment.text
    assert "<html" not in fragment.text


def test_edit_and_delete_book(admin_client: TestClient) -> None:
    book_id = upload(admin_client, "a.epub", make_epub()).json()["id"]
    admin_client.post(
        f"/books/{book_id}",
        data={"title": "Renamed", "author": "Someone", "series": "", "series_index": "1,5"},
    )
    page = admin_client.get(f"/books/{book_id}")
    assert "Renamed" in page.text and "Someone" in page.text

    admin_client.post(f"/books/{book_id}/delete")
    assert admin_client.get(f"/books/{book_id}").status_code == 404


def test_the_id_of_a_deleted_book_is_not_given_out_again(admin_client: TestClient) -> None:
    wrong = upload(admin_client, "a.epub", make_epub(title="Wrong file")).json()["id"]
    admin_client.post(f"/books/{wrong}/delete", follow_redirects=False)
    right = upload(admin_client, "b.epub", make_epub(title="Right file")).json()["id"]
    assert right != wrong  # a KOReader that got the wrong one would not see a new link


def test_libraries_are_private(admin_client: TestClient, client: TestClient) -> None:
    book_id = upload(admin_client, "a.epub", make_epub()).json()["id"]
    admin_client.post("/admin/users", data={"username": "bob", "password": "bobpass1"})
    admin_client.post("/logout")
    client.post("/login", data={"username": "bob", "password": "bobpass1"})
    assert client.get(f"/books/{book_id}").status_code == 404
    assert client.get(f"/books/{book_id}/file").status_code == 404


def test_upload_requires_login(client: TestClient) -> None:
    assert upload(client, "a.epub", make_epub()).status_code == 401


def test_position_roundtrip(admin_client: TestClient) -> None:
    book_id = upload(admin_client, "a.epub", make_epub()).json()["id"]

    empty = admin_client.get(f"/api/books/{book_id}/position")
    assert empty.status_code == 200
    [saved] = admin_client.get(f"/api/offline?opened={book_id}").json()["books"]
    nowhere = {"progress": None, "percentage": None}
    assert empty.json() == {**nowhere, "document": saved["document"]}

    cfi = "epubcfi(/6/2[para:1]{1})"
    report = {"progress": cfi, "fraction": 0.42}
    put = admin_client.put(f"/api/books/{book_id}/position", json=report)
    assert put.status_code == 200
    assert put.json()["progress"] == cfi
    assert put.json()["percentage"] == 0.42

    got = admin_client.get(f"/api/books/{book_id}/position").json()
    assert got["progress"] == cfi
    assert got["percentage"] == 0.42
    assert got["device"] == "Web reader"

    # the record is the one the library displays (keyed by the book's partial_md5)
    page = admin_client.get(f"/books/{book_id}")
    assert "42%" in page.text


def test_position_requires_login(client: TestClient) -> None:
    assert client.get("/api/books/1/position").status_code == 401
    report = {"progress": "x", "fraction": 0.5}
    assert client.put("/api/books/1/position", json=report).status_code == 401


def test_position_is_private(admin_client: TestClient, client: TestClient) -> None:
    book_id = upload(admin_client, "a.epub", make_epub()).json()["id"]
    admin_client.post("/admin/users", data={"username": "bob", "password": "bobpass1"})
    admin_client.post("/logout")
    client.post("/login", data={"username": "bob", "password": "bobpass1"})
    assert client.get(f"/api/books/{book_id}/position").status_code == 404
    report = {"progress": "x", "fraction": 0.5}
    assert client.put(f"/api/books/{book_id}/position", json=report).status_code == 404


def test_a_failed_copy_leaves_no_file_in_the_library(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage = Storage(tmp_path)
    source, root = tmp_path / "upload", storage.library_root(1)
    source.write_bytes(b"whole book")

    def full_disk(source: Path, target: Path) -> None:
        target.write_bytes(b"whole")
        # The server can be killed here, and a scan would add half a book.
        assert list(storage.library_files(root)) == []
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(shutil, "copyfile", full_disk)
    with pytest.raises(OSError, match="No space"):
        storage.store_book(source, 1, "Author/Book.epub")
    assert list(root.iterdir()) == []


def test_a_move_never_overwrites_a_file_that_took_the_name_meanwhile(
    admin_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage = admin_client.app.state.storage
    admin_client.post("/settings/naming", data={"pattern": "{title}"})
    book_id = upload(admin_client, "a.txt", b"mine").json()["id"]
    root, unique_relative = storage.library_root(1), storage.unique_relative

    def upload_meanwhile(*args: object, **kwargs: object) -> str:
        free = unique_relative(*args, **kwargs)
        monkeypatch.undo()
        (root / free).write_bytes(b"theirs")
        return free

    monkeypatch.setattr(storage, "unique_relative", upload_meanwhile)
    admin_client.post(f"/books/{book_id}", data={"title": "Dune"})
    files = {path.name: path.read_bytes() for path in root.rglob("*.txt")}
    assert files == {"Dune.txt": b"theirs", "Dune (2).txt": b"mine"}
    assert admin_client.get(f"/books/{book_id}/file").content == b"mine"


@pytest.mark.skipif(sys.platform == "win32", reason="Windows lets only administrators make links")
def test_a_broken_link_takes_a_name(tmp_path: Path) -> None:
    storage = Storage(tmp_path)
    root = storage.library_root(1)
    root.mkdir(parents=True)
    (root / "Dune.txt").symlink_to(root / "gone.txt")
    # If it didn't, uploads and moves would try to create "Dune.txt" forever.
    assert storage.unique_relative(1, "Dune.txt") == "Dune (2).txt"


def test_upload_works_on_a_share_that_refuses_chmod(
    admin_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(*args, **kwargs):
        raise PermissionError(errno.EPERM, "Operation not permitted")

    monkeypatch.setattr(os, "chmod", refuse)
    assert upload(admin_client, "a.epub", make_epub()).status_code == 201


def test_disk_errors_are_explained(
    admin_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    book_id = upload(admin_client, "a.epub", make_epub()).json()["id"]
    storage = admin_client.app.state.storage

    def full_disk(*args, **kwargs):
        raise OSError(errno.ENOSPC, "No space left on device")

    def read_only(*args, **kwargs):
        raise PermissionError(errno.EACCES, "Permission denied")

    monkeypatch.setattr(storage, "store_book", full_disk)
    monkeypatch.setattr(storage, "replace_book_file", full_disk)
    monkeypatch.setattr(storage, "delete_book_files", read_only)
    message = "The server could not save the file: No space left on device."

    response = upload(admin_client, "b.epub", make_epub(title="Other"))
    assert response.status_code == 422 and response.json()["error"] == message
    response = admin_client.post(
        f"/books/{book_id}/file", files={"file": ("a.epub", make_epub(title="New"))}
    )
    assert response.status_code == 422 and message in response.text
    response = admin_client.post(f"/books/{book_id}/delete")
    assert response.status_code == 422
    assert "The server could not delete the file: Permission denied." in response.text
    assert admin_client.get(f"/books/{book_id}").status_code == 200


@pytest.mark.parametrize("value", ["nan", "inf", "-Infinity", "1e999"])
def test_numbers_must_be_finite(value: str) -> None:
    assert parse_float(value) is None


def test_the_progress_dialog_refuses_nan(admin_client: TestClient) -> None:
    book_id = upload(admin_client, "a.epub", make_epub()).json()["id"]
    for data, message in (
        ({"mode": "percent", "percent": "nan"}, "Enter a percentage from 0 to 100."),
        ({"mode": "chapter", "chapter": "nan"}, "Enter a chapter number."),
    ):
        response = admin_client.post(f"/books/{book_id}/progress", data=data)
        assert response.status_code == 422 and message in response.text
