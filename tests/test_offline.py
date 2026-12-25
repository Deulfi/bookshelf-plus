"""Offline reading in the installed app: which books it keeps, and reading that arrives late."""

from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event, select

from bookshelf.models import ReadingReport, ReadingSession, WebReadingTime
from bookshelf.services import reading_log

from .conftest import make_epub, upload


def _setup(client: TestClient) -> dict:
    book_id = upload(client, "a.epub", make_epub(title="Emma")).json()["id"]
    data = client.get(f"/api/offline?opened={book_id}").json()
    return {"user": data["user"], **data["books"][0]}


def _item(book: dict, ended: int, **values) -> dict:
    return {
        "book_id": book["id"],
        "document": book["document"],
        "title": book["title"],
        "progress": "/body/DocFragment[1]/body/p[1]",
        "fraction": 0.4,
        "start_progress": "/body/DocFragment[1]/body",
        "start_fraction": 0.1,
        "seconds": 300,
        "ended": ended,
        "device_id": "phone",
        **values,
    }


def _send(client: TestClient, book: dict, *items: dict, **body):
    data = {"user_id": book["user"], "items": items, **body}
    return client.post("/api/offline/reading", json=data)


def _rows(client: TestClient, model) -> list:
    with client.app.state.sessionmaker() as db:
        return list(db.scalars(select(model)))


def test_app_keeps_opened_then_marked_books(admin_client: TestClient) -> None:
    ids = [
        upload(admin_client, f"{t}.epub", make_epub(title=t)).json()["id"]
        for t in ("One", "Two", "Three")
    ]
    assert admin_client.get("/api/offline").json()["books"] == []
    admin_client.post(f"/books/{ids[0]}/device", data={"enabled": "true"})
    data = admin_client.get(f"/api/offline?opened={ids[2]}&opened=999").json()
    assert [b["title"] for b in data["books"]] == ["Three", "One"]


def test_app_only_gets_own_books(admin_client: TestClient) -> None:
    book = _setup(admin_client)
    admin_client.post("/admin/users", data={"username": "bob", "password": "bobpass1"})
    admin_client.post("/logout")
    assert admin_client.get("/api/offline").status_code == 401
    admin_client.post("/login", data={"username": "bob", "password": "bobpass1"})
    assert admin_client.get(f"/api/offline?opened={book['id']}").json()["books"] == []
    assert _send(admin_client, book, _item(book, int(time.time()))).status_code == 409


def test_offline_pages(admin_client: TestClient) -> None:
    reader = admin_client.get("/offline/read")
    assert reader.status_code == 200 and '"offline": true' in reader.text
    assert "Saved on this device" in admin_client.get("/offline").text


def test_late_reading_keeps_its_time_and_counts_once(admin_client: TestClient) -> None:
    book = _setup(admin_client)
    yesterday = int(time.time()) - 86400
    items = [_item(book, yesterday), _item(book, yesterday + 300, fraction=0.5)]
    for _ in range(2):  # the answer got lost: the app sends everything again
        assert _send(admin_client, book, *items).json() == {"added": 2}
    [session] = _rows(admin_client, ReadingSession)
    assert (session.started_at, session.ended_at) == (yesterday - 300, yesterday + 300)
    assert (session.seconds, session.start_fraction, session.end_fraction) == (600, 0.1, 0.5)
    assert sum(row.seconds for row in _rows(admin_client, WebReadingTime)) == 600
    position = admin_client.get(book["positionUrl"]).json()
    assert (position["percentage"], position["timestamp"]) == (0.5, yesterday + 300)


