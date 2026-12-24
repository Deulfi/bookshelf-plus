"""The Web novels tab: fetching and refreshing novels through lncrawl.

The lncrawl client is replaced with a scripted fake, so these never touch the network; the
state machine, the real EPUB ingest (import_book / replace_file) and the templates all run.
"""

from __future__ import annotations

import errno
import json
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError

from bookshelf.config import Settings
from bookshelf.main import create_app
from bookshelf.models import Book, User, WebnovelImport
from bookshelf.services import webnovels
from bookshelf.services.lncrawl import Artifact, Job, JobStatus

from .conftest import make_chapter_epub, make_epub, upload

URL = "https://novels.test/series/demo"


# --- scripted fake lncrawl client -----------------------------------------------------------


def _running(progress: int) -> Job:
    return Job(
        status=JobStatus.RUNNING,
        progress=progress,
        done=False,
        error="",
        novel_id=None,
    )


def _done(novel_id: str | None = None) -> Job:
    return Job(
        status=JobStatus.SUCCESS,
        progress=100,
        done=True,
        error="",
        novel_id=novel_id,
    )


def _failed(error: str) -> Job:
    return Job(
        status=JobStatus.FAILED,
        progress=100,
        done=True,
        error=error,
        novel_id=None,
    )


class FakeClient:
    """Returns pre-set Job objects per job id and writes ``epub`` as the downloaded EPUB."""

    def __init__(self, epub: bytes, jobs: dict[str, Job], *, novel_id: str = "nv1") -> None:
        self.epub = epub
        self.jobs = jobs
        self.novel_id = novel_id
        self.submitted: list[tuple[str, str]] = []

    def submit_fetch(self, url: str, *, full: bool = True) -> str:
        self.submitted.append(("fetch" if full else "fetch-details", url))
        return "job-fetch"

    def submit_make_epub(self, novel_id: str) -> str:
        self.submitted.append(("make", novel_id))
        return "job-render"

    def submit_fetch_latest(self, novel_id: str) -> str:
        self.submitted.append(("latest", novel_id))
        return "job-latest"

    def job(self, job_id: str) -> Job:
        return self.jobs[job_id]

    def cancel_job(self, job_id: str) -> None:
        self.submitted.append(("cancel", job_id))

    def latest_epub(self, novel_id: str) -> Artifact:
        return Artifact(
            file_name="Fetched Novel.epub",
            file_size=len(self.epub),
            output_file=f"novels/{novel_id}/artifacts/Fetched Novel.epub",
            created_at=1,
        )

    def download_epub(self, artifact: Artifact, dest: Path) -> None:
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(self.epub)


def _not_now(*_call: object) -> None:
    """``later`` for a request that ended before its background work ran."""


def _use(client: TestClient, fake: FakeClient) -> None:
    client.app.state.webnovels.client = fake


# --- fixtures ------------------------------------------------------------------------------


@pytest.fixture
def configured_client(tmp_path: Path):
    settings = Settings(
        data_dir=tmp_path / "data",
        lncrawl_url="https://lncrawl.test",
        lncrawl_username="admin",
        lncrawl_password="secret",
    )
    with TestClient(create_app(settings)) as client:
        client.post(
            "/setup",
            data={"username": "admin", "password": "secret123", "password_confirm": "secret123"},
            follow_redirects=False,
        )
        yield client


def _advance_to_done(client: TestClient, record_id: int, *, limit: int = 6) -> WebnovelImport:
    app = client.app
    with app.state.sessionmaker() as db:
        record = db.get(WebnovelImport, record_id)
        for _ in range(limit):
            if record.state != "running":
                break
            app.state.webnovels.advance(db, record)
        db.refresh(record)
        db.expunge(record)
        return record


# --- the two-step import -------------------------------------------------------------------


def test_import_creates_a_book_from_the_fetched_epub(configured_client: TestClient) -> None:
    fake = FakeClient(
        make_epub(title="Fetched Novel", series=None),
        {"job-fetch": _done(novel_id="nv1"), "job-render": _done()},
    )
    _use(configured_client, fake)
    app = configured_client.app
    with app.state.sessionmaker() as db:
        user = db.scalar(select(User))
        record = app.state.webnovels.start(db, user, URL)
        rid = record.id
    assert fake.submitted == [("fetch", URL)]

    record = _advance_to_done(configured_client, rid)
    assert record.state == "ready"
    assert record.novel_id == "nv1"
    assert record.book_id is not None
    assert fake.submitted == [("fetch", URL), ("make", "nv1")]

    with app.state.sessionmaker() as db:
        book = db.get(Book, record.book_id)
        assert book is not None
        assert book.title == "Fetched Novel"
        assert book.format == "epub"
    assert record.title == "Fetched Novel"


