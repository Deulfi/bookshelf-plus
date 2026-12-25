"""Tests for the library scanner: manual scan, interval setting and the settings page."""

from __future__ import annotations

import os
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from bookshelf.config import Settings
from bookshelf.main import create_app
from bookshelf.models import Book
from bookshelf.services import scanner as scanner_service

from .conftest import ADMIN, make_epub


@pytest.fixture
def library_dir(tmp_path: Path) -> Path:
    folder = tmp_path / "library"
    folder.mkdir()
    return folder


@pytest.fixture
def app_client(tmp_path: Path, library_dir: Path):
    app = create_app(Settings(data_dir=tmp_path / "data", ingest_dir=library_dir))
    with TestClient(app) as client:
        username, password = ADMIN
        client.post(
            "/setup",
            data={"username": username, "password": password, "password_confirm": password},
        )
        yield client, app


def _add_book(folder: Path, name: str = "Book.epub") -> Path:
    path = folder / "Ada" / name
    path.parent.mkdir(exist_ok=True)
    path.write_bytes(make_epub())
    os.utime(path, (time.time() - 60,) * 2)
    return path


def test_manual_scan_adds_and_removes(app_client, library_dir):
    _client, app = app_client
    scanner = app.state.scanner
    book_file = _add_book(library_dir)
    scanner.last_result = None
    # Wait for any startup scan to finish, then scan on demand.
    while scanner.running:
        time.sleep(0.01)
    result = scanner.run_scan()
    assert result is not None and result.imported == 1
    book_file.unlink()
    _add_book(library_dir, "Other.epub").write_bytes(make_epub(title="Other", author="O"))
    os.utime(library_dir / "Ada" / "Other.epub", (time.time() - 60,) * 2)
    result = scanner.run_scan()
    assert result is not None and result.removed == 1
    with app.state.sessionmaker() as db:
        assert db.query(Book).count() == 1


@pytest.mark.filterwarnings("ignore:Exception in thread")  # see _TICK_SECONDS below
def test_scan_at_start_waits_for_a_running_scan(app_client, library_dir, monkeypatch):
    _client, app = app_client
    _add_book(library_dir)
    monkeypatch.undo()  # conftest.py turns the timer off
    monkeypatch.setattr(scanner_service, "START_DELAY", 0)
    # After this scan the timer would go on forever. A negative sleep() is an error, which ends it.
    monkeypatch.setattr(scanner_service, "_TICK_SECONDS", -1)
    scanner = app.state.scanner
    with scanner.lock:  # the Scan button, or a bulk rename
        scanner.start()
        [timer] = [thread for thread in threading.enumerate() if "_timer_loop" in thread.name]
        time.sleep(0.1)
        assert scanner.last_result is None
    timer.join(10)
    assert scanner.last_result.imported == 1
    assert not timer.is_alive()


def test_interval_is_saved_and_validated(app_client):
    client, app = app_client
    assert app.state.scanner.interval_minutes == 0
    assert client.post("/settings/scan-interval", data={"minutes": "60"}).status_code in (200, 303)
    assert app.state.scanner.interval_minutes == 60
    assert client.post("/settings/scan-interval", data={"minutes": "7"}).status_code == 422
    assert app.state.scanner.interval_minutes == 60


@pytest.mark.parametrize("shared", [False, True])
def test_a_scan_of_one_folder_does_not_postpone_the_regular_scan(tmp_path: Path, shared: bool):
    settings = Settings(data_dir=tmp_path / "data", ingest_dir=tmp_path if shared else None)
    scanner = create_app(settings).state.scanner
    scanner.run_scan(user_id=1)
    # A shared folder has only one scan, whoever asks for it.
    assert (scanner._started_at > 0) == shared
    scanner.run_scan()
    assert scanner._started_at > 0


def test_settings_page_shows_scan_card_and_button_works(app_client):
    client, _app = app_client
    page = client.get("/settings")
    assert "Scan automatically" in page.text
    # a shared folder is scanned with the Scan button at the top; the card has no second one
    assert "Scan all users" not in page.text
    response = client.post("/settings/scan", follow_redirects=False)
    assert response.status_code == 303


def test_scan_card_covers_user_folders_without_ingest_dir(admin_client: TestClient):
    page = admin_client.get("/settings").text
    assert "Scan all users" in page
    assert "data-scan-trigger" in admin_client.get("/").text


def test_scan_button_is_for_admins_with_a_shared_folder(app_client):
    client, _app = app_client
    assert "data-scan-trigger" in client.get("/").text
    client.post("/admin/users", data={"username": "bob", "password": "bobpass1"})
    client.post("/logout")
    client.post("/login", data={"username": "bob", "password": "bobpass1"})
    assert "data-scan-trigger" not in client.get("/").text
    assert client.post("/api/library/scan").status_code == 403


def test_ignore_patterns_set_on_the_settings_page(app_client, library_dir):
    client, app = app_client
    scanner = app.state.scanner
    while scanner.running:
        time.sleep(0.01)
    (library_dir / "@eaDir").mkdir()
    _add_book(library_dir / "@eaDir", "Thumb.epub").write_bytes(make_epub(title="Junk"))
    os.utime(library_dir / "@eaDir" / "Ada" / "Thumb.epub", (time.time() - 60,) * 2)
    response = client.post(
        "/settings/scan-ignore", data={"patterns": " @eaDir , *.tmp,,"}, follow_redirects=False
    )
    assert response.status_code == 303
    assert scanner.ignore_patterns == ("@eaDir", "*.tmp")
    assert scanner.interval_minutes == 0  # other saved settings stay
    assert scanner.run_scan().imported == 0
    assert 'value="@eaDir, *.tmp"' in client.get("/settings").text

    client.post("/settings/scan-interval", data={"minutes": "60"})
    assert scanner.ignore_patterns == ("@eaDir", "*.tmp")
    client.post("/settings/scan-ignore", data={"patterns": ""})
    assert scanner.run_scan().imported == 1