def test_late_reading_sent_twice_at_once_counts_once(
    admin_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When the network is back, every open reader page sends the same list."""
    book = _setup(admin_client)
    add_time, both = reading_log.add_time, threading.Barrier(2)

    def add_time_together(*args, **values) -> None:
        with suppress(threading.BrokenBarrierError):
            both.wait(timeout=0.5)  # time for the other request to get here as well
        add_time(*args, **values)

    monkeypatch.setattr(reading_log, "add_time", add_time_together)
    item = _item(book, int(time.time()) - 3600)
    with ThreadPoolExecutor(2) as pool:
        answers = pool.map(lambda _: _send(admin_client, book, item).json(), range(2))
        assert list(answers) == [{"added": 1}] * 2
    assert [session.seconds for session in _rows(admin_client, ReadingSession)] == [300]
    assert sum(row.seconds for row in _rows(admin_client, WebReadingTime)) == 300


def test_late_reading_does_not_replace_a_newer_position(admin_client: TestClient) -> None:
    book = _setup(admin_client)
    newer = {"progress": "/body/DocFragment[1]/body/p[2]", "fraction": 0.8, "seconds": 60}
    admin_client.put(book["positionUrl"], json={**newer, "device_id": "phone"})
    _send(admin_client, book, _item(book, int(time.time()) - 7200))
    assert admin_client.get(book["positionUrl"]).json()["percentage"] == 0.8
    # ... but it is in the log, as a session of its own
    assert sorted(s.seconds for s in _rows(admin_client, ReadingSession)) == [60, 300]


def test_time_alone_does_not_replace_a_newer_position(admin_client: TestClient) -> None:
    """A reader that was left open is closed after another device read on."""
    book = _setup(admin_client)
    here = {"progress": "/body/DocFragment[1]/body/p[1]", "fraction": 0.4, "device_id": "phone"}
    newer = {"progress": "/body/DocFragment[1]/body/p[2]", "fraction": 0.8, "device_id": "kobo"}
    now = int(time.time())
    for body in ({**here, "seconds": 60}, newer, {**here, "seconds": 30, "time_only": True}):
        assert admin_client.put(book["positionUrl"], json=body).status_code == 200
    late = _item(book, now, time_only=True)
    assert _send(admin_client, book, late).json() == {"added": 1}
    assert admin_client.get(book["positionUrl"]).json()["percentage"] == 0.8
    [session] = _rows(admin_client, ReadingSession)
    assert (session.seconds, session.start_fraction, session.end_fraction) == (90, 0.4, 0.4)


CLOCKS = pytest.mark.parametrize("clock", [-3600, 0, 3600])  # seconds the device is ahead


@CLOCKS
def test_a_report_without_an_answer_counts_once(admin_client: TestClient, clock: int) -> None:
    """A page that was closed doesn't know whether its report arrived: the next one sends it too."""
    book = _setup(admin_client)
    with admin_client.app.state.sessionmaker() as db:
        db.add(ReadingReport(user_id=book["user"], key="long ago", received_at=1))
        db.commit()
    device_time = int(time.time()) + clock
    item = _item(book, device_time, key="k1")
    assert admin_client.put(book["positionUrl"], json=item).status_code == 200
    assert admin_client.get(book["positionUrl"]).json()["percentage"] == 0.4
    admin_client.post(f"/books/{book['id']}/progress/delete")
    for _ in range(2):
        assert _send(admin_client, book, item, now=device_time).json() == {"added": 1}
    assert admin_client.get(book["positionUrl"]).json()["progress"] is None  # still reset
    assert [session.seconds for session in _rows(admin_client, ReadingSession)] == [300]
    assert sum(row.seconds for row in _rows(admin_client, WebReadingTime)) == 300
    assert [report.key for report in _rows(admin_client, ReadingReport)] == ["k1"]


def test_a_report_that_arrives_after_its_copy_is_skipped(admin_client: TestClient) -> None:
    book = _setup(admin_client)
    now = int(time.time())
    items = [_item(book, now, key="k1"), _item(book, now, key="k2", fraction=0.5)]
    _send(admin_client, book, *items, now=now)
    assert admin_client.put(book["positionUrl"], json=items[0]).status_code == 200
    assert admin_client.get(book["positionUrl"]).json()["percentage"] == 0.5
    assert [session.seconds for session in _rows(admin_client, ReadingSession)] == [600]


def test_a_report_and_its_copy_at_the_same_moment_count_once(
    admin_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The book's page is loading while the reader's last report is still on its way."""
    book = _setup(admin_client)
    is_new_report, both = reading_log.is_new_report, threading.Barrier(2, timeout=5)

    def ask_together(*args) -> bool:
        both.wait()
        return is_new_report(*args)

    monkeypatch.setattr(reading_log, "is_new_report", ask_together)
    item = _item(book, int(time.time()), key="k1")
    with ThreadPoolExecutor(2) as pool:
        direct = pool.submit(admin_client.put, book["positionUrl"], json=item)
        late = pool.submit(_send, admin_client, book, item)
        assert (direct.result().status_code, late.result().status_code) == (200, 200)
    assert [session.seconds for session in _rows(admin_client, ReadingSession)] == [300]
    assert sum(row.seconds for row in _rows(admin_client, WebReadingTime)) == 300


@CLOCKS
def test_a_lost_report_becomes_the_position_unless_another_device_read_on(
    admin_client: TestClient, clock: int
) -> None:
    book = _setup(admin_client)
    now = int(time.time())

    def percentage_after_lost(ended: int, **values) -> float:
        item = _item(book, ended + clock, **values)
        assert _send(admin_client, book, item, now=now + clock).json() == {"added": 1}
        return admin_client.get(book["positionUrl"]).json()["percentage"]

    kobo = _item(book, now - 600, key="k1", fraction=0.2, device_id="kobo")
    _send(admin_client, book, kobo, now=now)
    assert percentage_after_lost(now - 300, key="k2", fraction=0.3) == 0.3
    # The report before it was saved after this one was made: the server was slow.
    admin_client.put(book["positionUrl"], json=_item(book, now, key="k3", fraction=0.4))
    assert percentage_after_lost(now - 5, key="k4", fraction=0.5) == 0.5
    admin_client.put(book["positionUrl"], json={**kobo, "key": "k5", "fraction": 0.6})
    assert percentage_after_lost(now - 60, key="k6", fraction=0.7) == 0.6


def test_late_reading_of_a_replaced_or_different_book(admin_client: TestClient) -> None:
    book = _setup(admin_client)
    now = int(time.time())
    other = _item(book, now, document="0" * 32, title="Another book")
    assert _send(admin_client, book, other).json() == {"added": 0}
    older_file = _item(book, now, document="0" * 32)
    assert _send(admin_client, book, older_file).json() == {"added": 1}
    assert admin_client.get(book["positionUrl"]).json()["progress"] == older_file["progress"]


def test_books_to_keep_are_loaded_in_one_go(admin_client: TestClient) -> None:
    ids = [
        upload(admin_client, f"{t}.epub", make_epub(title=t)).json()["id"]
        for t in ("One", "Two", "Three", "Four")
    ]
    statements: list[str] = []
    engine = admin_client.app.state.sessionmaker.kw["bind"]
    event.listen(engine, "before_cursor_execute", lambda *args: statements.append(args[2]))

    def count(opened: list[int]) -> int:
        statements.clear()
        books = admin_client.get("/api/offline", params={"opened": opened}).json()["books"]
        assert [b["id"] for b in books] == opened
        return len(statements)

    assert count(ids[:1]) == count(ids[::-1])
