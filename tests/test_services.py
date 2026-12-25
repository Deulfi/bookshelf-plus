import base64
import hashlib
import io
import time
import zipfile
from pathlib import Path

import pytest
from PIL import Image
from pypdf import PdfWriter

from bookshelf.services.covers import save_cover
from bookshelf.services.hashing import filename_md5, partial_md5
from bookshelf.services.metadata import extract_metadata
from bookshelf.services.metadata.base import BookMetadata, from_filename, html_to_text

from .conftest import make_epub


def test_partial_md5_samples_koreader_offsets(tmp_path: Path) -> None:
    data = bytes(range(256)) * 20  # 5120 bytes
    path = tmp_path / "book.bin"
    path.write_bytes(data)
    # Offsets 0, 1024, 4096 are inside the file; 16384 is past the end.
    expected = hashlib.md5(data[0:1024] + data[1024:2048] + data[4096:5120]).hexdigest()
    assert partial_md5(path) == expected


def test_filename_md5_uses_basename() -> None:
    assert filename_md5("/mnt/onboard/Books/Emma.epub") == hashlib.md5(b"Emma.epub").hexdigest()


def test_from_filename() -> None:
    meta = from_filename("Jane Austen - Pride and Prejudice.epub")
    assert (meta.author, meta.title) == ("Jane Austen", "Pride and Prejudice")
    assert from_filename("some_book.pdf").title == "some book"


def test_html_to_text() -> None:
    assert html_to_text("<p>One &amp; two</p><p>Three<br>four</p>") == "One & two\n\nThree\n\nfour"
    assert html_to_text("< P class='a'>1 < 2</ p >and <b>3</b>") == "1 < 2\n\nand 3"


@pytest.mark.parametrize("text", ["<" * 100_000, "<p" * 50_000, "<" + " " * 50_000])
def test_a_broken_description_does_not_stall_the_import(text: str) -> None:
    started = time.perf_counter()
    html_to_text(text)
    assert time.perf_counter() - started < 1


def test_broken_epub_falls_back_to_filename(tmp_path: Path) -> None:
    path = tmp_path / "broken.epub"
    path.write_bytes(b"definitely not a zip")
    meta = extract_metadata(path, "epub", "Ursula K. Le Guin - The Dispossessed.epub")
    assert meta.title == "The Dispossessed"
    assert meta.author == "Ursula K. Le Guin"


def test_fb2_metadata(tmp_path: Path) -> None:
    path = tmp_path / "book.fb2"
    path.write_text(
        f"""<?xml version="1.0" encoding="utf-8"?>
<FictionBook xmlns="http://www.gribuser.ru/xml/fictionbook/2.0"
             xmlns:l="http://www.w3.org/1999/xlink">
  <description><title-info>
    <author><first-name>Arkady</first-name><last-name>Strugatsky</last-name></author>
    <author><nickname>Boris</nickname></author>
    <book-title>Пикник на обочине</book-title>
    <annotation><p>A  <emphasis>zone</emphasis></p><p>and a stalker.</p></annotation>
    <coverpage><image l:href="#cover.jpg"/></coverpage>
    <lang>ru</lang>
    <sequence name="Noon" number="2"/>
  </title-info></description>
  <binary id="map.jpg">{base64.b64encode(b"map").decode()}</binary>
  <binary id="cover.jpg">{base64.b64encode(b"cover").decode()}</binary>
</FictionBook>""",
        encoding="utf-8",
    )
    assert extract_metadata(path, "fb2", "x.fb2") == BookMetadata(
        title="Пикник на обочине",
        author="Arkady Strugatsky & Boris",
        series="Noon",
        series_index=2,
        description="A zone\n\nand a stalker.",
        language="ru",
        cover=b"cover",
    )


def test_pdf_metadata(tmp_path: Path) -> None:
    def read(title: str) -> tuple[str | None, str | None]:
        writer = PdfWriter()
        writer.add_blank_page(100, 100)
        writer.add_metadata({"/Title": title, "/Author": "Jane Austen"})
        writer.write(tmp_path / "book.pdf")
        meta = extract_metadata(tmp_path / "book.pdf", "pdf", "From the file name.pdf")
        return meta.title, meta.author

    assert read("Emma") == ("Emma", "Jane Austen")
    # What Word writes on its own is no title.
    assert read("Microsoft Word - emma2.doc") == ("From the file name", "Jane Austen")


