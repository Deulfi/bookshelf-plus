"""Pages, JSON and feeds are gzip'd for clients that ask for it. Files go out untouched."""

from __future__ import annotations

import gzip
import json
from xml.etree import ElementTree

import pytest
from fastapi.testclient import TestClient

from bookshelf.config import Settings

from .conftest import ADMIN, make_epub, upload

GZIP = {"Accept-Encoding": "gzip"}
PLAIN = {"Accept-Encoding": "identity"}  # like KOReader, which asks for no compression
FILLER = b"<p>the same words over and over</p>\n" * 100  # compresses well


def fetch(client: TestClient, url: str, headers: dict[str, str], **kwargs):
    """The response, and its body as sent on the wire (not decompressed)."""
    with client.stream("GET", url, headers=headers, **kwargs) as response:
        return response, b"".join(response.iter_raw())


@pytest.mark.parametrize(
    "url, auth, parse",
    [
        ("/settings", None, lambda body: body.rstrip().endswith(b"</html>")),
        ("/settings/reader/defaults", None, json.loads),
        ("/opds/books", ADMIN, ElementTree.fromstring),
    ],
    ids=["html", "json", "opds"],
)
def test_compressed_only_when_asked(admin_client: TestClient, url, auth, parse) -> None:
    for n in range(3):
        upload(admin_client, f"{n}.epub", make_epub(title=f"Book {n}"))

    plain, body = fetch(admin_client, url, PLAIN, auth=auth)
    assert "content-encoding" not in plain.headers
    assert int(plain.headers["content-length"]) == len(body) > 1024

    response, sent = fetch(admin_client, url, GZIP, auth=auth)
    assert response.headers["content-encoding"] == "gzip"
    assert "Accept-Encoding" in response.headers["vary"]
    assert int(response.headers["content-length"]) == len(sent) < len(body) / 2
    assert parse(gzip.decompress(sent)) is not False


def test_files_go_out_as_they_are(admin_client: TestClient, settings: Settings) -> None:
    epub = upload(admin_client, "book.epub", make_epub()).json()["id"]
    # An HTML book has the media type of a page, a TXT book that of the WebDAV listing.
    html = upload(admin_client, "page.html", b"<html><body>" + FILLER).json()["id"]
    text = upload(admin_client, "notes.txt", FILLER).json()["id"]
    font = settings.data_dir / "reader" / "fonts" / "font.ttf"
    font.parent.mkdir(parents=True, exist_ok=True)
    font.write_bytes(FILLER)
    assert admin_client.put("/webdav/dump.sqlite3", content=FILLER, auth=ADMIN).status_code == 201

    for url, auth in [
        (f"/books/{epub}/file", None),
        (f"/opds/books/{epub}/file", ADMIN),
        (f"/books/{html}/file", None),
        (f"/books/{text}/file", None),
        (f"/books/{epub}/cover", None),
        (f"/opds/books/{epub}/cover", ADMIN),
        ("/reader/fonts/font.ttf", None),
        ("/webdav/dump.sqlite3", ADMIN),
    ]:
        plain, body = fetch(admin_client, url, PLAIN, auth=auth)
        response, sent = fetch(admin_client, url, GZIP, auth=auth)
        assert response.status_code == 200, url
        assert len(body) > 1024, url  # big enough to be compressed if it were a page
        assert sent == body, url
        assert response.headers == plain.headers, url
        assert int(response.headers["content-length"]) == len(body), url
        assert response.headers["etag"], url
        assert "content-encoding" not in response.headers, url
        assert "vary" not in response.headers, url


@pytest.mark.parametrize("filename", ["book.epub", "notes.txt"])
def test_range_requests_are_unchanged(admin_client: TestClient, filename: str) -> None:
    data = make_epub() if filename.endswith(".epub") else FILLER
    book_id = upload(admin_client, filename, data).json()["id"]

    response, sent = fetch(
        admin_client, f"/books/{book_id}/file", {**GZIP, "Range": "bytes=10-1999"}
    )
    assert response.status_code == 206
    assert sent == data[10:2000]
    assert response.headers["content-range"] == f"bytes 10-{9 + len(sent)}/{len(data)}"
    assert int(response.headers["content-length"]) == len(sent)
    assert "content-encoding" not in response.headers
