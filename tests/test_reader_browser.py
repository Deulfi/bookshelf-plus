"""The browser reader in a real Chrome: what it needs from foliate-js, seen from the page.

Run these after changing js/reader/ or updating js/foliate/. They are skipped without Chrome;
CHROME_PATH names one that isn't installed in the usual place."""

from __future__ import annotations

import dataclasses
import io
import os
import struct
import threading
import time
import zipfile
from collections.abc import Callable, Iterator

import httpx
import pytest
import uvicorn
from PIL import Image
from playwright.sync_api import Browser, Error, Page, expect, sync_playwright

from bookshelf.config import Settings
from bookshelf.main import create_app
from tests.conftest import make_chapter_epub, make_epub3, upload

LINES = 60  # per chapter: a few screens
SEPIA, DARK = (0xF4, 0xEC, 0xD8), (0x15, 0x15, 0x13)  # backgrounds in reader/defaults/themes.json
COLOURS = [(200, 40, 40), (40, 160, 40), (40, 40, 200)]  # the pages of the comic

# The headings and paragraphs on screen, in reading order, and where each starts.
ON_SCREEN = """() => document.getElementById('view').renderer.getContents().flatMap(({ doc }) => {
    const frame = doc.defaultView.frameElement
    const place = frame.getBoundingClientRect()
    const scale = place.width / frame.offsetWidth
    return [...doc.querySelectorAll('h1, h2, p')].map(el => {
        const box = el.getBoundingClientRect()
        const [left, x] = [box.left, box.left + box.width / 2].map(x => place.left + scale * x)
        const y = place.top + scale * (box.top + box.height / 2)
        return x > 0 && x < innerWidth && y > 0 && y < innerHeight && [el.textContent, left]
    }).filter(Boolean)
})"""
MARKS = """() => document.getElementById('view').renderer.getContents()
    .reduce((sum, { overlayer }) => sum + overlayer.element.querySelectorAll('g').length, 0)"""


@pytest.fixture(scope="module")
def chrome() -> Iterator[Browser]:
    path = os.environ.get("CHROME_PATH")
    with sync_playwright() as playwright:
        try:
            browser = playwright.chromium.launch(
                executable_path=path, channel=None if path else "chrome"
            )
        except Error:
            if os.environ.get("CI"):
                raise
            pytest.skip("no Chrome found, CHROME_PATH can name one")
        yield browser
        browser.close()


@pytest.fixture
def site(settings: Settings) -> Iterator[httpx.Client]:
    """Bookshelf on a port of its own, without a login."""
    app = create_app(dataclasses.replace(settings, auth="none"))
    # without a limit, stopping can wait forever for a connection that is gone
    config = uvicorn.Config(app, port=0, log_level="warning", timeout_graceful_shutdown=1)
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run)
    thread.start()
    while not server.started and thread.is_alive():
        time.sleep(0.01)
    port = server.servers[0].sockets[0].getsockname()[1]
    with httpx.Client(base_url=f"http://127.0.0.1:{port}") as client:
        yield client
    server.should_exit = True
    thread.join()


@pytest.fixture
def page(chrome: Browser, site: httpx.Client) -> Iterator[Page]:
    page = chrome.new_page(
        base_url=str(site.base_url),
        viewport={"width": 1000, "height": 700},
        color_scheme="light",
        has_touch=True,
        service_workers="block",  # with one, Chrome now and then drops what a closing page sends
    )
    page.set_default_timeout(10_000)
    errors: list[Error] = []
    page.on("pageerror", errors.append)
    yield page
    page.close()
    assert not errors


def add_book(site: httpx.Client, filename: str, data: bytes) -> int:
    return upload(site, filename, data).json()["id"]


def open_book(page: Page, book_id: int) -> None:
    page.goto(f"/read/{book_id}")
    expect(page.locator("#reader-status")).to_be_hidden()
    page.mouse.move(500, 350)


def leave(page: Page, site: httpx.Client, book_id: int) -> dict:
    """Close the book, and return the place the server got from that."""
    url = f"/api/books/{book_id}/position"
    before = site.get(url).json()
    page.goto("/")
    eventually(lambda: site.get(url).json() != before, True)
    return site.get(url).json()


def on_screen(page: Page) -> list[str]:
    return [text for text, _ in page.evaluate(ON_SCREEN)]


def first_line(page: Page) -> str | None:
    return next(iter(on_screen(page)), None)