def test_comic_metadata(tmp_path: Path) -> None:
    path = tmp_path / "comic.cbz"
    with zipfile.ZipFile(path, "w") as archive:
        for page in ("10.jpg", "2.jpg", "._1.jpg", "10²3.jpg"):
            archive.writestr(page, f"page {page}")
        archive.writestr(
            "ComicInfo.xml",
            "<ComicInfo><Series>Saga</Series><Number>3</Number><Writer>B. Vaughan</Writer>"
            "<Summary>Two\nsoldiers.</Summary><Publisher>Image</Publisher>"
            "<LanguageISO>en</LanguageISO></ComicInfo>",
        )
    assert extract_metadata(path, "cbz", "x.cbz") == BookMetadata(
        title="Saga #3",
        author="B. Vaughan",
        series="Saga",
        series_index=3,
        description="Two\nsoldiers.",
        language="en",
        publisher="Image",
        cover=b"page 2.jpg",
    )


def test_a_damaged_info_file_does_not_cost_a_comic_its_cover(tmp_path: Path) -> None:
    path = tmp_path / "comic.cbz"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("1.jpg", "first page")
        archive.writestr("ComicInfo.xml", "<ComicInfo><Title>Tom & Jerry</Title></ComicInfo>")
    metadata = extract_metadata(path, "cbz", "Tom and Jerry.cbz")
    assert (metadata.title, metadata.cover) == ("Tom and Jerry", b"first page")


def test_a_damaged_container_file_does_not_cost_the_title(tmp_path: Path) -> None:
    """It says where the title is, but the app can also find that place without it."""
    path = tmp_path / "book.epub"
    source = zipfile.ZipFile(io.BytesIO(make_epub(title="Emma")))
    with zipfile.ZipFile(path, "w") as archive:
        for name in source.namelist():
            damaged = name == "META-INF/container.xml"
            archive.writestr(name, b"<container>" if damaged else source.read(name))
    assert extract_metadata(path, "epub", path.name).title == "Emma"
    path.write_bytes(path.read_bytes().replace(b"<container>", b"<?ontainer>"))  # wrong checksum
    assert extract_metadata(path, "epub", path.name).title == "Emma"


def test_an_epub_that_names_its_cover_page_gets_the_picture(tmp_path: Path) -> None:
    path = tmp_path / "book.epub"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(
            "book.opf",
            """<package xmlns="http://www.idpf.org/2007/opf" version="2.0">
              <metadata><meta name="cover" content="page"/></metadata>
              <manifest>
                <item id="page" href="cover.xhtml" media-type="application/xhtml+xml"/>
                <item id="picture" href="cover.png" media-type="image/png"/>
              </manifest>
            </package>""",
        )
        archive.writestr("cover.xhtml", "<html/>")
        archive.writestr("cover.png", "picture")
    assert extract_metadata(path, "epub", path.name).cover == b"picture"


def test_a_damaged_cover_does_not_cost_the_title_and_author(tmp_path: Path) -> None:
    """One wrong byte in the picture: its checksum doesn't match, and zipfile refuses it."""
    epub = tmp_path / "scan 0001.epub"
    epub.write_bytes(make_epub(title="Emma", author="Jane Austen").replace(b"IDAT", b"IDAX"))
    metadata = extract_metadata(epub, "epub", epub.name)
    assert (metadata.title, metadata.author, metadata.cover) == ("Emma", "Jane Austen", None)

    comic = tmp_path / "scan 0002.cbz"
    with zipfile.ZipFile(comic, "w") as archive:
        archive.writestr("1.jpg", "first page")
        archive.writestr("ComicInfo.xml", "<ComicInfo><Title>Saga</Title></ComicInfo>")
    comic.write_bytes(comic.read_bytes().replace(b"first page", b"worst page"))
    metadata = extract_metadata(comic, "cbz", comic.name)
    assert (metadata.title, metadata.cover) == ("Saga", None)


@pytest.mark.parametrize(
    ("kind", "exif", "size"),
    [
        # Phones store a photo as the sensor saw it, with a note how to turn it (6: clockwise).
        (
            "JPEG",
            b"Exif\0\0II*\0\x08\0\0\0\x01\0\x12\x01\x03\0\x01\0\0\0\x06\0\0\0\0\0\0\0",
            (600, 800),
        ),
        ("WEBP", b"Exif\0\0II*\0", (600, 450)),  # an unreadable note is no reason to refuse it
    ],
)
def test_a_photo_as_cover_is_turned_upright(
    tmp_path: Path, kind: str, exif: bytes, size: tuple[int, int]
) -> None:
    photo = io.BytesIO()
    Image.new("RGB", (4000, 3000), "red").save(photo, kind, exif=exif)
    assert save_cover(photo.getvalue(), tmp_path / "1.jpg")
    with Image.open(tmp_path / "1.jpg") as cover:
        assert cover.size == size