def test_a_running_crawl_reports_progress_and_submits_nothing_more(
    configured_client: TestClient,
) -> None:
    fake = FakeClient(make_epub(), {"job-fetch": _running(42)})
    _use(configured_client, fake)
    app = configured_client.app
    with app.state.sessionmaker() as db:
        user = db.scalar(select(User))
        record = app.state.webnovels.start(db, user, URL)
        app.state.webnovels.advance(db, record)
        assert record.state == "running"
        assert record.stage == "fetch"
        assert "42%" in record.message
    assert fake.submitted == [("fetch", URL)]


def test_a_transient_timeout_keeps_the_import_running(configured_client: TestClient) -> None:
    """A busy/unreachable lncrawl must not fail a crawl it is finishing fine — it retries."""

    class FlakyClient(FakeClient):
        def job(self, job_id: str) -> Job:
            raise webnovels.WebnovelUnavailable("the read operation timed out")

    fake = FlakyClient(make_epub(), {})
    _use(configured_client, fake)
    app = configured_client.app
    with app.state.sessionmaker() as db:
        user = db.scalar(select(User))
        record = app.state.webnovels.start(db, user, URL)
        app.state.webnovels.advance(db, record)
        assert record.state == "running"  # not failed
        assert "retry" in record.message.lower()


def test_a_blocked_source_marks_the_import_failed(configured_client: TestClient) -> None:
    fake = FakeClient(make_epub(), {"job-fetch": _failed("the site refused")})
    _use(configured_client, fake)
    app = configured_client.app
    with app.state.sessionmaker() as db:
        user = db.scalar(select(User))
        record = app.state.webnovels.start(db, user, URL)
        rid = record.id
    record = _advance_to_done(configured_client, rid)
    assert record.state == "failed"
    assert "the site refused" in record.message
    assert record.book_id is None


def test_empty_url_is_rejected(configured_client: TestClient) -> None:
    app = configured_client.app
    with app.state.sessionmaker() as db:
        user = db.scalar(select(User))
        with pytest.raises(webnovels.WebnovelError):
            app.state.webnovels.start(db, user, "   ")


# --- refresh (fetch-latest) ----------------------------------------------------------------


def _import_one(client: TestClient, epub: bytes) -> int:
    fake = FakeClient(epub, {"job-fetch": _done(novel_id="nv1"), "job-render": _done()})
    _use(client, fake)
    app = client.app
    with app.state.sessionmaker() as db:
        user = db.scalar(select(User))
        rid = app.state.webnovels.start(db, user, URL).id
    _advance_to_done(client, rid)
    return rid


def test_refresh_replaces_the_file_with_new_chapters(configured_client: TestClient) -> None:
    rid = _import_one(configured_client, make_chapter_epub("Serial", chapters=3))
    app = configured_client.app
    with app.state.sessionmaker() as db:
        book_id = db.get(WebnovelImport, rid).book_id
        before = db.get(Book, book_id).partial_md5

    fake = FakeClient(make_chapter_epub("Serial", chapters=6), {"job-latest": _done()})
    _use(configured_client, fake)
    with app.state.sessionmaker() as db:
        app.state.webnovels.refresh(db, db.get(WebnovelImport, rid), _not_now)
    record = _advance_to_done(configured_client, rid)

    assert record.state == "ready"
    assert ("latest", "nv1") in fake.submitted
    assert record.message == "Added 3 chapters (now 6)."
    with app.state.sessionmaker() as db:
        after = db.get(Book, book_id)
        assert after.partial_md5 != before
        assert after.file_size == len(make_chapter_epub("Serial", chapters=6))


def test_refresh_with_no_new_chapters_is_not_a_failure(configured_client: TestClient) -> None:
    epub = make_chapter_epub("Serial", chapters=3)
    rid = _import_one(configured_client, epub)
    app = configured_client.app

    fake = FakeClient(epub, {"job-latest": _done()})  # identical EPUB
    _use(configured_client, fake)
    with app.state.sessionmaker() as db:
        app.state.webnovels.refresh(db, db.get(WebnovelImport, rid), _not_now)
    record = _advance_to_done(configured_client, rid)
    assert record.state == "ready"
    assert record.message == "No new chapters (3 chapters)."


def test_a_rerendered_epub_with_the_same_chapters_keeps_the_current_file(
    configured_client: TestClient,
) -> None:
    """lncrawl builds a new EPUB on every update; one whose chapters match the book's must not
    replace the file, or every e-reader would download the book again for nothing."""
    rid = _import_one(configured_client, make_chapter_epub("Serial", chapters=3))
    app = configured_client.app
    with app.state.sessionmaker() as db:
        book_id = db.get(WebnovelImport, rid).book_id
        before = db.get(Book, book_id).partial_md5

    # Same chapters, but a different package (another title in the metadata): a new hash.
    rebuilt = make_chapter_epub("Serial (rebuilt)", chapters=3)
    fake = FakeClient(rebuilt, {"job-latest": _done()})
    _use(configured_client, fake)
    assert (
        configured_client.post(f"/webnovels/{rid}/refresh", follow_redirects=False).status_code
        == 303
    )
    record = _advance_to_done(configured_client, rid)

    assert record.message == "No new chapters (3 chapters)."
    with app.state.sessionmaker() as db:
        assert db.get(Book, book_id).partial_md5 == before