def text_starts_at(page: Page) -> float:
    return page.evaluate(ON_SCREEN)[0][1]


def counter(page: Page) -> str:
    return page.locator("[data-element=page-counter]").inner_text()


def pixel(page: Page, x: int, y: int) -> tuple[int, ...]:
    return Image.open(io.BytesIO(page.screenshot())).convert("RGB").getpixel((x, y))


def eventually(read: Callable[[], object], wanted: object) -> None:
    """Wait until the page shows what is wanted, or fail with what it shows instead."""
    deadline = time.monotonic() + 5
    while (seen := read()) != wanted and time.monotonic() < deadline:
        time.sleep(0.05)
    assert seen == wanted


def turn(page: Page, key: str = "PageDown") -> None:
    """The reader ignores a turn right after another, so press the key until the page turns."""
    before = on_screen(page)
    deadline = time.monotonic() + 5
    while on_screen(page) == before and time.monotonic() < deadline:
        page.keyboard.press(key)
        page.wait_for_timeout(50)


def drag(page: Page, dx: int = 0, dy: int = 0) -> Callable[[], None]:
    """Move a finger from the middle of the page. Call the result to lift it."""
    session = page.context.new_cdp_session(page)

    def touch(kind: str, *points: dict[str, float]) -> None:
        session.send("Input.dispatchTouchEvent", {"type": kind, "touchPoints": points})
        page.wait_for_timeout(16)

    touch("touchStart", {"x": 500, "y": 350})
    for step in range(1, 11):
        touch("touchMove", {"x": 500 + dx * step / 10, "y": 350 + dy * step / 10})
    return lambda: touch("touchEnd")


