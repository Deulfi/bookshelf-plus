"""Input limits and malformed-input handling (from the 2026-11-26 code review)."""

from __future__ import annotations

import asyncio
import io
import os
import re
import threading
import time
import zipfile
from pathlib import Path
from xml.etree import ElementTree

import httpx
import pytest
from fastapi.testclient import TestClient
from PIL import Image
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

from bookshelf import __main__ as command_line
from bookshelf.config import Settings
from bookshelf.main import create_app
from bookshelf.models import Book, User
from bookshelf.routers import library as library_router
from bookshelf.security import md5_hex
from bookshelf.services import chapters, library, users, webnovels
from bookshelf.services.files import FileStore, PreconditionFailed
from bookshelf.services.lncrawl import (
    Artifact,
    Job,
    WebnovelClient,
    WebnovelError,
    WebnovelNoAnswer,
    WebnovelUnavailable,
)
from bookshelf.services.metadata.base import read_member

from .conftest import ADMIN, make_epub, upload

HEADERS = {"x-auth-user": ADMIN[0], "x-auth-key": md5_hex(ADMIN[1])}


# --- cover upload ----------------------------------------------------------------------------


def test_oversized_cover_is_rejected(
    admin_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(library_router, "MAX_COVER_BYTES", 1024)
    book_id = upload(admin_client, "a.epub", make_epub()).json()["id"]
    response = admin_client.post(
        f"/books/{book_id}",
        data={"title": "Changed"},
        files={"cover": ("cover.jpg", b"x" * 2048, "image/jpeg")},
        follow_redirects=False,
    )
    assert response.status_code == 422
    assert "too large" in response.text


# --- KOSync field lengths --------------------------------------------------------------------


def test_kosync_rejects_oversized_fields(admin_client: TestClient) -> None:
    body = {"document": "d" * 129, "progress": "p", "percentage": 0.5}
    response = admin_client.put("/syncs/progress", json=body, headers=HEADERS)
    assert response.status_code == 403
    assert response.json()["code"] == 2003

    body = {"document": "d" * 32, "progress": "p" * 5000, "percentage": 0.5}
    assert admin_client.put("/syncs/progress", json=body, headers=HEADERS).status_code == 403

    body = {"document": "d" * 128, "progress": "p" * 100, "percentage": 0.5}
    assert admin_client.put("/syncs/progress", json=body, headers=HEADERS).status_code == 200


# --- blank form fields -----------------------------------------------------------------------


def test_blank_login_and_setup_rerender_the_page(client: TestClient) -> None:
    setup = client.post("/setup", data={"username": "", "password": "", "password_confirm": ""})
    assert setup.status_code == 422
    assert "text/html" in setup.headers["content-type"]

    client.post(
        "/setup",
        data={"username": "admin", "password": "secret123", "password_confirm": "secret123"},
    )
    client.cookies.clear()
    login = client.post("/login", data={"username": "", "password": ""})
    assert login.status_code == 401
    assert "text/html" in login.headers["content-type"]


# --- chapters: nesting and oversized members -------------------------------------------------


def _nested_epub(depth: int) -> bytes:
    """make_epub's book with a chapter nested deeper than the recursion limit allows."""
    source = zipfile.ZipFile(io.BytesIO(make_epub()))
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for info in source.infolist():
            data = source.read(info)
            if info.filename == "OEBPS/text.xhtml":
                nested = "<div>" * depth + "<p>text</p>" + "</div>" * depth
                data = f"<html><body>{nested}</body></html>".encode()
            archive.writestr(info.filename, data)
    return buffer.getvalue()


def test_deeply_nested_chapter_reads_as_unavailable(admin_client: TestClient) -> None:
    book_id = upload(admin_client, "deep.epub", _nested_epub(3000)).json()["id"]
    assert admin_client.get(f"/books/{book_id}").status_code == 200
    with admin_client.app.state.sessionmaker() as db:
        book = db.get(Book, book_id)
        outline = chapters.outline_of(admin_client.app.state.storage, book)
    assert outline is not None
    assert outline.section(0) is None  # RecursionError in the walk is handled, not raised


def test_read_member_refuses_oversized_member() -> None:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("big.xml", b"a" * 5000)
        archive.writestr("small.xml", b"<a/>")
    with zipfile.ZipFile(buffer) as archive:
        assert read_member(archive, "small.xml", limit=100) == b"<a/>"
        with pytest.raises(ValueError):
            read_member(archive, "big.xml", limit=100)


# --- WebDAV commit ---------------------------------------------------------------------------


def test_concurrent_if_match_commits_only_one_wins(tmp_path: Path) -> None:
    store = FileStore(tmp_path)
    first = store.new_temp_path()
    first.write_bytes(b"v1")
    store.commit(first, "a.sqlite3")
    etag = store.get("a.sqlite3").etag

    results: list[str] = []

    def put(content: bytes) -> None:
        temp = store.new_temp_path()
        temp.write_bytes(content)
        try:
            store.commit(temp, "a.sqlite3", if_match=etag)
            results.append("ok")
        except PreconditionFailed:
            results.append("412")

    threads = [threading.Thread(target=put, args=(b"v%d" % i,)) for i in range(2, 8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert results.count("ok") == 1
    assert results.count("412") == len(threads) - 1


# --- web-novel client ------------------------------------------------------------------------


def _client(handler, **kwargs) -> WebnovelClient:
    client = WebnovelClient("https://lncrawl.test", "u", "p", **kwargs)
    client._http = httpx.Client(
        base_url="https://lncrawl.test", transport=httpx.MockTransport(handler)
    )
    return client


@pytest.mark.parametrize("url", ["ftp://x.test/a", "javascript:alert(1)", "novel", "http://"])
def test_novel_url_must_be_http(url: str) -> None:
    with pytest.raises(WebnovelError):
        webnovels._clean_url(url)


def test_novel_url_length_and_trim() -> None:
    assert webnovels._clean_url("  https://x.test/n  ") == "https://x.test/n"
    with pytest.raises(WebnovelError):
        webnovels._clean_url("https://x.test/" + "a" * 600)


def test_unexpected_lncrawl_replies_become_webnovel_errors() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.startswith("/api/job/create"):
            return httpx.Response(200, json={"detail": "nope"})  # no "id"
        if request.url.path.endswith("/artifacts"):
            return httpx.Response(200, json={"detail": "nope"})  # not a list
        return httpx.Response(200, text="<html>not json</html>")

    client = _client(handler)
    with pytest.raises(WebnovelError):
        client.submit_fetch("https://x.test/n")
    with pytest.raises(WebnovelError):
        client.latest_epub("nv")
    with pytest.raises(WebnovelError):
        client.job("j1")


def test_job_with_garbage_progress_parses() -> None:
    job = Job.from_json({"id": "j", "status": 1, "progress": "n/a"})
    assert job.progress == 0


def test_download_stops_at_the_size_cap(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/auth/login":
            return httpx.Response(200, json={"token": "t"})
        return httpx.Response(200, content=b"x" * 10_000)

    artifact = Artifact("a.epub", 0, "novels/a.epub", 1)  # size unknown
    dest = tmp_path / "out.epub"
    with pytest.raises(WebnovelError):
        _client(handler, max_download_bytes=1000).download_epub(artifact, dest)
    assert not dest.exists()

    _client(handler, max_download_bytes=20_000).download_epub(artifact, dest)
    assert dest.stat().st_size == 10_000


# --- large libraries (2026-11-26 review, round 12) ------------------------------------------


def test_books_by_document_handles_more_ids_than_one_statement_takes(
    admin_client: TestClient,
) -> None:
    """A KOReader statistics database can list thousands of books; the lookup is chunked."""
    from sqlalchemy import select

    from bookshelf.db import IN_CHUNK
    from bookshelf.models import User
    from bookshelf.services import library

    book_id = upload(admin_client, "a.epub", make_epub(title="Known", series=None)).json()["id"]
    with admin_client.app.state.sessionmaker() as db:
        user = db.scalar(select(User))
        known = db.get(Book, book_id).partial_md5
        ids = [f"{n:032x}" for n in range(IN_CHUNK * 3)] + [known]
        found = library.books_by_document(db, user, ids)
    assert list(found) == [known]


def test_deleting_a_user_removes_their_book_files(admin_client: TestClient) -> None:
    from sqlalchemy import func, select

    from bookshelf.services import users

    admin_client.post("/admin/users", data={"username": "bob", "password": "bobpass1"})
    app = admin_client.app
    storage = app.state.storage
    files = []
    with app.state.sessionmaker() as db:
        bob = users.get_by_username(db, "bob")
        for n in range(3):
            path = storage.library_root(bob.id) / f"b{n}.epub"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"x")
            files.append(path)
            db.add(
                Book(
                    user_id=bob.id,
                    title=f"B{n}",
                    original_filename=path.name,
                    file_path=path.name,
                    format="epub",
                    file_size=1,
                    partial_md5=f"{n:032x}",
                    filename_md5=f"{n:032x}",
                )
            )
        db.commit()
        users.delete_user(db, storage, bob)
        assert db.scalar(select(func.count(Book.id))) == 0
    assert not any(path.exists() for path in files)


def test_forwarded_allow_ips_is_a_setting(monkeypatch: pytest.MonkeyPatch) -> None:
    from bookshelf.config import Settings

    monkeypatch.delenv("BOOKSHELF_FORWARDED_ALLOW_IPS", raising=False)
    monkeypatch.delenv("FORWARDED_ALLOW_IPS", raising=False)
    assert Settings.from_env().forwarded_allow_ips == "127.0.0.1"
    monkeypatch.setenv("FORWARDED_ALLOW_IPS", "10.0.0.1")  # uvicorn's name, still honoured
    assert Settings.from_env().forwarded_allow_ips == "10.0.0.1"
    monkeypatch.setenv("BOOKSHELF_FORWARDED_ALLOW_IPS", "*")
    assert Settings.from_env().forwarded_allow_ips == "*"


# --- 2026-12-02 review fixes -----------------------------------------------------------------


def test_nan_and_oversized_numbers_are_rejected(admin_client: TestClient) -> None:
    book_id = upload(admin_client, "n.epub", make_epub()).json()["id"]
    bad = admin_client.put(
        f"/api/books/{book_id}/position",
        content='{"progress": "/body/DocFragment[1]", "fraction": NaN}',
        headers={"content-type": "application/json"},
    )
    assert bad.status_code == 422
    assert admin_client.get("/?page=1000000000000000000000").status_code == 422
    assert admin_client.get(f"/read/{book_id}?fraction=nan").status_code == 422


def test_store_book_never_overwrites(tmp_path: Path) -> None:
    from bookshelf.storage import Storage

    storage = Storage(tmp_path)
    source = tmp_path / "src"
    source.write_bytes(b"one")
    first = storage.store_book(source, 1, "A/B.epub")
    source.write_bytes(b"two")
    second = storage.store_book(source, 1, "A/B.epub")
    assert first != second
    assert (storage.library_root(1) / first).read_bytes() == b"one"


@pytest.mark.parametrize("path", ["../x.epub", "/abs.epub", "http://evil/x", "a//b.epub"])
def test_download_rejects_odd_artifact_paths(tmp_path: Path, path: str) -> None:
    client = WebnovelClient("http://lncrawl.invalid", "u", "p")
    artifact = Artifact("x.epub", 0, path, 0)
    with pytest.raises(WebnovelError):
        client.download_epub(artifact, tmp_path / "out.epub")


def test_deleting_a_user_removes_rows_before_files(
    admin_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = admin_client.app
    login = {"username": "temp", "password": "secret12"}
    admin_client.post("/admin/users", data=login)
    theirs = TestClient(app)
    theirs.post("/login", data=login)
    upload(theirs, "a.epub", make_epub())
    with app.state.sessionmaker() as db:
        user = users.get_by_username(db, "temp")
        monkeypatch.setattr(db, "commit", lambda: 1 / 0)  # the database can't save it
        with pytest.raises(ZeroDivisionError):
            users.delete_user(db, app.state.storage, user)
    assert list(app.state.storage.library_root(2).rglob("*.epub"))


def test_metadata_edit_moves_the_file_only_when_the_layout_changes(
    admin_client: TestClient,
) -> None:
    from bookshelf.services import library

    book_id = upload(admin_client, "m.epub", make_epub(series=None)).json()["id"]
    app = admin_client.app
    storage = app.state.storage
    with app.state.sessionmaker() as db:
        book = db.get(Book, book_id)
        root = storage.library_root(book.user_id)
        own = root / "Own Layout" / "m.epub"  # as if registered in place by a scan
        own.parent.mkdir(parents=True)
        storage.find_book_file(book).replace(own)
        book.file_path = "Own Layout/m.epub"
        db.commit()
        library.update_metadata(db, storage, book, description="changed")
        assert book.file_path == "Own Layout/m.epub" and own.is_file()
        library.update_metadata(db, storage, book, title="Renamed")
        assert book.file_path != "Own Layout/m.epub"
        assert storage.find_book_file(book) is not None


def test_repeated_wrong_passwords_are_refused_without_checking(
    admin_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bookshelf.services import users

    for _ in range(5):
        assert admin_client.get("/opds", auth=(ADMIN[0], "wrong")).status_code == 401
    calls = []
    monkeypatch.setattr(users, "authenticate", lambda *a: calls.append(a))
    blocked = admin_client.get("/opds", auth=(ADMIN[0], ADMIN[1]))
    assert blocked.status_code == 429 and int(blocked.headers["retry-after"]) > 0
    assert calls == []  # no password check was made
    sync = admin_client.get(
        "/users/auth", headers={"x-auth-user": ADMIN[0], "x-auth-key": md5_hex(ADMIN[1])}
    )
    assert sync.status_code == 429 and sync.json()["code"] == 2001
    login = admin_client.post("/login", data={"username": ADMIN[0], "password": ADMIN[1]})
    assert login.status_code == 429


def test_throttle_is_per_address_and_resets_on_success() -> None:
    from bookshelf.throttle import LoginThrottle

    throttle = LoginThrottle(limit=2, window=60)
    throttle.failed("1.1.1.1", "Ann")
    throttle.failed("1.1.1.1", "ann")
    assert throttle.retry_after("1.1.1.1", "ANN") > 0
    assert throttle.retry_after("2.2.2.2", "ann") == 0  # someone else can't lock Ann out
    throttle.succeeded("1.1.1.1", "ann")
    assert throttle.retry_after("1.1.1.1", "ann") == 0

    throttle.failed("1.1.1.1", "x" * 1_000_000)
    assert [len(name) for _, name in throttle._failures] == [64]  # not the whole megabyte


def test_webdav_quota(tmp_path: Path) -> None:
    from bookshelf.config import Settings
    from bookshelf.main import create_app

    settings = Settings(data_dir=tmp_path / "data", max_webdav_mb=1)
    with TestClient(create_app(settings)) as c:
        c.post(
            "/setup",
            data={"username": ADMIN[0], "password": ADMIN[1], "password_confirm": ADMIN[1]},
        )
        half = b"x" * (600 * 1024)
        assert c.put("/webdav/a.bin", content=half, auth=ADMIN).status_code == 201
        assert c.put("/webdav/b.bin", content=half, auth=ADMIN).status_code == 507
        assert c.put("/webdav/a.bin", content=half + b"y", auth=ADMIN).status_code == 204


# --- from the 2026-12-08 audit ----------------------------------------------------------------


def test_reader_page_lets_only_its_own_scripts_run(admin_client: TestClient) -> None:
    book_id = upload(admin_client, "a.epub", make_epub()).json()["id"]
    for url in (f"/read/{book_id}", "/offline/read"):
        page = admin_client.get(url)
        policy = page.headers["content-security-policy"]
        nonce = re.search(r"script-src 'nonce-([^']+)' 'strict-dynamic'", policy)[1]
        scripts = [s for s in re.findall(r"<script[^>]*>", page.text) if "/json" not in s]
        assert len(scripts) == 3
        assert all(f'nonce="{nonce}"' in script for script in scripts)
    file = admin_client.get(f"/books/{book_id}/file")
    assert file.headers["x-content-type-options"] == "nosniff"


def _damaged_png() -> bytes:
    """A PNG with a broken second data chunk, for which Pillow raises a SyntaxError."""
    buffer = io.BytesIO()
    Image.effect_noise((300, 400), 90).convert("RGB").save(buffer, "PNG")
    start, chunk, rest = buffer.getvalue().partition(b"IDAT")
    return start + chunk + rest.replace(b"IDAT", b"\0\1\2\3", 1)


def _put_in_library(app, name: str, data: bytes) -> None:
    path = app.state.storage.library_root(1) / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    os.utime(path, (1_700_000_000, 1_700_000_000))  # not "still being written"


def _comic(page: bytes) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("01.png", page)
    return buffer.getvalue()


def test_damaged_cover_does_not_stop_the_scan(admin_client: TestClient) -> None:
    _put_in_library(admin_client.app, "a.cbz", _comic(_damaged_png()))
    _put_in_library(admin_client.app, "b.epub", make_epub())
    with admin_client.app.state.sessionmaker() as db:
        assert library.sync_library(db, admin_client.app.state.storage, db.get(User, 1)) == 2


def test_unexpected_error_in_one_book_does_not_stop_the_scan(
    admin_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    extract = library.extract_metadata

    def fail_for_a(path, fmt, filename):
        if filename == "a.cbz":
            raise RuntimeError("broken")
        return extract(path, fmt, filename)

    monkeypatch.setattr(library, "extract_metadata", fail_for_a)
    _put_in_library(admin_client.app, "a.cbz", _comic(b""))
    _put_in_library(admin_client.app, "b.epub", make_epub())
    with admin_client.app.state.sessionmaker() as db:
        assert library.sync_library(db, admin_client.app.state.storage, db.get(User, 1)) == 1


def test_edit_during_a_scan_keeps_the_entry(
    admin_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage = admin_client.app.state.storage
    book_id = upload(admin_client, "a.epub", make_epub()).json()["id"]
    find = storage.find_book_file
    edited = []

    def edit_then_find(row):
        if not edited:  # after the scan read the row, before it looks for the file
            edited.append(True)
            with admin_client.app.state.sessionmaker() as other:
                library.update_metadata(other, storage, other.get(Book, book_id), title="Edited")
        return find(row)

    monkeypatch.setattr(storage, "find_book_file", edit_then_find)
    with admin_client.app.state.sessionmaker() as db:
        assert library.prune_missing(db, storage) == 0
        assert db.get(Book, book_id).title == "Edited"
    assert admin_client.get(f"/books/{book_id}/cover").status_code == 200


def test_edit_is_saved_when_the_file_cannot_be_moved(
    admin_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    book_id = upload(admin_client, "a.epub", make_epub()).json()["id"]

    def refuse(*_args):
        raise PermissionError(13, "Read-only file system")

    root = admin_client.app.state.storage.library_root(1)
    files = sorted(root.rglob("*"))
    for name in ("replace", "rename"):
        monkeypatch.setattr(os, name, refuse)
    monkeypatch.setattr("bookshelf.storage.shutil.copy2", refuse)
    saved = admin_client.post(f"/books/{book_id}", data={"title": "New"}, follow_redirects=False)
    assert saved.status_code == 303
    assert "New" in admin_client.get(f"/books/{book_id}").text
    assert admin_client.get(f"/books/{book_id}/file").status_code == 200
    assert sorted(root.rglob("*")) == files  # nothing left behind at the new place


def test_same_file_uploaded_twice_at_once(
    admin_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    epub = make_epub()
    extract = library.extract_metadata

    def other_upload_first(*args):
        monkeypatch.setattr(library, "extract_metadata", extract)
        assert upload(admin_client, "a.epub", epub).status_code == 201
        return extract(*args)

    monkeypatch.setattr(library, "extract_metadata", other_upload_first)
    second = upload(admin_client, "a.epub", epub)
    assert second.status_code == 409
    assert len(list(admin_client.app.state.storage.library_root(1).rglob("*.epub"))) == 1


def test_if_match_holds_across_requests(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Every request has its own FileStore; two uploads based on one version can't both win."""
    stores = [FileStore(tmp_path), FileStore(tmp_path)]
    (tmp_path / "s.db").write_bytes(b"old")
    etag = stores[0].get("s.db").etag
    get = FileStore.get

    def slow_get(self, name):
        found = get(self, name)
        time.sleep(0.05)  # both threads would pass the check before either replaces the file
        return found

    monkeypatch.setattr(FileStore, "get", slow_get)
    results = []

    def put(store: FileStore, body: bytes) -> None:
        temp = store.new_temp_path()
        temp.write_bytes(body)
        try:
            store.commit(temp, "s.db", if_match=etag)
            results.append("saved")
        except PreconditionFailed:
            results.append("refused")

    threads = [
        threading.Thread(target=put, args=(s, b"new" * (i + 2))) for i, s in enumerate(stores)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sorted(results) == ["refused", "saved"]


def test_proxy_user_created_by_a_parallel_request(
    admin_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    create = users.create_user

    def other_request_first(db, name, **kwargs):
        with admin_client.app.state.sessionmaker() as other:
            create(other, name, password="secret1")
        return create(db, name, **kwargs)

    monkeypatch.setattr(users, "create_user", other_request_first)
    with admin_client.app.state.sessionmaker() as db:
        assert users.proxy_user(db, "newcomer").username == "newcomer"


def test_opds_feed_survives_control_characters(admin_client: TestClient) -> None:
    book_id = upload(admin_client, "a.epub", make_epub()).json()["id"]
    with admin_client.app.state.sessionmaker() as db:
        db.get(Book, book_id).title = "Nü\x00ll\x01\uffff"
        db.commit()
    feed = admin_client.get("/opds/books", auth=ADMIN)
    assert "Nüll" in "".join(ElementTree.fromstring(feed.content).itertext())


def test_docker_default_does_not_believe_made_up_addresses() -> None:
    """A client's own X-Forwarded-For entry comes first; the proxy adds the real address."""
    root = Path(__file__).parent.parent
    trusted = re.search(r"FORWARDED_ALLOW_IPS=(\S+)", (root / "Dockerfile").read_text("utf-8"))[1]
    assert f":-{trusted}}}" in (root / "docker-compose.yml").read_text("utf-8")
    assert f"IPS={trusted}\n" in (root / ".env.example").read_text("utf-8")
    seen = []

    async def app(scope, _receive, _send):
        seen.append(scope["client"][0])

    headers = [(b"x-forwarded-for", b"6.6.6.6, 203.0.113.9")]
    scope = {"type": "http", "scheme": "http", "client": ("172.18.0.2", 1), "headers": headers}
    asyncio.run(ProxyHeadersMiddleware(app, trusted)(scope, None, None))
    assert seen == ["203.0.113.9"]


def test_a_slow_download_holds_no_database_connection(admin_client: TestClient) -> None:
    book_id = upload(admin_client, "a.epub", make_epub()).json()["id"]
    app = admin_client.app
    pool = app.state.sessionmaker.kw["bind"].pool
    held: list[int] = []

    async def watched(scope, receive, send):
        async def note(message):
            if scope.get("path") == f"/books/{book_id}/file":
                held.append(pool.checkedout())
            await send(message)

        await app(scope, receive, note)

    reader = TestClient(watched)
    reader.cookies = admin_client.cookies
    assert reader.get(f"/books/{book_id}/file").status_code == 200
    assert held and set(held) == {0}


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (500, WebnovelError),
        (502, WebnovelUnavailable),
        (503, WebnovelUnavailable),
        (504, WebnovelNoAnswer),
    ],
)
def test_a_restarting_lncrawl_is_worth_retrying(
    tmp_path: Path, status: int, expected: type[WebnovelError]
) -> None:
    def signed_in(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/auth/login":
            return httpx.Response(200, json={"token": "t"})
        return httpx.Response(status)

    artifact = Artifact("x.epub", 0, "novels/x.epub", 0)
    down = _client(lambda request: httpx.Response(status))
    for call in (
        lambda: down.job("j"),
        down._login_token,
        lambda: _client(signed_in).download_epub(artifact, tmp_path / "out.epub"),
    ):
        with pytest.raises(WebnovelError) as raised:
            call()
        assert type(raised.value) is expected


def test_a_job_lncrawl_did_not_confirm_is_not_sent_again() -> None:
    def too_slow(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out", request=request)

    for answer in (too_slow, lambda request: httpx.Response(504)):
        client = _client(answer)
        for submit in (client.submit_fetch, client.submit_make_epub, client.submit_fetch_latest):
            with pytest.raises(WebnovelError) as raised:
                submit("x")
            assert not isinstance(raised.value, WebnovelUnavailable)  # polls would try again


@pytest.mark.parametrize("blank", ["", " "])
def test_empty_settings_mean_the_default(monkeypatch: pytest.MonkeyPatch, blank: str) -> None:
    for name in (
        "DATA_DIR",
        "INGEST_DIR",
        "MAX_UPLOAD_MB",
        "MAX_WEBDAV_MB",
        "SESSION_DAYS",
        "LNCRAWL_TIMEOUT",
        "LNCRAWL_VERIFY_TLS",
        "FORWARDED_ALLOW_IPS",
    ):
        monkeypatch.setenv(f"BOOKSHELF_{name}", blank)
    monkeypatch.delenv("FORWARDED_ALLOW_IPS", raising=False)
    settings = Settings.from_env()
    assert settings.data_dir == Path("./data") and settings.ingest_dir is None
    assert settings.forwarded_allow_ips == "127.0.0.1"
    assert (settings.max_upload_mb, settings.max_webdav_mb, settings.session_days) == (200, 200, 30)
    assert settings.lncrawl_timeout == 60 and settings.lncrawl_verify_tls is True

    served: list[tuple] = []
    monkeypatch.setattr(command_line, "_serve", lambda *args: served.append(args))
    monkeypatch.setenv("BOOKSHELF_HOST", "")
    monkeypatch.setenv("BOOKSHELF_PORT", " ")
    command_line.main(["serve"])
    assert served == [("0.0.0.0", 8080, False)]

    monkeypatch.setenv("BOOKSHELF_MAX_UPLOAD_MB", "abc")
    with pytest.raises(ValueError):
        Settings.from_env()


def test_start_removes_old_upload_leftovers(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = settings.data_dir
    (data / "tmp").mkdir(parents=True)
    (data / "files" / "1").mkdir(parents=True)
    names = (
        "tmp/old",
        "tmp/new",
        "tmp/locked",
        "files/1/.upload-old",
        "files/1/.upload-new",
        "files/1/statistics.sqlite3",
    )
    two_days_ago = time.time() - 2 * 86400
    for name in names:
        (data / name).write_bytes(b"x")
        if not name.endswith("new"):
            os.utime(data / name, (two_days_ago, two_days_ago))

    unlink = Path.unlink

    def refuse(path: Path, missing_ok: bool = False) -> None:
        if path.name == "locked":
            raise PermissionError("no")
        unlink(path, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", refuse)
    create_app(settings)
    assert [n for n in names if (data / n).exists()] == [
        "tmp/new",
        "tmp/locked",
        "files/1/.upload-new",
        "files/1/statistics.sqlite3",
    ]


def test_no_command_serves_with_the_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    served: list[tuple] = []
    monkeypatch.setattr(command_line, "_serve", lambda *args: served.append(args))
    monkeypatch.delenv("BOOKSHELF_HOST", raising=False)
    monkeypatch.setenv("BOOKSHELF_PORT", "9000")
    command_line.main([])
    assert served == [("0.0.0.0", 9000, False)]