def test_a_refresh_says_it_is_checking_for_chapters_not_building(
    configured_client: TestClient,
) -> None:
    rid = _import_one(configured_client, make_chapter_epub("Serial", chapters=3))
    fake = FakeClient(make_epub(), {"job-latest": _running(40)})
    _use(configured_client, fake)
    configured_client.post(f"/webnovels/{rid}/refresh", follow_redirects=False)
    card = configured_client.post(f"/webnovels/{rid}/status").text
    assert "Checking for new chapters… 40%" in card


# --- the tab, router and templates ---------------------------------------------------------


def test_tab_hidden_until_configured(admin_client: TestClient) -> None:
    assert "/webnovels" not in admin_client.get("/").text
    page = admin_client.get("/webnovels")
    assert page.status_code == 200
    assert "Not set up yet" in page.text


def test_tab_shown_when_configured(configured_client: TestClient) -> None:
    assert "/webnovels" in configured_client.get("/").text
    page = configured_client.get("/webnovels")
    assert "Add web novel" in page.text


def test_tab_load_does_not_wait_for_lncrawl(
    configured_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A slow or unreachable lncrawl must not hold up the tab: the page only renders, and each
    running card polls its status once right after loading, then every few seconds."""
    fake = FakeClient(make_epub(), {"job-fetch": _running(10)})
    _use(configured_client, fake)
    app = configured_client.app
    with app.state.sessionmaker() as db:
        user = db.scalar(select(User))
        rid = app.state.webnovels.start(db, user, URL).id

    def unreachable(job_id: str) -> Job:
        raise AssertionError("the page asked lncrawl")

    monkeypatch.setattr(fake, "job", unreachable)
    page = configured_client.get("/webnovels").text
    assert f'hx-post="/webnovels/{rid}/status" hx-trigger="load, every 10s"' in page

    monkeypatch.setattr(fake, "job", lambda job_id: _running(20))
    card = configured_client.post(f"/webnovels/{rid}/status").text
    assert 'hx-trigger="every 10s"' in card  # a polled card doesn't poll again at once


def test_the_card_links_the_source_and_dates_the_log(configured_client: TestClient) -> None:
    rid = _import_one(configured_client, make_epub(series=None))
    page = configured_client.get("/webnovels").text
    assert f'href="{URL}" target="_blank" rel="noopener noreferrer"' in page
    # the time of the last check stands before its result
    assert re.search(r"just now</time> ·</span> Imported the EPUB\.", page)
    with configured_client.app.state.sessionmaker() as db:
        first_line = db.get(WebnovelImport, rid).log.splitlines()[0]
    assert re.match(r"\d{4}-\d\d-\d\d \d\d:\d\d Queued the crawl\.", first_line)


# --- trying again --------------------------------------------------------------------------


def test_a_failed_import_can_be_tried_again(configured_client: TestClient) -> None:
    fake = FakeClient(
        make_epub(title="Second Try", series=None),
        {"job-fetch": _failed("script.evaluate did not answer within 30s")},
    )
    _use(configured_client, fake)
    configured_client.post("/webnovels", data={"url": URL}, follow_redirects=False)
    with configured_client.app.state.sessionmaker() as db:
        rid = db.scalar(select(WebnovelImport.id))
    assert _advance_to_done(configured_client, rid).state == "failed"
    page = configured_client.get("/webnovels").text
    assert f"/webnovels/{rid}/retry" in page and "Try again" in page

    fake.jobs = {"job-fetch": _done(novel_id="nv1"), "job-render": _done()}
    resp = configured_client.post(f"/webnovels/{rid}/retry", follow_redirects=False)
    assert resp.status_code == 303
    assert fake.submitted.count(("fetch", URL)) == 2
    record = _advance_to_done(configured_client, rid)
    assert record.state == "ready"
    assert "Trying again." in record.log


def test_trying_again_continues_from_what_lncrawl_already_has(
    configured_client: TestClient,
) -> None:
    # A failed update of a known novel runs fetch-latest again, not a whole new crawl.
    rid = _import_one(configured_client, make_chapter_epub("Serial", chapters=3))
    fake = FakeClient(make_epub(), {"job-latest": _failed("timed out")})
    _use(configured_client, fake)
    configured_client.post(f"/webnovels/{rid}/refresh", follow_redirects=False)
    assert _advance_to_done(configured_client, rid).state == "failed"
    configured_client.post(f"/webnovels/{rid}/retry", follow_redirects=False)
    assert fake.submitted == [("latest", "nv1"), ("latest", "nv1")]

    # A failed link reads the source again, without crawling its chapters.
    book_id = upload(configured_client, "local.epub", make_epub(title="L", series=None)).json()[
        "id"
    ]
    fake2 = FakeClient(make_epub(), {"job-fetch": _failed("blocked")})
    _use(configured_client, fake2)
    configured_client.post(f"/books/{book_id}/link", data={"url": URL}, follow_redirects=False)
    with configured_client.app.state.sessionmaker() as db:
        lid = db.scalar(select(WebnovelImport.id).where(WebnovelImport.book_id == book_id))
    assert _advance_to_done(configured_client, lid).state == "failed"
    configured_client.post(f"/webnovels/{lid}/retry", follow_redirects=False)
    assert fake2.submitted == [("fetch-details", URL), ("fetch-details", URL)]


def test_only_failed_or_canceled_imports_are_retried(configured_client: TestClient) -> None:
    rid = _import_one(configured_client, make_epub(series=None))
    fake = FakeClient(make_epub(), {})
    _use(configured_client, fake)
    configured_client.post(f"/webnovels/{rid}/retry", follow_redirects=False)
    assert fake.submitted == []
    assert f"/webnovels/{rid}/retry" not in configured_client.get("/webnovels").text


def test_add_then_poll_renders_cards_and_imports(configured_client: TestClient) -> None:
    # The crawl is still running when the tab first loads, so the card shows "Working".
    fake = FakeClient(make_epub(title="Polled Novel", series=None), {"job-fetch": _running(10)})
    _use(configured_client, fake)

    added = configured_client.post("/webnovels", data={"url": URL}, follow_redirects=False)
    assert added.status_code == 303
    listing = configured_client.get("/webnovels").text
    assert URL in listing and "Working" in listing

    with configured_client.app.state.sessionmaker() as db:
        rid = db.scalar(select(WebnovelImport.id))

    # The crawl and render finish on lncrawl; each poll advances one step.
    fake.jobs["job-fetch"] = _done(novel_id="nv1")
    fake.jobs["job-render"] = _done()
    first = configured_client.post(f"/webnovels/{rid}/status").text
    assert "hx-post" in first  # fetch done -> rendering; still polling
    second = configured_client.post(f"/webnovels/{rid}/status").text
    assert "hx-post" not in second  # imported: polling stops

    with configured_client.app.state.sessionmaker() as db:
        record = db.get(WebnovelImport, rid)
        assert record.state == "ready"
        assert db.get(Book, record.book_id).title == "Polled Novel"


def test_cancel_stops_a_running_import(configured_client: TestClient) -> None:
    fake = FakeClient(make_epub(), {"job-fetch": _running(10)})
    _use(configured_client, fake)
    app = configured_client.app
    with app.state.sessionmaker() as db:
        user = db.scalar(select(User))
        rid = app.state.webnovels.start(db, user, URL).id

    resp = configured_client.post(f"/webnovels/{rid}/cancel", follow_redirects=False)
    assert resp.status_code == 303
    assert ("cancel", "job-fetch") in fake.submitted
    with app.state.sessionmaker() as db:
        record = db.get(WebnovelImport, rid)
        assert record.state == "canceled"
        assert record.job_id is None


@pytest.mark.parametrize("button", ["cancel", "delete"])
@pytest.mark.parametrize(
    ("waiting_for", "crawl"),
    [
        ("job", _running(10)),
        ("submit_make_epub", _done(novel_id="nv1")),
        ("download_epub", _done(novel_id="nv1")),
    ],
)
def test_canceling_while_lncrawl_is_answering(
    configured_client: TestClient, waiting_for: str, crawl: Job, button: str
) -> None:
    fake = FakeClient(make_epub(), {"job-fetch": crawl, "job-render": _done()})
    _use(configured_client, fake)
    configured_client.post("/webnovels", data={"url": URL})
    answer = getattr(fake, waiting_for)

    def answer_late(*args: object) -> object:
        setattr(fake, waiting_for, answer)
        configured_client.post(f"/webnovels/1/{button}", follow_redirects=False)
        configured_client.post("/webnovels", data={"url": f"{URL}/next"})
        return answer(*args)

    setattr(fake, waiting_for, answer_late)
    for _ in range(4):
        configured_client.post("/webnovels/1/status")

    with configured_client.app.state.sessionmaker() as db:
        assert db.scalar(select(func.count(Book.id))) == 0
        record = db.get(WebnovelImport, 1)
        if button == "delete":
            assert record is None
        else:
            assert (record.state, record.message) == ("canceled", "Canceled.")
        next_one = db.get(WebnovelImport, 2)
        assert (next_one.state, next_one.source_url) == ("running", f"{URL}/next")
    if waiting_for == "submit_make_epub":
        assert fake.submitted[-1] == ("cancel", "job-render")


def test_a_novel_added_twice_is_imported_once(
    configured_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    jobs = {"job-fetch": _done(novel_id="nv1"), "job-render": _done()}
    _use(configured_client, FakeClient(make_epub(), jobs))
    for _ in range(2):  # a double click
        configured_client.post("/webnovels", data={"url": URL})
    first = _advance_to_done(configured_client, 1)
    # Both can finish at the same moment. The slower one gets an error, and the next poll goes on.
    with monkeypatch.context() as patched:
        patched.setattr(webnovels, "for_book", lambda *args: None)
        with pytest.raises(IntegrityError):
            _advance_to_done(configured_client, 2)
    second = _advance_to_done(configured_client, 2)
    assert (first.state, second.state) == ("ready", "ready")
    assert first.book_id is not None and second.book_id is None
    # Only one of them keeps the book up to date.
    assert configured_client.get("/webnovels").text.count("Check for new chapters") == 1


def test_waiting_for_lncrawl_holds_no_database_connection(configured_client: TestClient) -> None:
    pool = configured_client.app.state.sessionmaker.kw["bind"].pool
    held: dict[str, int] = {}

    class Watched(FakeClient):
        def __getattribute__(self, name: str) -> object:
            if name in vars(FakeClient):  # a call, not a field
                held[name] = max(held.get(name, 0), pool.checkedout())
            return super().__getattribute__(name)

    epub = make_epub()
    jobs = {"job-fetch": _done(novel_id="nv1"), "job-render": _done(), "job-latest": _done()}
    book_id = upload(configured_client, "own.epub", make_epub(title="Own")).json()["id"]
    _use(configured_client, Watched(epub, jobs))
    configured_client.post("/webnovels", data={"url": URL})
    configured_client.post(f"/books/{book_id}/link", data={"url": URL})
    for rid in (1, 1, 2, 2):
        configured_client.post(f"/webnovels/{rid}/status")
    assert held == dict.fromkeys(
        ("submit_fetch", "job", "submit_make_epub", "submit_fetch_latest")
        + ("latest_epub", "download_epub"),
        0,
    )


@pytest.mark.parametrize(
    ("url", "error"), [("", "Enter a novel URL"), ("http://[abc", "Enter a web address starting")]
)
def test_an_unusable_url_shows_an_error(
    configured_client: TestClient, url: str, error: str
) -> None:
    response = configured_client.post("/webnovels", data={"url": url}, follow_redirects=False)
    assert response.status_code == 422
    assert error in response.text


def test_delete_removes_the_record_but_keeps_the_book(configured_client: TestClient) -> None:
    rid = _import_one(configured_client, make_epub(series=None))
    with configured_client.app.state.sessionmaker() as db:
        book_id = db.get(WebnovelImport, rid).book_id

    assert (
        configured_client.post(f"/webnovels/{rid}/delete", follow_redirects=False).status_code
        == 303
    )
    with configured_client.app.state.sessionmaker() as db:
        assert db.get(WebnovelImport, rid) is None
        assert db.get(Book, book_id) is not None


def test_link_existing_book_enables_updates(configured_client: TestClient) -> None:
    book_id = upload(configured_client, "local.epub", make_epub(title="Local", series=None)).json()[
        "id"
    ]
    fake = FakeClient(
        make_chapter_epub("Local", 4),
        {"job-fetch": _done(novel_id="nv9"), "job-latest": _done()},
    )
    _use(configured_client, fake)

    resp = configured_client.post(
        f"/books/{book_id}/link", data={"url": URL}, follow_redirects=False
    )
    assert resp.status_code == 303
    assert resp.headers["location"] == "/webnovels"

    with configured_client.app.state.sessionmaker() as db:
        rid = db.scalar(select(WebnovelImport.id).where(WebnovelImport.book_id == book_id))
    record = _advance_to_done(configured_client, rid)
    assert record.state == "ready"
    assert record.book_id == book_id
    assert record.novel_id == "nv9"
    # Linking reads only the source's chapter list, then lets fetch-latest download what
    # lncrawl doesn't have yet (and build the EPUB), instead of crawling the whole novel again.
    assert fake.submitted == [("fetch-details", URL), ("latest", "nv9")]
    page = configured_client.get(f"/books/{book_id}").text
    assert f"/webnovels/{rid}/refresh" in page


def test_link_rejects_an_already_linked_book(configured_client: TestClient) -> None:
    book_id = upload(configured_client, "local.epub", make_epub(series=None)).json()["id"]
    fake = FakeClient(make_epub(), {"job-fetch": _done(novel_id="nv1")})
    _use(configured_client, fake)
    first = configured_client.post(
        f"/books/{book_id}/link", data={"url": URL}, follow_redirects=False
    )
    assert first.status_code == 303
    second = configured_client.post(
        f"/books/{book_id}/link", data={"url": URL}, follow_redirects=False
    )
    assert second.status_code == 422
    assert "already linked" in second.text


def test_linking_a_book_twice_at_once(configured_client: TestClient) -> None:
    book_id = upload(configured_client, "local.epub", make_epub(series=None)).json()["id"]
    fake = FakeClient(make_epub(), {})
    _use(configured_client, fake)
    submit = fake.submit_fetch

    def submit_slowly(*args: object, **kwargs: object) -> str:
        fake.submit_fetch = submit  # type: ignore[method-assign]
        faster = configured_client.post(
            f"/books/{book_id}/link", data={"url": URL}, follow_redirects=False
        )
        assert faster.status_code == 303
        submit(*args, **kwargs)
        return "job-second"

    fake.submit_fetch = submit_slowly  # type: ignore[method-assign]
    slower = configured_client.post(
        f"/books/{book_id}/link", data={"url": URL}, follow_redirects=False
    )
    assert slower.status_code == 422 and "already linked" in slower.text
    assert fake.submitted[-1] == ("cancel", "job-second")


def test_relinking_after_a_failed_link_is_allowed(configured_client: TestClient) -> None:
    """A link that never worked (e.g. the crawl failed) must not leave the book stuck as
    "already linked"; the user can try again."""
    book_id = upload(configured_client, "local.epub", make_epub(series=None)).json()["id"]

    # First link: the crawl fails, leaving a failed import with no novel id.
    fake = FakeClient(make_epub(), {"job-fetch": _failed("the site refused")})
    _use(configured_client, fake)
    assert (
        configured_client.post(
            f"/books/{book_id}/link", data={"url": URL}, follow_redirects=False
        ).status_code
        == 303
    )
    with configured_client.app.state.sessionmaker() as db:
        rid = db.scalar(select(WebnovelImport.id).where(WebnovelImport.book_id == book_id))
    assert _advance_to_done(configured_client, rid).state == "failed"

    # Second link succeeds: the stale failed record is replaced, no "already linked" error.
    fake2 = FakeClient(
        make_chapter_epub("Local", 4),
        {"job-fetch": _done(novel_id="nv9"), "job-latest": _done()},
    )
    _use(configured_client, fake2)
    submit = fake2.submit_fetch

    def submit_while_others_write(*args, **kwargs):
        with configured_client.app.state.sessionmaker() as db:
            db.execute(update(WebnovelImport).values(message="written meanwhile"))
            db.commit()  # "database is locked" if linking holds the write lock by now
        return submit(*args, **kwargs)

    fake2.submit_fetch = submit_while_others_write
    resp = configured_client.post(
        f"/books/{book_id}/link", data={"url": URL}, follow_redirects=False
    )
    assert resp.status_code == 303
    with configured_client.app.state.sessionmaker() as db:
        rid2 = db.scalar(select(WebnovelImport.id).where(WebnovelImport.book_id == book_id))
    assert _advance_to_done(configured_client, rid2).novel_id == "nv9"


def test_link_empty_url_errors(configured_client: TestClient) -> None:
    book_id = upload(configured_client, "local.epub", make_epub(series=None)).json()["id"]
    resp = configured_client.post(
        f"/books/{book_id}/link", data={"url": ""}, follow_redirects=False
    )
    assert resp.status_code == 422
    assert "Enter a novel URL" in resp.text


def test_book_page_offers_link_when_configured(configured_client: TestClient) -> None:
    book_id = upload(configured_client, "local.epub", make_epub(series=None)).json()["id"]
    assert 'data-dialog-open="link-dialog"' in configured_client.get(f"/books/{book_id}").text


def test_book_page_shows_the_refresh_button(configured_client: TestClient) -> None:
    rid = _import_one(configured_client, make_epub(series=None))
    with configured_client.app.state.sessionmaker() as db:
        book_id = db.get(WebnovelImport, rid).book_id
    page = configured_client.get(f"/books/{book_id}").text
    assert f"/webnovels/{rid}/refresh" in page
    assert "Check for new chapters" in page


def _linked_book(
    client: TestClient, state: str, novel_id: str | None, title: str = "Serial"
) -> tuple[int, int]:
    book_id = upload(client, f"{title}.epub", make_epub(title=title)).json()["id"]
    with client.app.state.sessionmaker() as db:
        user = db.scalar(select(User))
        record = WebnovelImport(
            user_id=user.id, book_id=book_id, source_url=URL, state=state, novel_id=novel_id
        )
        db.add(record)
        db.commit()
        return book_id, record.id


def test_book_page_offers_try_again_for_a_failed_link(configured_client: TestClient) -> None:
    book_id, rid = _linked_book(configured_client, "failed", None)  # failed before a novel id
    page = configured_client.get(f"/books/{book_id}").text
    assert f"/webnovels/{rid}/retry" in page and "Try again" in page
    assert "Check for new chapters" not in page


def test_book_page_offers_cancel_while_running_and_refresh_when_ready(
    configured_client: TestClient,
) -> None:
    book_id, rid = _linked_book(configured_client, "running", None)
    page = configured_client.get(f"/books/{book_id}").text
    assert f"/webnovels/{rid}/cancel" in page and "Fetching" in page
    book_id, rid = _linked_book(configured_client, "ready", "nv1", "Other")
    assert f"/webnovels/{rid}/refresh" in configured_client.get(f"/books/{book_id}").text


def test_retry_from_the_book_page_returns_to_it(configured_client: TestClient) -> None:
    book_id, rid = _linked_book(configured_client, "failed", None)
    _use(configured_client, FakeClient(b"", {}))
    resp = configured_client.post(
        f"/webnovels/{rid}/retry", data={"next": f"/books/{book_id}"}, follow_redirects=False
    )
    assert resp.headers["location"] == f"/books/{book_id}"
    with configured_client.app.state.sessionmaker() as db:
        assert db.get(WebnovelImport, rid).state == "running"
    # Only book pages are accepted as a target.
    resp = configured_client.post(
        f"/webnovels/{rid}/cancel", data={"next": "https://evil.test/"}, follow_redirects=False
    )
    assert resp.headers["location"] == "/webnovels"


def test_log_separates_our_lines_from_the_servers_text() -> None:
    from bookshelf.templating import log_entries

    log = "07:29 Linking.\nscript.evaluate timed out\nsecond line\n2026-12-02 19:12 Trying again."
    assert log_entries(log) == [
        ("ours", "07:29", "Linking."),
        ("crawler", "", "script.evaluate timed out\nsecond line"),
        ("ours", "2026-12-02 19:12", "Trying again."),
    ]


def test_a_failed_crawl_logs_the_servers_error_apart_and_keeps_its_novel(
    configured_client: TestClient,
) -> None:
    failed = Job(
        status=JobStatus.FAILED,
        progress=100,
        done=True,
        error="challenge served with 403\nL9 Managed JavaScript challenge",
        novel_id="nv9",  # lncrawl had already created the novel
    )
    fake = FakeClient(make_epub(), {"job-fetch": failed})
    _use(configured_client, fake)
    app = configured_client.app
    with app.state.sessionmaker() as db:
        user = db.scalar(select(User))
        rid = app.state.webnovels.start(db, user, URL).id
    record = _advance_to_done(configured_client, rid)
    assert record.state == "failed" and record.novel_id == "nv9"
    assert "The web-novel server reported an error." in record.log
    page = configured_client.get("/webnovels").text
    assert "Web-novel server</span>" in page and "L9 Managed JavaScript challenge" in page
    assert "times in UTC" not in page

    # Trying again continues that novel instead of crawling it from the start.
    configured_client.post(f"/webnovels/{rid}/retry", follow_redirects=False)
    assert fake.submitted == [("fetch", URL), ("latest", "nv9")]


# --- answering before lncrawl does ----------------------------------------------------------


def test_the_buttons_answer_before_lncrawl_is_asked(configured_client: TestClient) -> None:
    """Queuing and canceling only touch the database; lncrawl hears of it in the background."""

    _, rid = _linked_book(configured_client, "ready", "nv1")
    fake = FakeClient(b"", {})
    _use(configured_client, fake)
    imports = configured_client.app.state.webnovels
    with configured_client.app.state.sessionmaker() as db:
        record = db.get(WebnovelImport, rid)
        imports.refresh(db, record, _not_now)
        assert (record.state, record.stage, record.job_id) == ("running", "update", None)
        imports.cancel(db, record, _not_now)
        imports.retry(db, record, _not_now)
        assert (record.state, record.job_id) == ("running", None)
    assert fake.submitted == []

    # Never sent (say, a restart): the next poll does it.
    configured_client.post(f"/webnovels/{rid}/status")
    assert fake.submitted == [("latest", "nv1")]


def test_a_queued_fetch_is_sent_again_only_if_lncrawl_was_not_reached(
    configured_client: TestClient,
) -> None:
    _, rid = _linked_book(configured_client, "ready", "nv1")
    fake = FakeClient(b"", {})
    _use(configured_client, fake)
    errors = [webnovels.WebnovelUnavailable("down"), webnovels.WebnovelError("No answer.")]

    def submit(novel_id: str) -> str:
        raise errors.pop(0)

    fake.submit_fetch_latest = submit  # type: ignore[method-assign]
    configured_client.post(f"/webnovels/{rid}/refresh", follow_redirects=False)
    with configured_client.app.state.sessionmaker() as db:
        assert db.get(WebnovelImport, rid).state == "running"
    configured_client.post(f"/webnovels/{rid}/status")
    with configured_client.app.state.sessionmaker() as db:
        record = db.get(WebnovelImport, rid)
        assert (record.state, record.message) == ("failed", "No answer.")


def test_canceling_while_the_fetch_is_being_sent(configured_client: TestClient) -> None:
    _, rid = _linked_book(configured_client, "ready", "nv1")
    fake = FakeClient(b"", {})
    _use(configured_client, fake)

    def submit(novel_id: str) -> str:
        with configured_client.app.state.sessionmaker() as db:
            imports = configured_client.app.state.webnovels
            imports.cancel(db, db.get(WebnovelImport, rid), _not_now)
        return "job-late"

    fake.submit_fetch_latest = submit  # type: ignore[method-assign]
    configured_client.post(f"/webnovels/{rid}/refresh", follow_redirects=False)
    assert fake.submitted == [("cancel", "job-late")]
    with configured_client.app.state.sessionmaker() as db:
        record = db.get(WebnovelImport, rid)
        assert (record.state, record.job_id) == ("canceled", None)


def test_the_book_page_follows_its_fetch(configured_client: TestClient) -> None:
    epub = make_chapter_epub("Serial", chapters=3)
    rid = _import_one(configured_client, epub)
    with configured_client.app.state.sessionmaker() as db:
        book_id = db.get(WebnovelImport, rid).book_id
    fake = FakeClient(epub, {"job-latest": _running(40)})
    _use(configured_client, fake)
    page = configured_client.post(f"/webnovels/{rid}/refresh", data={"next": f"/books/{book_id}"})
    assert "Fetching…" in page.text and f'hx-post="/webnovels/{rid}/status"' in page.text
    assert "Cancel fetch" not in page.text  # one button: Fetching… cancels

    status = f"/webnovels/{rid}/status"
    assert configured_client.post(status, data={"view": "book"}).status_code == 204
    fake.jobs["job-latest"] = _done()
    ended = configured_client.post(status, data={"view": "book"})
    assert "Check for new chapters" in ended.text and "hx-post" not in ended.text
    assert json.loads(ended.headers["HX-Trigger"]) == {
        "toast": {"message": "No new chapters (3 chapters).", "error": False}
    }


def test_a_disk_error_fails_the_import_instead_of_downloading_for_ever(
    configured_client: TestClient,
) -> None:
    downloads: list[Path] = []

    class FullDisk(FakeClient):
        def download_epub(self, artifact: Artifact, dest: Path) -> None:
            downloads.append(dest)
            raise OSError(errno.ENOSPC, "No space left on device")

    jobs = {"job-fetch": _done(novel_id="nv1"), "job-render": _done()}
    _use(configured_client, FullDisk(make_epub(), jobs))
    configured_client.post("/webnovels", data={"url": URL})
    with configured_client.app.state.sessionmaker() as db:
        rid = db.scalar(select(WebnovelImport.id))
    for _ in range(4):
        assert configured_client.post(f"/webnovels/{rid}/status").status_code == 200
    with configured_client.app.state.sessionmaker() as db:
        record = db.get(WebnovelImport, rid)
        assert record.state == "failed" and "No space left on device" in record.message
    assert len(downloads) == 1


def test_a_refresh_that_cannot_be_saved_fails(
    configured_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    rid = _import_one(configured_client, make_chapter_epub("Serial", chapters=3))
    app = configured_client.app

    def full_disk(*args, **kwargs):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(app.state.storage, "replace_book_file", full_disk)
    fake = FakeClient(make_chapter_epub("Serial", chapters=6), {"job-latest": _done()})
    _use(configured_client, fake)
    with app.state.sessionmaker() as db:
        app.state.webnovels.refresh(db, db.get(WebnovelImport, rid), _not_now)
    record = _advance_to_done(configured_client, rid)
    assert record.state == "failed" and "No space left on device" in record.message


def test_a_long_server_error_keeps_the_end_of_the_log() -> None:
    record = WebnovelImport(log="")
    traceback = "".join(f"frame {i}: {'x' * 100}\n" for i in range(80)) + "TimeoutError: cause"
    webnovels._log(record, "The web-novel server reported an error.", detail=traceback)
    webnovels._log(record, "Trying again.")
    lines = record.log.splitlines()
    assert len(record.log) <= 6000
    assert lines[-2] == "TimeoutError: cause" and lines[-1].endswith("Trying again.")
    assert re.fullmatch(r"frame \d+: x{100}", lines[0])  # not cut in half
