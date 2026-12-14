"""KOReader set to match books by file name: its sync record is keyed by the name's hash, next to
the one keyed by the book's content. The newer of the two is the book's progress everywhere."""

from __future__ import annotations

from fastapi.testclient import TestClient

from bookshelf.security import md5_hex

from .conftest import ADMIN, make_chapter_epub, upload

SYNC = {"x-auth-user": ADMIN[0], "x-auth-key": md5_hex(ADMIN[1])}
POSITION = "/body/DocFragment[2]/body/p[1]"


def _push(client: TestClient, filename: str, position: str = POSITION, share: float = 0.4) -> None:
    body = {"document": md5_hex(filename), "progress": position, "percentage": share}
    assert client.put("/syncs/progress", json=body, headers=SYNC).status_code == 200


def _pull(client: TestClient, filename: str) -> dict:
    return client.get(f"/syncs/progress/{md5_hex(filename)}", headers=SYNC).json()


def _book(client: TestClient, filename: str = "a.epub", title: str = "Alpha", count: int = 3):
    return upload(client, filename, make_chapter_epub(title, count)).json()["id"]


def test_the_web_reader_and_the_app_continue_there(admin_client: TestClient) -> None:
    book_id = _book(admin_client)
    _push(admin_client, "a.epub")
    position = admin_client.get(f"/api/books/{book_id}/position").json()
    assert (position["progress"], position["percentage"]) == (POSITION, 0.4)
    [offline] = admin_client.get(f"/api/offline?opened={book_id}").json()["books"]
    assert {**offline["position"], "document": offline["document"]} == position


def test_the_device_gets_what_was_read_in_the_web_reader(admin_client: TestClient) -> None:
    book_id = _book(admin_client)
    url = f"/api/books/{book_id}/position"
    admin_client.put(url, json={"progress": POSITION, "fraction": 0.5})
    assert _pull(admin_client, "a.epub") == {}  # no device matches by name: no record for it
    _push(admin_client, "a.epub")
    later = "/body/DocFragment[3]/body/p[1]"
    admin_client.put(url, json={"progress": later, "fraction": 0.8, "seconds": 60})
    assert _pull(admin_client, "a.epub")["progress"] == later


def test_a_shared_file_name_is_left_alone(admin_client: TestClient) -> None:
    first = _book(admin_client, title="Alpha")
    _book(admin_client, title="Beta", count=4)
    _push(admin_client, "a.epub")
    body = {"progress": "/body/DocFragment[3]/body", "fraction": 0.8}
    admin_client.put(f"/api/books/{first}/position", json=body)
    assert _pull(admin_client, "a.epub")["percentage"] == 0.4


def test_resetting_the_progress_makes_the_book_unread(admin_client: TestClient) -> None:
    book_id = _book(admin_client)
    _push(admin_client, "a.epub")
    admin_client.post(f"/books/{book_id}/progress/delete")
    assert "Alpha" in admin_client.get("/?status=unread").text
    assert _pull(admin_client, "a.epub") == {}


def test_new_chapters_under_the_same_file_name(admin_client: TestClient) -> None:
    """The record stays (the name is the same), but its percentage is measured again."""
    book_id = _book(admin_client, count=4)
    _push(admin_client, "a.epub", "/body/DocFragment[4]", 1.0)
    new = {"file": ("a.epub", make_chapter_epub("Alpha", 8), "application/octet-stream")}
    assert admin_client.post(f"/books/{book_id}/file", files=new).status_code == 200
    assert _pull(admin_client, "a.epub")["percentage"] == 0.375
    assert "Alpha" in admin_client.get("/?status=reading").text
