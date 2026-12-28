from __future__ import annotations

import logging
from io import BytesIO
from types import SimpleNamespace
from zipfile import ZipFile

import pytest

from hubhost import extractor as sax
from hubhost.image_extract import MIN_IMAGE_BYTES, ImageResult, parse_record


def test_pdf_extraction_reports_without_dumping_font_descriptors(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    fonts = [{"/Widths": [width] * 256} for width in (556, 667)]

    def read(_stream: BytesIO) -> SimpleNamespace:
        logger = logging.getLogger("pypdf._cmap")
        for font in fonts:
            logger.warning("fontTools is required for font dictionary %(ft)s", {"ft": font})
        return SimpleNamespace(pages=[SimpleNamespace(extract_text=lambda: "Release plan")])

    monkeypatch.setattr("pypdf.PdfReader", read)

    result = sax.extract(b"%PDF-1.4", name="plan.pdf", tools=sax.ExtractionTools())

    assert result.ok and "Release plan" in result.text
    assert "parser diagnostics" in caplog.text
    assert not ("font dictionary" in caplog.text or "/Widths" in caplog.text)


def test_word_review_comments_and_tracked_text_reach_the_extract() -> None:
    from docx import Document

    document = Document()
    section = document.add_paragraph()
    run = section.add_run("Review the map.")
    document.add_comment(run, "Confirm delivery dates", author="Reviewer")
    original, buffer = BytesIO(), BytesIO()
    document.save(original)
    revision = b'<w:ins w:author="Editor" w:id="1"><w:r><w:t>New deadline</w:t></w:r></w:ins>'
    with ZipFile(original) as source, ZipFile(buffer, "w") as package:
        for entry in source.namelist():
            content = source.read(entry)
            if entry == "word/document.xml":
                content = content.replace(b"</w:p>", revision + b"</w:p>", 1)
            package.writestr(entry, content)

    result = sax.extract(buffer.getvalue(), name="Map.docx", tools=sax.ExtractionTools())

    assert result.ok
    assert "Comment by Reviewer: Confirm delivery dates" in result.text
    assert "Insertion by Editor: New deadline" in result.text


def test_small_images_never_reach_the_reader() -> None:
    def read(_data: bytes, _suffix: str) -> ImageResult:
        pytest.fail("the image reader should not see icons")

    result = sax.extract(b"icon", name="icon.png", tools=sax.ExtractionTools(image_reader=read))
    assert result.reason == sax.REASON_IMAGE_TOO_SMALL


def test_supported_image_without_a_reader_is_deferred() -> None:
    result = sax.extract(b"x" * MIN_IMAGE_BYTES, name="chart.png", tools=sax.ExtractionTools())
    assert not result.ok
    assert result.reason == sax.REASON_IMAGE_DEFERRED


@pytest.mark.parametrize(
    ("name", "mime", "extension"),
    [
        ("photo.jpeg", "", ".jpg"),
        ("animation.gif", "", ".gif"),
        ("unknown", "image/webp", ".webp"),
        ("unknown", "image/png", ".png"),
        ("unknown", "image/jpeg", ".jpg"),
    ],
)
def test_image_routes_to_the_supplied_reader(name: str, mime: str, extension: str) -> None:
    payload = b"x" * MIN_IMAGE_BYTES

    def read(data: bytes, suffix: str) -> ImageResult:
        assert (data, suffix) == (payload, extension)
        record = parse_record(
            '{"kind":"chart","visible_text":"Seed count: 123.45",'
            '"summary":"Harvest rose.","uncertain":"The axis label is unreadable."}'
        )
        return ImageResult(record=record)

    result = sax.extract(payload, name=name, mimetype=mime, tools=sax.ExtractionTools(image_reader=read))
    assert result.ok
    assert result.extractor == "image-model/1"
    assert "Harvest rose." in result.text
    assert "Seed count: 123.45" in result.text
    assert "The axis label is unreadable." in result.text


def test_an_inline_picture_leaves_the_text_and_keeps_its_place() -> None:
    data = "iVBORw0KGgo" * 40
    page = f'<h1>Seed plan</h1><p><img alt="Bed map" src="data:image/png;base64,{data}"/></p><p>Order by May.</p>'
    result = sax.extract(page.encode(), name="plan.html", tools=sax.ExtractionTools())
    assert result.ok and "iVBOR" not in result.text
    assert "Bed map" in result.text and "Order by May." in result.text
    short = b"The prefix is data:image/png;base64,abc= in every case."
    kept = sax.extract(short, name="note.md", tools=sax.ExtractionTools())
    assert kept.text.strip() == short.decode()