def changed(epub: bytes, name: str, old: str, new: str) -> bytes:
    """The EPUB with other text in one of its files."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(epub)) as before, zipfile.ZipFile(buffer, "w") as after:
        for item in before.namelist():
            data = before.read(item)
            after.writestr(item, data.replace(old.encode(), new.encode()) if item == name else data)
    return buffer.getvalue()


def make_comic() -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for number, colour in enumerate(COLOURS, start=1):
            image = io.BytesIO()
            Image.new("RGB", (400, 600), colour).save(image, "PNG")
            archive.writestr(f"{number}.png", image.getvalue())
    return buffer.getvalue()


def make_picture_book() -> bytes:
    """An EPUB with pages of a fixed size."""
    landmarks = '<nav epub:type="landmarks">'  # foliate wants each of these links to have a type
    return changed(make_epub3(fixed=True), "OEBPS/nav.xhtml", landmarks, "<nav>")


def make_fb2() -> bytes:
    sections = "".join(
        f"<section><title><p>Chapter {c}</p></title><p>Text {c}</p></section>" for c in (1, 2)
    )
    return (
        '<FictionBook xmlns="http://www.gribuser.ru/xml/fictionbook/2.0">'
        f"<description><title-info/></description><body>{sections}</body></FictionBook>"
    ).encode()


def make_mobi() -> bytes:
    """A Kindle file of the old kind (MOBI 6), its text not compressed."""
    text = b"<html><body><h1>Chapter 1</h1><mbp:pagebreak/><h1>Chapter 2</h1></body></html>"
    head = bytearray(b"\xff" * 248)
    struct.pack_into(">HHIHHHH", head, 0, 1, 0, len(text), 1, 4096, 0, 0)
    struct.pack_into(">4sIIIII", head, 16, b"MOBI", 232, 2, 65001, 1, 6)
    for offset in (84, 88, 92, 112, 116, 128, 240):  # no title, language, Huffman codes, EXTH
        struct.pack_into(">I", head, offset, 0)
    struct.pack_into(">I", head, 108, 2)  # the first picture would come after the text
    start = 78 + 2 * 8
    index = struct.pack(">IIII", start, 0, start + len(head), 1)
    return struct.pack(">32s28x4s4s8xH", b"a", b"BOOK", b"MOBI", 2) + index + head + text


# ---------- reading ----------


@pytest.mark.parametrize("columns", [1, 2])
def test_pages_show_every_line_once(site: httpx.Client, page: Page, columns: int) -> None:
    site.put("/api/reader/prefs", json={"flow": "paginated", "columns": columns})
    open_book(page, add_book(site, "a.epub", make_chapter_epub(chapters=2, lines=LINES)))
    pages = int(counter(page).split(" / ")[1])
    lines = []
    for number in range(1, pages + 1):
        eventually(lambda n=number: counter(page), f"Page {number} / {pages}")
        lines += on_screen(page)
        turn(page)
    assert lines == ["Chapter 1", *(f"Chapter 1, line {n}." for n in range(LINES))]
    eventually(lambda: first_line(page), "Chapter 2")
    turn(page, "PageUp")
    eventually(lambda: counter(page), f"Page {pages} / {pages}")
    assert on_screen(page)[-1] == f"Chapter 1, line {LINES - 1}."


def test_every_chapter_starts_on_a_new_page(site: httpx.Client, page: Page) -> None:
    """Also when the one before it ends in the left column."""
    site.put("/api/reader/prefs", json={"flow": "paginated", "columns": 2})
    open_book(page, add_book(site, "a.epub", make_chapter_epub(chapters=3, lines=5)))
    pages = [[f"Chapter {c}", *(f"Chapter {c}, line {n}." for n in range(5))] for c in (1, 2, 3)]
    for key, chapters in [("PageDown", pages), ("PageUp", pages[::-1])]:
        for number, lines in enumerate(chapters):
            if number:
                turn(page, key)
            eventually(lambda: on_screen(page), lines)
            assert text_starts_at(page) == pytest.approx(60, abs=1)  # the side margin is 6%


def test_vertical_pages_have_one_row_of_lines(site: httpx.Client, page: Page) -> None:
    page.set_viewport_size({"width": 400, "height": 780})
    site.put("/api/reader/prefs", json={"flow": "paginated"})
    style = "<style>html { writing-mode: vertical-rl }</style></head>"
    epub = changed(make_chapter_epub(lines=LINES), "OEBPS/ch1.xhtml", "</head>", style)
    open_book(page, add_book(site, "a.epub", epub))
    assert page.frames[-1].locator("p").first.bounding_box()["height"] > 600
    pages = int(counter(page).split(" / ")[1])
    lines = on_screen(page)
    for number in range(2, pages + 1):
        turn(page)
        eventually(lambda n=number: counter(page), f"Page {number} / {pages}")
        lines += on_screen(page)
    assert lines == ["Chapter 1", *(f"Chapter 1, line {n}." for n in range(LINES))]


def test_the_page_follows_the_finger(site: httpx.Client, page: Page) -> None:
    site.put("/api/reader/prefs", json={"flow": "paginated"})
    open_book(page, add_book(site, "a.epub", make_chapter_epub(chapters=2, lines=LINES)))
    first, left = on_screen(page), text_starts_at(page)
    lift = drag(page, dx=-200)
    assert text_starts_at(page) == pytest.approx(left - 200, abs=5)
    lift()
    eventually(lambda: counter(page).split(" / ")[0], "Page 2")
    assert on_screen(page)[0] not in first
    drag(page, dx=300)()
    eventually(lambda: on_screen(page), first)


def test_a_finger_scrolls_on_to_the_next_chapter(site: httpx.Client, page: Page) -> None:
    open_book(page, add_book(site, "a.epub", make_chapter_epub(chapters=2, lines=LINES)))
    page.keyboard.press("End")
    page.mouse.wheel(0, 100_000)
    expect(page.locator("#chapter-hint.is-active")).to_be_visible()
    page.wait_for_timeout(400)
    drag(page, dy=-100)()  # less than the distance in the settings
    page.wait_for_timeout(300)
    assert on_screen(page)[-1] == f"Chapter 1, line {LINES - 1}."
    drag(page, dy=-300)()
    eventually(lambda: first_line(page), "Chapter 2")


def test_scrolling_on_turns_the_chapter(site: httpx.Client, page: Page) -> None:
    open_book(page, add_book(site, "a.epub", make_chapter_epub(chapters=2, lines=LINES)))
    assert on_screen(page)[0] == "Chapter 1"
    last_line = f"Chapter 1, line {LINES - 1}."
    page.mouse.wheel(0, 100_000)
    eventually(lambda: on_screen(page)[-1:], [last_line])  # the chapter ends here
    expect(page.locator("#chapter-hint.is-active")).to_have_text("Scroll on for the next chapter")
    page.wait_for_timeout(400)
    page.mouse.wheel(0, 200)
    eventually(lambda: first_line(page), "Chapter 2")
    page.wait_for_timeout(800)
    page.mouse.wheel(0, -200)
    eventually(lambda: on_screen(page)[-1:], [last_line])


# ---------- the place in the book ----------


@pytest.mark.parametrize("flow", ["scrolled", "paginated"])
def test_the_place_is_kept(site: httpx.Client, page: Page, chrome: Browser, flow: str) -> None:
    """It comes from KOReader and goes back to the server as an XPointer; this browser keeps
    its own. A window of another size shows the same text."""
    site.put("/api/reader/prefs", json={"flow": flow, "columns": 1})
    book = add_book(site, "a.epub", make_chapter_epub(chapters=3, lines=LINES))
    place = {"progress": "/body/DocFragment[2]/body/p[21]", "fraction": 0.4, "device": "KOReader"}
    site.put(f"/api/books/{book}/position", json=place)
    open_book(page, book)
    assert "Chapter 2, line 20." in on_screen(page)

    page.keyboard.press("PageDown")
    eventually(lambda: "Chapter 2, line 20." in on_screen(page), False)
    page.wait_for_timeout(400)  # the place is known once the page rests
    line = on_screen(page)[1]
    page.set_viewport_size({"width": 700, "height": 1000})
    page.wait_for_timeout(600)
    assert line in on_screen(page)

    lines = on_screen(page)
    place = leave(page, site, book)["progress"]
    number = int(place.removeprefix("/body/DocFragment[2]/body/p[").removesuffix("]"))
    line = f"Chapter 2, line {number - 1}."
    assert line in lines[:3]
    open_book(page, book)
    assert on_screen(page) == lines
    other = chrome.new_page(base_url=str(site.base_url))
    open_book(other, book)
    assert line in on_screen(other)
    other.close()


def test_a_place_counts_elements_as_koreader_does(site: httpx.Client, page: Page) -> None:
    """A page that was read as HTML, not as XHTML, would have a <tbody> here."""
    rows = "".join(f"<tr><td>Row {n}</td></tr>" for n in range(LINES))
    table = f"</h1><table>{rows}</table>"
    epub = changed(make_chapter_epub(), "OEBPS/ch1.xhtml", "</h1>", table)
    book = add_book(site, "a.epub", epub)
    open_book(page, book)
    page.mouse.wheel(0, 500)
    page.wait_for_timeout(600)
    assert leave(page, site, book)["progress"].startswith("/body/DocFragment[1]/body/table/tr[")


def test_the_place_survives_another_reading_mode(site: httpx.Client, page: Page) -> None:
    layout = {"top": ["settings"], "autohide": {"enabled": False}}
    site.post("/settings/reader/layout", json={"layout": layout})
    site.put("/api/reader/prefs", json={"flow": "paginated"})
    open_book(page, add_book(site, "a.epub", make_chapter_epub(chapters=3, lines=LINES)))
    while "Chapter 2, line 0." not in on_screen(page):  # so that chapter 1 was open before
        turn(page)
    turn(page)
    eventually(lambda: "Chapter 2" in on_screen(page), False)
    page.wait_for_timeout(400)
    line = on_screen(page)[0]
    page.click("[aria-label='Reader settings']")
    for mode in ("Scroll", "Pages", "Scroll"):
        page.click(f"aside >> text='{mode}'")
        page.wait_for_timeout(600)
        assert line in on_screen(page)
        chapters = {text.split(",")[0] for text in on_screen(page)}
        assert chapters == {"Chapter 2"}


def test_the_sync_dialog_names_the_chapters(site: httpx.Client, page: Page) -> None:
    """Three chapters share a file here, and the place is the heading that holds the anchor."""
    epub = make_chapter_epub(chapters=6, lines=LINES, per_file=3)
    book = add_book(site, "a.epub", epub)
    open_book(page, book)
    page.goto("/")
    page.wait_for_timeout(1100)  # the times of places are whole seconds
    place = {"progress": "/body/DocFragment[2]/body/div/h2[2]", "fraction": 0.7, "device": "Kobo"}
    site.put(f"/api/books/{book}/position", json=place)
    page.goto(f"/read/{book}")
    expect(page.locator("[data-remote-where]")).to_have_text("Chapter 5 · 70.0%")
    expect(page.locator("[data-local-where]")).to_have_text("Chapter 1 · 0.0%")
    page.click("[data-remote-where]")
    eventually(lambda: on_screen(page)[:2], ["Chapter 4, line 59.", "Chapter\xa05"])


def test_a_chapter_starts_when_its_heading_is_on_screen(site: httpx.Client, page: Page) -> None:
    epub = make_chapter_epub(chapters=3, lines=LINES, per_file=3)
    open_book(page, add_book(site, "a.epub", epub))
    title = page.locator("#reader-status-top [data-element=chapter-title]")
    heading = page.frames[-1].locator("h2").nth(1).bounding_box()
    page.mouse.wheel(0, heading["y"] - 700 - 20)  # not far below the window
    page.wait_for_timeout(600)
    expect(title).to_have_text("Chapter 1")
    page.mouse.wheel(0, 150)
    expect(title).to_have_text("Chapter\xa02")


def test_contents_links_and_back(site: httpx.Client, page: Page) -> None:
    layout = {"top": ["toc", "go-back", "chapter-title"], "autohide": {"enabled": False}}
    site.post("/settings/reader/layout", json={"layout": layout})
    link = '<h1>Chapter 1</h1><p><a href="ch2.xhtml#there">A link</a></p>'
    epub = make_chapter_epub(chapters=3, lines=LINES)
    epub = changed(epub, "OEBPS/ch1.xhtml", "<h1>Chapter 1</h1>", link)
    epub = changed(epub, "OEBPS/ch2.xhtml", "<p>Chapter 2, line 30.", '<p id="there">There.')
    open_book(page, add_book(site, "a.epub", epub))

    page.click("[aria-label=Contents]")
    page.click(".toc >> text=Chapter 3")
    eventually(lambda: first_line(page), "Chapter 3")
    expect(page.locator("[data-element=chapter-title]")).to_have_text("Chapter 3")
    page.click("[aria-label='Go back']")
    eventually(lambda: first_line(page), "Chapter 1")
    page.frames[-1].click("text=A link")
    eventually(lambda: on_screen(page)[:2], ["Chapter 2, line 29.", "There."])
    page.click("[aria-label='Go back']")
    eventually(lambda: first_line(page), "Chapter 1")


def test_search_marks_what_it_finds(site: httpx.Client, page: Page) -> None:
    layout = {"top": ["search"], "autohide": {"enabled": False}}
    site.post("/settings/reader/layout", json={"layout": layout})
    open_book(page, add_book(site, "a.epub", make_chapter_epub(chapters=3, lines=LINES)))
    page.click("[aria-label=Search]")
    page.fill(".search-form input[type=text]", "line 40.")
    page.keyboard.press("Enter")
    expect(page.locator(".search-status")).to_have_text("3 matches")
    for chapter in (1, 2, 3):
        if chapter > 1:
            page.click(".search-nav >> text=Next")
        # a third down the screen, with the text around it
        eventually(lambda c=chapter: on_screen(page)[4:8].count(f"Chapter {c}, line 40."), 1)
        eventually(lambda: page.evaluate(MARKS), 1)
    page.click("aside[data-panel=search] [data-close]")
    eventually(lambda: page.evaluate(MARKS), 0)


# ---------- the page ----------


@pytest.mark.parametrize("flow", ["scrolled", "paginated"])
def test_the_theme_fills_the_page(site: httpx.Client, page: Page, flow: str) -> None:
    layout = {"top": ["theme-toggle"], "bottom": [], "autohide": {"enabled": False}}
    site.post("/settings/reader/layout", json={"layout": layout})
    site.put("/api/reader/prefs", json={"flow": flow, "theme": "sepia"})
    open_book(page, add_book(site, "a.epub", make_chapter_epub(lines=LINES)))

    def around_the_text() -> set[tuple[int, ...]]:
        return {pixel(page, x, y) for x, y in [(4, 350), (995, 350), (500, 350), (500, 665)]}

    eventually(around_the_text, {SEPIA})
    page.click("[aria-label='Light or dark theme']")
    eventually(around_the_text, {DARK})


@pytest.mark.parametrize(("flow", "height"), [("scrolled", 1600), ("paginated", 508)])
def test_high_pictures(site: httpx.Client, page: Page, flow: str, height: int) -> None:
    """They keep their size in scroll mode, and leave room for a caption on a page."""
    site.put("/api/reader/prefs", json={"flow": flow, "columns": 1})
    picture = '<svg xmlns="http://www.w3.org/2000/svg" width="400" height="1600"/><p>Caption</p>'
    epub = changed(make_chapter_epub(lines=0), "OEBPS/ch1.xhtml", "<h1>Chapter 1</h1>", picture)
    open_book(page, add_book(site, "a.epub", epub))
    assert page.frames[-1].locator("svg").bounding_box()["height"] == pytest.approx(height, abs=1)
    assert on_screen(page) == (["Caption"] if flow == "paginated" else [])


def test_a_heading_as_wide_as_the_window(site: httpx.Client, page: Page) -> None:
    """In page mode the frame is as wide as all pages together: 100vw must not mean that."""
    site.put("/api/reader/prefs", json={"flow": "paginated"})
    item = '<manifest><item id="css" href="style.css" media-type="text/css"/>'
    epub = changed(make_chapter_epub(lines=LINES), "OEBPS/content.opf", "<manifest>", item)
    link = '<link rel="stylesheet" href="style.css"/></head>'
    buffer = io.BytesIO(changed(epub, "OEBPS/ch1.xhtml", "</head>", link))
    with zipfile.ZipFile(buffer, "a") as archive:
        archive.writestr("OEBPS/style.css", "h1 { width: 100vw; text-align: center }")
    open_book(page, add_book(site, "a.epub", buffer.getvalue()))
    assert first_line(page) == "Chapter 1"


def test_books_run_no_scripts(site: httpx.Client, page: Page) -> None:
    attack = '<script>top.ran = 1</script><img src="x" onerror="top.ran = 2" alt=""/><h1>'
    epub = changed(make_chapter_epub(lines=1), "OEBPS/ch1.xhtml", "<h1>", attack)
    open_book(page, add_book(site, "a.epub", epub))
    eventually(lambda: on_screen(page), ["Chapter 1", "Chapter 1, line 0."])
    page.wait_for_timeout(200)
    assert page.evaluate("top.ran") is None
    # the reader's own policy in the page, in case the one of the server doesn't reach it
    policy = page.frames[-1].locator("meta[http-equiv=Content-Security-Policy]")
    assert "script-src 'none'" in policy.get_attribute("content")


# ---------- other formats ----------


def test_a_comic_has_pages(site: httpx.Client, page: Page) -> None:
    page.set_viewport_size({"width": 500, "height": 800})
    open_book(page, add_book(site, "a.cbz", make_comic()))
    for number, colour in enumerate(COLOURS, start=1):
        eventually(lambda: (counter(page), pixel(page, 250, 400)), (f"Page {number} / 3", colour))
        page.keyboard.press("PageDown")


def test_two_pages_of_a_comic_count_as_the_second(site: httpx.Client, page: Page) -> None:
    book = add_book(site, "a.cbz", make_comic())
    open_book(page, book)
    eventually(lambda: (counter(page), pixel(page, 750, 350)), ("Page 1 / 3", COLOURS[0]))
    page.keyboard.press("PageDown")
    eventually(lambda: counter(page), "Page 3 / 3")
    assert [pixel(page, x, 350) for x in (250, 750)] == COLOURS[1:]
    assert leave(page, site, book)["percentage"] == 1


@pytest.mark.parametrize(
    ("filename", "data"),
    [("a.fb2", make_fb2()), ("a.mobi", make_mobi()), ("a.epub", make_picture_book())],
    ids=["fb2", "mobi", "fixed"],
)
def test_other_books_open(site: httpx.Client, page: Page, filename: str, data: bytes) -> None:
    page.set_viewport_size({"width": 500, "height": 800})
    site.put("/api/reader/prefs", json={"flow": "paginated"})
    open_book(page, add_book(site, filename, data))
    for chapter in ("Chapter 1", "Chapter 2"):
        eventually(lambda: first_line(page), chapter)
        page.keyboard.press("PageDown")


def test_connecting_to_the_library_skips_the_service_worker(
    site: httpx.Client, chrome: Browser
) -> None:
    """Only a page load of its own makes the browser say why it can't reach the server."""
    page = chrome.new_page(base_url=str(site.base_url))
    page.goto("/offline")
    page.wait_for_function("navigator.serviceWorker.controller")
    assert page.goto("/offline").from_service_worker
    with page.expect_navigation() as navigation:
        page.get_by_role("link", name="Connect to library").click()
    page.close()
    assert navigation.value.ok
    assert not navigation.value.from_service_worker
