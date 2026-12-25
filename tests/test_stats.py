"""Reading statistics parsed from KOReader's statistics database."""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from fastapi.testclient import TestClient
from sqlalchemy import func, select

from bookshelf.models import Book, ReadingSession, User, WebReadingTime
from bookshelf.security import md5_hex
from bookshelf.services import koreader_stats
from bookshelf.services.reading_log import MAX_SECONDS, SESSION_GAP, add_time
from bookshelf.services.reading_stats import CalendarDay, book_stats, build_calendar, load_stats

from .conftest import ADMIN, make_epub, upload
from .koreader_stats import make_statistics_db

BERLIN = ZoneInfo("Europe/Berlin")


def ts(year: int, month: int, day: int, hour: int = 12, minute: int = 0) -> int:
    return int(datetime(year, month, day, hour, minute, tzinfo=UTC).timestamp())


def _statistics_file(client: TestClient, user_id: int) -> Path:
    path = koreader_stats.path_for(client.app.state.storage, user_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def _load(client: TestClient, user_id: int, tz: ZoneInfo, today: date | None = None):
    with client.app.state.sessionmaker() as db:
        return load_stats(db, client.app.state.storage, user_id, tz, today)


def test_load_stats_totals_streak_and_timezone(client: TestClient) -> None:
    path = _statistics_file(client, 1)
    make_statistics_db(
        path,
        [
            {
                "title": "Dracula",
                "authors": "Bram Stoker",
                "md5": "a" * 32,
                "pages": 400,
                "reads": [
                    (ts(2026, 10, 12, 8), 1, 600),
                    (ts(2026, 10, 11, 8), 2, 1200),
                    (ts(2026, 10, 10, 8), 3, 300),
                    # 23:30 UTC on Oct 8 is already Oct 9 in Berlin.
                    (ts(2026, 10, 8, 23, 30), 4, 60),
                    (ts(2025, 12, 31, 8), 5, 120),
                ],
            }
        ],
    )
    stats = _load(client, 1, BERLIN, today=date(2026, 10, 12))
    assert stats is not None
    assert stats.total_seconds == 600 + 1200 + 300 + 60 + 120
    assert stats.year_seconds == 600 + 1200 + 300 + 60
    assert stats.week_seconds == 600  # the week starts on Monday, Oct 12
    assert stats.pages_read == 5
    assert stats.days_read == 5
    assert stats.streak_days == 4  # Oct 9–12 in Berlin time
    assert stats.books[0].title == "Dracula"
    assert stats.books[0].seconds_left(0.5) == round(2280 / 5 * 200)

    days = {d.day: d.seconds for week in stats.calendar for d in week.days if d}
    assert days[date(2026, 10, 9)] == 60


def test_streak_continues_from_yesterday(client: TestClient) -> None:
    path = _statistics_file(client, 1)
    make_statistics_db(
        path,
        [{"title": "X", "reads": [(ts(2026, 10, 11), 1, 60), (ts(2026, 10, 10), 2, 60)]}],
    )
    assert _load(client, 1, ZoneInfo("UTC"), today=date(2026, 10, 12)).streak_days == 2


def test_calendar_shape_and_levels() -> None:
    today = date(2026, 10, 14)  # a Wednesday
    calendar = build_calendar({today: 45 * 60}, today, weeks=4)
    assert len(calendar) == 4
    assert all(len(week.days) == 7 for week in calendar)
    assert calendar[0].days[0].day.weekday() == 0
    last_week = calendar[-1].days
    assert last_week[2].day == today and last_week[2].level == 3
    assert last_week[3] is None  # Thursday is in the future
    assert [CalendarDay(today, s).level for s in (0, 60, 20 * 60, 40 * 60, 90 * 60)] == [
        0,
        1,
        2,
        3,
        4,
    ]


def test_corrupt_file_is_ignored(client: TestClient) -> None:
    path = _statistics_file(client, 1)
    path.write_bytes(b"this is not a database")
    assert _load(client, 1, ZoneInfo("UTC")) is None


def test_impossible_times_are_left_out(tmp_path: Path) -> None:
    path, md5, start = tmp_path / "statistics.sqlite3", "e" * 32, ts(2026, 6, 1)
    reads = [
        (start, 1, 60),
        (start * 1000, 2, 60),
        (-5_000_000, 3, 60),
        ("soon", 4, 60),
        (start + 60, 5, 10**15),
    ]
    make_statistics_db(path, [{"title": "Emma", "md5": md5, "pages": 9, "reads": reads}])
    overall = koreader_stats.overall(path, BERLIN)
    assert overall.days == ((date(2026, 6, 1), 60),)
    assert overall.pages_read == 1
    assert overall.books == (koreader_stats.book(path, md5),)
    assert overall.books[0].last_read == datetime(2026, 6, 1, 12, 1)
    assert [sitting.started for sitting in koreader_stats.sittings(path, md5)] == [start]


def test_stats_page_and_book_page(admin_client: TestClient, tmp_path: Path) -> None:
    empty = admin_client.get("/stats")
    assert empty.status_code == 200
    assert "No statistics yet" in empty.text
    assert "/webdav" in empty.text

    book_id = upload(admin_client, "a.epub", make_epub(title="Dracula")).json()["id"]
    page = admin_client.get(f"/books/{book_id}").text
    md5 = page.split('KOReader document ID</dt><dd class="mono">')[1][:32]

    now = int(datetime.now(UTC).timestamp())
    data = make_statistics_db(
        tmp_path / "statistics.sqlite3",
        [
            {
                "title": "Dracula",
                "authors": "Ada Lovelace",
                "md5": md5,
                "pages": 100,
                "reads": [(now - 7200 + i * 60, i, 60) for i in range(1, 41)],
            },
            {"title": "Not in library", "md5": "f" * 32, "pages": 10, "reads": [(now, 1, 30)]},
        ],
    )
    response = admin_client.put("/webdav/statistics.sqlite3", content=data, auth=ADMIN)
    assert response.status_code == 201
    admin_client.put(
        "/syncs/progress",
        headers={
            "x-auth-user": "admin",
            "x-auth-key": md5_hex(ADMIN[1]),
        },
        json={
            "document": md5,
            "progress": "x",
            "percentage": 0.4,
            "device": "Kobo",
            "device_id": "k",
        },
    )

    stats_page = admin_client.get("/stats").text
    assert "Total reading time" in stats_page
    assert "40 min" in stats_page
    assert f'href="/books/{book_id}"' in stats_page
    assert "Not in library" in stats_page

    book_page = admin_client.get(f"/books/{book_id}").text
    assert "40 min read" in book_page
    assert "about 1 h left" in book_page  # 60 s/page × 60 remaining pages


# --- Web reader time ---------------------------------------------------------------------------


def _admin_id(client: TestClient) -> int:
    with client.app.state.sessionmaker() as db:
        return db.scalar(select(User.id).where(User.username == ADMIN[0]))


def _put_position(client: TestClient, book_id: int, seconds: float) -> None:
    response = client.put(
        f"/api/books/{book_id}/position",
        json={"progress": "/body/DocFragment[1]/body/p[1]", "fraction": 0.1, "seconds": seconds},
    )
    assert response.status_code == 200


def test_web_time_is_recorded_per_hour_and_clamped(admin_client: TestClient) -> None:
    book_id = upload(admin_client, "a.epub", make_epub(title="Dracula")).json()["id"]
    _put_position(admin_client, book_id, 30)
    _put_position(admin_client, book_id, 45.4)
    _put_position(admin_client, book_id, -100)  # ignored
    _put_position(admin_client, book_id, 999_999)  # clamped to an hour
    with admin_client.app.state.sessionmaker() as db:
        rows = db.scalars(select(WebReadingTime)).all()
    assert len(rows) == 1
    assert rows[0].seconds == 30 + 45 + MAX_SECONDS
    assert rows[0].last_read > 0


def test_reports_at_the_same_moment_all_count(admin_client: TestClient) -> None:
    user_id = _admin_id(admin_client)

    def report(device_id: str) -> None:
        with admin_client.app.state.sessionmaker() as db:
            add_time(db, user_id, "d" * 32, 30, ts(2026, 7, 1), device_id=device_id)

    with ThreadPoolExecutor(4) as pool:
        list(pool.map(report, ["phone", "tablet"] * 20))
    with admin_client.app.state.sessionmaker() as db:
        assert db.scalar(select(func.sum(WebReadingTime.seconds))) == 40 * 30
        assert db.scalar(select(func.sum(ReadingSession.seconds))) == 40 * 30


def test_web_time_only(admin_client: TestClient) -> None:
    book_id = upload(admin_client, "a.epub", make_epub(title="Dracula")).json()["id"]
    _put_position(admin_client, book_id, 25 * 60)

    stats_page = admin_client.get("/stats").text
    assert "No statistics yet" not in stats_page
    assert "25 min" in stats_page
    assert f'href="/books/{book_id}"' in stats_page
    assert "0 pages" not in stats_page
    assert "1 day" in stats_page  # streak

    book_page = admin_client.get(f"/books/{book_id}").text
    assert "25 min read" in book_page
    assert " left" not in book_page.split("reading-time")[1][:200]  # no pages, no estimate

    # Another user sees none of it.
    assert _load(admin_client, 999, ZoneInfo("UTC")) is None


def test_web_time_merges_with_koreader(admin_client: TestClient) -> None:
    book_id = upload(admin_client, "a.epub", make_epub(title="Dracula")).json()["id"]
    page = admin_client.get(f"/books/{book_id}").text
    md5 = page.split('KOReader document ID</dt><dd class="mono">')[1][:32]
    now = int(datetime.now(UTC).timestamp())
    path = _statistics_file(admin_client, _admin_id(admin_client))
    make_statistics_db(
        path,
        [
            {
                "title": "Dracula",
                "md5": md5,
                "pages": 100,
                "reads": [(now - 7200 + i * 60, i, 60) for i in range(1, 11)],
            },
            {"title": "Other", "md5": "f" * 32, "pages": 10, "reads": [(now - 3600, 1, 300)]},
        ],
    )
    _put_position(admin_client, book_id, 20 * 60)

    with admin_client.app.state.sessionmaker() as db:
        storage = admin_client.app.state.storage
        stats = load_stats(db, storage, _admin_id(admin_client), ZoneInfo("UTC"))
        book = book_stats(db, storage, db.get(Book, book_id))
    assert stats.total_seconds == 10 * 60 + 300 + 20 * 60
    assert stats.pages_read == 11  # pages come from KOReader only
    assert [b.title for b in stats.books] == ["Dracula", "Other"]  # one row per book, newest first
    assert stats.books[0].seconds == 30 * 60
    assert stats.books[0].pages_read == 10
    assert book.seconds == 30 * 60
    assert book.seconds_left(0.5) == 60 * 50  # KOReader's 60 s/page, web time left out


def test_a_book_renamed_in_koreader_is_listed_once(admin_client: TestClient) -> None:
    """KOReader starts a second row for it, with the same md5."""
    book_id = upload(admin_client, "a.epub", make_epub(title="Dune")).json()["id"]
    user_id, state = _admin_id(admin_client), admin_client.app.state
    with state.sessionmaker() as db:
        md5 = db.get(Book, book_id).partial_md5
    now = int(datetime.now(UTC).timestamp())
    make_statistics_db(
        _statistics_file(admin_client, user_id),
        [
            {"title": "dune.epub", "md5": md5, "reads": [(now - 7200, 1, 60), (now - 7100, 2, 60)]},
            {"title": "Dune", "md5": md5, "reads": [(now - 3600, 2, 60), (now - 3500, 3, 60)]},
            # Rows without an md5 are different books.
            {"title": "Emma", "md5": "", "reads": [(now - 8000, 1, 60)]},
            {"title": "Persuasion", "md5": "", "reads": [(now - 9000, 1, 60)]},
        ],
    )
    _put_position(admin_client, book_id, 20 * 60)
    with state.sessionmaker() as db:
        listed = load_stats(db, state.storage, user_id, ZoneInfo("UTC")).books
        book = book_stats(db, state.storage, db.get(Book, book_id))
    assert [b.title for b in listed] == ["Dune", "Emma", "Persuasion"]
    assert listed[0].seconds == book.seconds == 24 * 60
    assert listed[0].pages_read == book.pages_read == 4


def test_removed_book_keeps_its_time_but_is_not_listed(admin_client: TestClient) -> None:
    kept = upload(admin_client, "a.epub", make_epub(title="Dracula")).json()["id"]
    removed = upload(admin_client, "b.epub", make_epub(title="Emma")).json()["id"]
    _put_position(admin_client, kept, 20 * 60)
    _put_position(admin_client, removed, 5 * 60)
    with admin_client.app.state.sessionmaker() as db:
        db.delete(db.get(Book, removed))
        db.commit()
    stats = _load(admin_client, _admin_id(admin_client), ZoneInfo("UTC"))
    assert [b.title for b in stats.books] == ["Dracula"]
    assert stats.total_seconds == 25 * 60


# --- Reading sessions --------------------------------------------------------------------------


def test_web_reader_sessions(admin_client: TestClient) -> None:
    from bookshelf.models import ReadingSession

    book_id = upload(admin_client, "a.epub", make_epub(title="Dracula")).json()["id"]
    page = admin_client.get(f"/books/{book_id}").text
    assert "Reading sessions" not in page
    md5 = page.split('KOReader document ID</dt><dd class="mono">')[1][:32]
    user_id = _admin_id(admin_client)
    t0 = 1_800_000_000
    with admin_client.app.state.sessionmaker() as db:
        add_time(db, user_id, md5, 60, t0, fraction=0.12, previous_fraction=0.10, device_id="a")
        add_time(
            db, user_id, md5, 60, t0 + 120, fraction=0.15, previous_fraction=0.12, device_id="a"
        )
        # a long pause, then another sitting; another browser has its own session
        add_time(db, user_id, md5, 30, t0 + 120 + SESSION_GAP + 1, fraction=0.2, device_id="a")
        add_time(
            db, user_id, md5, 45, t0 + 200, fraction=0.5, previous_fraction=0.15, device_id="b"
        )
        rows = db.scalars(select(ReadingSession).order_by(ReadingSession.id)).all()
    assert [(r.device_id, r.seconds, r.start_fraction, r.end_fraction) for r in rows] == [
        ("a", 120, 0.10, 0.15),
        ("a", 30, 0.2, 0.2),  # without an earlier position, the session starts where it ends
        ("b", 45, 0.15, 0.5),
    ]
    assert rows[0].started_at == t0 - 60 and rows[0].ended_at == t0 + 120

    page = admin_client.get(f"/books/{book_id}").text
    assert "Reading sessions" in page
    assert "10% → 15%" in page and "15% → 50%" in page
    assert "Per page" not in page  # fewer than the smallest page size


def test_reader_position_updates_create_a_session(admin_client: TestClient) -> None:
    book_id = upload(admin_client, "a.epub", make_epub(title="Dracula")).json()["id"]
    _put_position(admin_client, book_id, 0)  # position only: no session
    assert "Reading sessions" not in admin_client.get(f"/books/{book_id}").text
    _put_position(admin_client, book_id, 90)
    page = admin_client.get(f"/books/{book_id}").text
    assert "Reading sessions" in page and "Web reader" in page and "2 min" in page


def test_a_continued_session_takes_the_new_device_name(admin_client: TestClient) -> None:
    book_id = upload(admin_client, "a.epub", make_epub(title="Dracula")).json()["id"]
    for device in ("Web reader (Brave PWA, Android)", "My phone"):
        body = {"progress": "/body/DocFragment[1]/body/p[1]", "fraction": 0.1, "seconds": 60}
        response = admin_client.put(
            f"/api/books/{book_id}/position", json=body | {"device": device}
        )
        assert response.status_code == 200
    sessions = admin_client.get(f"/books/{book_id}/sessions").text
    assert sessions.count('class="session"') == 1
    assert "My phone" in sessions and "Brave" not in sessions


def test_koreader_sessions_and_paging(admin_client: TestClient, tmp_path: Path) -> None:
    book_id = upload(admin_client, "a.epub", make_epub(title="Dracula")).json()["id"]
    page = admin_client.get(f"/books/{book_id}").text
    md5 = page.split('KOReader document ID</dt><dd class="mono">')[1][:32]
    start = ts(2026, 10, 1, 8)
    reads = []
    for sitting in range(12):  # 12 sittings, a day apart, 3 pages of a minute each
        base = start + sitting * 86400
        reads += [(base + i * 60, sitting * 3 + i + 1, 60) for i in range(3)]
    data = make_statistics_db(
        tmp_path / "statistics.sqlite3",
        [{"title": "Dracula", "md5": md5, "pages": 100, "reads": reads}],
    )
    assert (
        admin_client.put("/webdav/statistics.sqlite3", content=data, auth=ADMIN).status_code == 201
    )

    page = admin_client.get(f"/books/{book_id}").text
    assert page.count('class="session"') == 5
    assert "Page 1 of 3" in page
    assert "pages 34–36 of 100" in page  # the newest sitting comes first
    assert "pages 1–3" not in page

    last = admin_client.get(f"/books/{book_id}/sessions?page=3").text
    assert last.count('class="session"') == 2
    assert "pages 1–3 of 100" in last
    # Past the end (after deleting the last page's only session) is the last page.
    assert "Page 3 of 3" in admin_client.get(f"/books/{book_id}?sessions_page=9").text

    # The page size is remembered; unknown ones are ignored.
    assert "Page 1 of 2" in admin_client.get(f"/books/{book_id}/sessions?per_page=10").text
    assert "Page 1 of 2" in admin_client.get(f"/books/{book_id}/sessions?per_page=7").text
    assert "Page 1 of 2" in admin_client.get(f"/books/{book_id}").text
    everything = admin_client.get(f"/books/{book_id}/sessions?per_page=100").text
    assert everything.count('class="session"') == 12
    assert "Page 1 of 1" in everything  # the selector stays, to go back

    admin_client.post("/admin/users", data={"username": "bob", "password": "bobpass1"})
    admin_client.post("/logout")
    admin_client.post("/login", data={"username": "bob", "password": "bobpass1"})
    assert admin_client.get(f"/books/{book_id}/sessions").status_code == 404


def test_session_resume_links(admin_client: TestClient, tmp_path: Path) -> None:
    book_id = upload(admin_client, "a.epub", make_epub(title="Dracula")).json()["id"]
    _put_position(admin_client, book_id, 90)  # web reader: ends at its XPointer, 10%
    page = admin_client.get(f"/books/{book_id}").text
    md5 = page.split('KOReader document ID</dt><dd class="mono">')[1][:32]
    link = (
        f'href="/read/{book_id}?at=%2Fbody%2FDocFragment%5B1%5D%2Fbody%2Fp%5B1%5D'
        f'&amp;fraction=0.100000"'
    )
    assert link in page
    assert "Delete this session" in page

    # KOReader: resume at the last page read / the page count KOReader had then
    reads = [(ts(2026, 10, 1, 8) + i * 60, page_no, 60) for i, page_no in enumerate((5, 6, 30))]
    data = make_statistics_db(
        tmp_path / "statistics.sqlite3",
        [{"title": "Dracula", "md5": md5, "pages": 120, "reads": reads}],
    )
    admin_client.put("/webdav/statistics.sqlite3", content=data, auth=ADMIN)
    page = admin_client.get(f"/books/{book_id}").text
    assert "pages 5–30 of 120" in page
    assert f'href="/read/{book_id}?fraction=0.250000"' in page
    assert page.count('session-delete"') == 1  # KOReader's sessions can't be deleted here

    # The reader opens there and gets the resume target in its bootstrap.
    def bootstrap(url: str) -> dict:
        html = admin_client.get(url).text
        return json.loads(
            html.split('id="reader-bootstrap"')[1].split(">", 1)[1].split("</script>")[0]
        )

    assert bootstrap(f"/read/{book_id}?fraction=0.25")["resume"] == {
        "progress": "",
        "percentage": 0.25,
    }
    assert "resume" not in bootstrap(f"/read/{book_id}")
    assert bootstrap(f"/read/{book_id}?fraction=7")["resume"]["percentage"] == 1.0


def test_delete_web_session_removes_its_time(admin_client: TestClient, client: TestClient) -> None:
    from bookshelf.models import ReadingSession

    book_id = upload(admin_client, "a.epub", make_epub(title="Dracula")).json()["id"]
    _put_position(admin_client, book_id, 25 * 60)
    assert "25 min" in admin_client.get("/stats").text
    with admin_client.app.state.sessionmaker() as db:
        session_id = db.scalar(select(ReadingSession.id))

    # Another user can't delete it, and a session of another book doesn't match this one.
    other = upload(admin_client, "b.epub", make_epub(title="Other")).json()["id"]
    response = admin_client.post(f"/books/{other}/sessions/{session_id}/delete")
    assert response.status_code == 404
    admin_client.post("/admin/users", data={"username": "bob", "password": "bobpass1"})
    client.post("/logout")
    client.post("/login", data={"username": "bob", "password": "bobpass1"})
    assert client.post(f"/books/{book_id}/sessions/{session_id}/delete").status_code == 404
    client.post("/logout")
    client.post("/login", data={"username": ADMIN[0], "password": ADMIN[1]})

    response = admin_client.post(
        f"/books/{book_id}/sessions/{session_id}/delete", follow_redirects=False
    )
    assert response.status_code == 303
    assert "Reading sessions" not in admin_client.get(f"/books/{book_id}").text
    assert "No statistics yet" in admin_client.get("/stats").text  # its time is gone too
    with admin_client.app.state.sessionmaker() as db:
        assert db.scalar(select(func.count()).select_from(WebReadingTime)) == 0


def test_sessions_show_the_chapters_they_started_and_ended_in(admin_client: TestClient) -> None:
    from .conftest import make_chapter_epub

    book_id = upload(admin_client, "c.epub", make_chapter_epub("Serial", chapters=5)).json()["id"]

    def put(chapter: int, fraction: float, seconds: float) -> None:
        response = admin_client.put(
            f"/api/books/{book_id}/position",
            json={
                "progress": f"/body/DocFragment[{chapter}]/body/p[3]",
                "fraction": fraction,
                "seconds": seconds,
            },
        )
        assert response.status_code == 200

    put(2, 0.30, 0)  # a position without time: the next session starts here
    put(4, 0.70, 120)
    page = admin_client.get(f"/books/{book_id}").text
    assert "Ch. 2 → 4" in page
    assert "30% → 70%" in page
    assert 'class="session-chapter muted" title="Chapter 4"' in page  # end chapter's title

    put(4, 0.72, 30)  # same sitting: still one row, starting chapter unchanged
    assert admin_client.get(f"/books/{book_id}").text.count('class="session"') == 1


def test_a_session_inside_one_chapter_names_just_that_chapter(admin_client: TestClient) -> None:
    from .conftest import make_chapter_epub

    book_id = upload(admin_client, "c.epub", make_chapter_epub("Serial", chapters=5)).json()["id"]
    for seconds in (0, 60):
        admin_client.put(
            f"/api/books/{book_id}/position",
            json={
                "progress": "/body/DocFragment[3]/body/p[1]",
                "fraction": 0.5,
                "seconds": seconds,
            },
        )
    page = admin_client.get(f"/books/{book_id}").text
    assert "Ch. 3 ·" in page and "→ 3" not in page


def test_sessions_without_a_position_use_the_fraction_for_chapters(
    admin_client: TestClient,
) -> None:
    from .conftest import make_chapter_epub

    book_id = upload(admin_client, "c.epub", make_chapter_epub("Serial", chapters=4)).json()["id"]
    page = admin_client.get(f"/books/{book_id}").text
    md5 = page.split('KOReader document ID</dt><dd class="mono">')[1][:32]
    with admin_client.app.state.sessionmaker() as db:  # like sessions saved before positions
        add_time(db, _admin_id(admin_client), md5, 60, 1_800_000_000, fraction=0.9)
    page = admin_client.get(f"/books/{book_id}").text
    assert "Ch. 4 ·" in page
