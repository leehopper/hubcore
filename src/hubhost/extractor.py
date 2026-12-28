"""Allowlisted artifact extraction; unknown formats fail closed.

Image calls require a caller-supplied reader that owns admission and dry runs.
Malformed content stays retryable; the caller owns filtering and landing.
"""

from __future__ import annotations

import csv
import io
import logging
import re
import subprocess
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from hubhost.html_markdown import HtmlView, declared_charset, html_to_markdown
from hubhost.image_extract import MIN_IMAGE_BYTES, ImageReader, image_suffix, render_record

REASON_EXTRACTION = "extraction_error"
REASON_MISSING_DEP = "missing_dependency"
REASON_HTML_RENDERER = "html_renderer_unavailable"
REASON_HTML_DYNAMIC = "html_dynamic_evidence_missing"
HTML_STATIC_EXTRACTOR = "html-static-partial/1"
REASON_UNSUPPORTED_FORMAT = "unsupported_format"
REASON_UNSUPPORTED_OCR = "unsupported_format:ocr"
REASON_UNSUPPORTED_ARCHIVE = "unsupported_format:archive"
REASON_NO_TEXT = "no_text"
REASON_IMAGE_TOO_SMALL = "image_too_small"
REASON_IMAGE_MODEL = "image_model_error"
REASON_IMAGE_DEFERRED = "image_deferred"
TRANSIENT_REASONS = frozenset(
    {REASON_EXTRACTION, REASON_MISSING_DEP, REASON_HTML_RENDERER, REASON_IMAGE_MODEL, REASON_IMAGE_DEFERRED}
)
PERMANENT_REASONS = frozenset(
    {
        REASON_HTML_DYNAMIC,
        REASON_UNSUPPORTED_FORMAT,
        REASON_UNSUPPORTED_OCR,
        REASON_UNSUPPORTED_ARCHIVE,
        REASON_NO_TEXT,
        REASON_IMAGE_TOO_SMALL,
    }
)

CLI_TIMEOUT = 60
# A picture, font or clip written into the text itself. No reader of the text can use it.
INLINE_DATA = re.compile(
    r"(data:(?:image|font|audio|video)/[a-z0-9.+-]+(?:;[a-z0-9=._-]+)*;base64,)[a-z0-9+/=_%-]{64,}", re.IGNORECASE
)

# ── routing table (explicit allowlist; the default is REFUSAL) ───────────────
_FMT_HTML, _FMT_TEXT, _FMT_CSV, _FMT_PDF = "html", "text", "csv", "pdf"
_FMT_DOCX, _FMT_XLSX, _FMT_PPTX = "docx", "xlsx", "pptx"
_FMT_IMAGE, _FMT_ARCHIVE, _FMT_MEDIA, _FMT_UNKNOWN = "image", "archive", "media", "unknown"

# Declared file types and bare extensions share this map. Legacy Office formats, posts,
# canvases and Quip documents fall through to unsupported_format.
_TYPE_MAP = {
    "html": _FMT_HTML,
    "htm": _FMT_HTML,
    "xhtml": _FMT_HTML,
    "markdown": _FMT_TEXT,
    "md": _FMT_TEXT,
    "mdown": _FMT_TEXT,
    "text": _FMT_TEXT,
    "txt": _FMT_TEXT,
    "plain": _FMT_TEXT,
    "log": _FMT_TEXT,
    "json": _FMT_TEXT,
    "yaml": _FMT_TEXT,
    "yml": _FMT_TEXT,
    "toml": _FMT_TEXT,
    "ini": _FMT_TEXT,
    "conf": _FMT_TEXT,
    "xml": _FMT_TEXT,
    "diff": _FMT_TEXT,
    "patch": _FMT_TEXT,
    "sql": _FMT_TEXT,
    "css": _FMT_TEXT,
    "dockerfile": _FMT_TEXT,
    "tf": _FMT_TEXT,
    "hcl": _FMT_TEXT,
    "env": _FMT_TEXT,
    "python": _FMT_TEXT,
    "py": _FMT_TEXT,
    "javascript": _FMT_TEXT,
    "js": _FMT_TEXT,
    "typescript": _FMT_TEXT,
    "ts": _FMT_TEXT,
    "tsx": _FMT_TEXT,
    "jsx": _FMT_TEXT,
    "java": _FMT_TEXT,
    "go": _FMT_TEXT,
    "golang": _FMT_TEXT,
    "ruby": _FMT_TEXT,
    "rb": _FMT_TEXT,
    "rust": _FMT_TEXT,
    "rs": _FMT_TEXT,
    "php": _FMT_TEXT,
    "shell": _FMT_TEXT,
    "sh": _FMT_TEXT,
    "bash": _FMT_TEXT,
    "zsh": _FMT_TEXT,
    "c": _FMT_TEXT,
    "cpp": _FMT_TEXT,
    "h": _FMT_TEXT,
    "hpp": _FMT_TEXT,
    "csv": _FMT_CSV,
    "tsv": _FMT_CSV,
    "pdf": _FMT_PDF,
    "docx": _FMT_DOCX,
    "xlsx": _FMT_XLSX,
    "pptx": _FMT_PPTX,
    "png": _FMT_IMAGE,
    "jpg": _FMT_IMAGE,
    "jpeg": _FMT_IMAGE,
    "gif": _FMT_IMAGE,
    "bmp": _FMT_IMAGE,
    "tiff": _FMT_IMAGE,
    "webp": _FMT_IMAGE,
    "heic": _FMT_IMAGE,
    "svg": _FMT_IMAGE,
    "psd": _FMT_IMAGE,
    "zip": _FMT_ARCHIVE,
    "tar": _FMT_ARCHIVE,
    "gz": _FMT_ARCHIVE,
    "tgz": _FMT_ARCHIVE,
    "bz2": _FMT_ARCHIVE,
    "7z": _FMT_ARCHIVE,
    "rar": _FMT_ARCHIVE,
    "dmg": _FMT_ARCHIVE,
    "mp3": _FMT_MEDIA,
    "mp4": _FMT_MEDIA,
    "mov": _FMT_MEDIA,
    "m4a": _FMT_MEDIA,
    "wav": _FMT_MEDIA,
    "webm": _FMT_MEDIA,
}
_MIME_MAP = {
    "text/html": _FMT_HTML,
    "application/xhtml+xml": _FMT_HTML,
    "text/markdown": _FMT_TEXT,
    "text/plain": _FMT_TEXT,
    "application/json": _FMT_TEXT,
    "application/xml": _FMT_TEXT,
    "text/xml": _FMT_TEXT,
    "text/csv": _FMT_CSV,
    "application/pdf": _FMT_PDF,
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": _FMT_DOCX,
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": _FMT_XLSX,
    "application/vnd.openxmlformats-officedocument.presentationml.presentation": _FMT_PPTX,
    "application/zip": _FMT_ARCHIVE,
    "application/gzip": _FMT_ARCHIVE,
    "application/x-tar": _FMT_ARCHIVE,
    "application/x-7z-compressed": _FMT_ARCHIVE,
    "application/vnd.rar": _FMT_ARCHIVE,
}
# Last-resort family routing when neither filetype, mimetype nor extension named a
# format — deliberately AFTER the exact tables so `text/plain` bytes
# labelled `filetype: html` still reach the html reader.
_FAMILY_PREFIXES = (
    ("text/", _FMT_TEXT),
    ("image/", _FMT_IMAGE),
    ("audio/", _FMT_MEDIA),
    ("video/", _FMT_MEDIA),
)
# What an unroutable format is CALLED. Everything not named here is the bare
# `unsupported_format` — the honest answer for "we have no reader for this".
_REFUSAL = {
    _FMT_IMAGE: REASON_UNSUPPORTED_OCR,
    _FMT_ARCHIVE: REASON_UNSUPPORTED_ARCHIVE,
}


@dataclass(frozen=True)
class ExtractionTools:
    """External tools and optional image reader supplied by the capture adapter."""

    pdftotext: Path | None = None
    textutil: Path | None = None
    renderer_python: Path | None = None
    browsers_dir: Path | None = None
    mermaid_dir: Path | None = None
    image_reader: ImageReader | None = None


@dataclass
class ExtractResult:
    """One extraction attempt. `ok` and `reason` are mutually exclusive by
    construction — the constructors below are the only way rows are built."""

    ok: bool = False
    text: str = ""
    extractor: str = ""
    reason: str | None = None
    detail: str = ""
    pages: int | None = None
    sheets: list[str] | None = None


def _fail(reason: str, detail: str = "") -> ExtractResult:
    return ExtractResult(ok=False, reason=reason, detail=str(detail)[:200])


def _ok(text: str, extractor: str, **extra: Any) -> ExtractResult:
    return ExtractResult(ok=True, text=text, extractor=extractor, **extra)


def classify_format(name: str = "", filetype: str = "", mimetype: str = "") -> str:
    """The declared `filetype` wins (it is the most specific signal — the exemplar is
    `filetype: html` with `mimetype: text/plain`), then the declared mimetype, then
    the name's extension, then a family prefix. Default: `unknown` ⇒ refusal."""
    mime = str(mimetype or "").split(";")[0].strip().lower()
    probes = (
        (str(filetype or "").strip().lower().lstrip("."), _TYPE_MAP),
        (mime, _MIME_MAP),
        (Path(str(name or "")).suffix.lstrip(".").lower(), _TYPE_MAP),
    )
    for key, table in probes:
        if key in table:
            return table[key]
    for prefix, fmt in _FAMILY_PREFIXES:
        if mime.startswith(prefix):
            return fmt
    return _FMT_UNKNOWN


# ── decoding (NUL sniff first — a mislabelled binary is never text) ──────────
def _decode(data: bytes, mimetype: str) -> tuple[str | None, str | None]:
    """(text, failure_reason). utf-8 strict, then the declared charset, then
    latin-1 but ONLY for `text/*` (a lossless byte map would otherwise "decode"
    anything). NUL bytes ⇒ unsupported_format, never a decode attempt."""
    if b"\x00" in data:
        return None, REASON_UNSUPPORTED_FORMAT
    mime = str(mimetype or "").lower()
    encodings = ["utf-8"]
    declared = declared_charset(mimetype)
    if declared:
        encodings.append(declared)
    if mime.split(";")[0].strip().startswith("text/"):
        encodings.append("latin-1")
    for encoding in encodings:
        try:
            return data.decode(encoding), None
        except (UnicodeDecodeError, LookupError):
            continue
    return None, REASON_EXTRACTION


def _md_table(rows: list[list[str]]) -> str:
    """Markdown table from cell rows. Cells are flattened to one line and their
    pipes escaped so a crafted cell cannot forge extra columns."""
    if not rows:
        return ""
    width = max(len(r) for r in rows)
    out = []
    for i, row in enumerate(rows):
        cells = [
            str(c or "").replace("|", "\\|").replace("\n", " ").strip() for c in (list(row) + [""] * (width - len(row)))
        ]
        out.append("| " + " | ".join(cells) + " |")
        if i == 0:
            out.append("|" + "---|" * width)
    return "\n".join(out)


# Heavy parser dependencies are imported only for the format being read.
def _extract_html(data: bytes, mimetype: str, tools: ExtractionTools) -> ExtractResult:
    try:
        text, rendered = html_to_markdown(data, mimetype, tools=tools)
    except ImportError as exc:
        return _fail(REASON_MISSING_DEP, f"html needs beautifulsoup4+markdownify: {exc}")
    if rendered == HtmlView.MISSING_DYNAMIC:
        return ExtractResult(
            text=text,
            extractor=HTML_STATIC_EXTRACTOR if text else "",
            reason=REASON_HTML_DYNAMIC,
            detail="Script-generated details could not be rendered.",
        )
    if rendered == HtmlView.RENDERER_UNAVAILABLE:
        note = "HTML rendering incomplete. Script-generated details may be missing."
        return ExtractResult(
            text=f"{note}\n\n{text}".rstrip(),
            extractor=HTML_STATIC_EXTRACTOR if text else "",
            reason=REASON_HTML_RENDERER,
            detail=note,
        )
    if not text:
        return _fail(REASON_NO_TEXT, "HTML has no extractable text or descriptions")
    return _ok(text, "html-rendered/1" if rendered == HtmlView.RENDERED else "html-markdownify/3")


def _extract_text(data: bytes, mimetype: str, _tools: ExtractionTools) -> ExtractResult:
    text, reason = _decode(data, mimetype)
    if reason is not None:
        return _fail(reason, "undecodable or binary payload under a text type")
    return _ok(str(text), "text-passthrough/1")


def _extract_csv(data: bytes, mimetype: str, _tools: ExtractionTools) -> ExtractResult:
    text, reason = _decode(data, mimetype or "text/csv")
    if reason is not None:
        return _fail(reason, "undecodable or binary payload under a csv type")
    rows = list(csv.reader(io.StringIO(str(text))))
    return _ok(_md_table(rows), "csv-markdown/2")


class _PdfDiagnostics(logging.Handler):
    """Count parser diagnostics without copying PDF objects into error messages."""

    def __init__(self) -> None:
        super().__init__(level=logging.WARNING)
        self.count = 0

    def emit(self, record: logging.LogRecord) -> None:
        self.count += 1


def _pdf_pypdf(data: bytes | Path) -> list[str] | None:
    try:
        from pypdf import PdfReader
    except ImportError:
        return None
    logger = logging.getLogger("pypdf")
    propagate = logger.propagate
    diagnostics = _PdfDiagnostics()
    logger.addHandler(diagnostics)
    logger.propagate = False
    try:
        stream = data.open("rb") if isinstance(data, Path) else io.BytesIO(data)
        with stream:
            reader = PdfReader(stream)
            return [(page.extract_text() or "") for page in reader.pages]
    except Exception:
        # Broad on purpose: pypdf raises an undocumented family over malformed
        # PDFs. Fail-open to the pdftotext CLI — the caller still decides the
        # outcome, so nothing is swallowed silently.
        return None
    finally:
        logger.propagate = propagate
        logger.removeHandler(diagnostics)
        if diagnostics.count:
            logging.getLogger(__name__).warning("PDF extraction reported %d parser diagnostics", diagnostics.count)


def _pdf_pdftotext(data: bytes | Path, command: Path | None) -> tuple[list[str] | None, str | None]:
    """poppler CLI fallback → (pages, failure_reason). The two failure modes are
    kept APART: an absent binary is `missing_dependency` (installable, transient by
    a different cause) while a binary that ran and refused the file is
    `extraction_error` — conflating them would hide a corrupt PDF behind an
    install hint."""
    if command is None:
        return None, REASON_MISSING_DEP
    with data.open("rb") if isinstance(data, Path) else tempfile.TemporaryFile() as source:
        if isinstance(data, bytes):
            source.write(data)
            source.seek(0)
        try:
            proc = subprocess.run(
                [str(command), "-layout", "-", "-"],
                stdin=source,
                capture_output=True,
                timeout=CLI_TIMEOUT,
                check=False,
            )
        except OSError:
            return None, REASON_MISSING_DEP
        except subprocess.SubprocessError:
            return None, REASON_EXTRACTION
    if proc.returncode != 0:
        return None, REASON_EXTRACTION
    return proc.stdout.decode("utf-8", errors="replace").split("\f"), None


def _extract_pdf(data: bytes | Path, _mimetype: str, tools: ExtractionTools) -> ExtractResult:
    """Read native text or direct the reader to a saved PDF's page images."""
    pages, extractor = _pdf_pypdf(data), "pdf-pypdf/1"
    if pages is None or not any(p.strip() for p in pages):
        cli_pages, reason = _pdf_pdftotext(data, tools.pdftotext)
        if cli_pages is None:
            return _fail(str(reason), "pdf could not be read natively")
        pages, extractor = cli_pages, "pdf-pdftotext/1"
    if not any(p.strip() for p in pages):
        return _ok("This PDF has no text layer. Open its saved page images.", "pdf-image/1")
    body = "".join(f"\n\n<!-- page {i} -->\n\n{p.strip()}" for i, p in enumerate(pages, start=1) if p.strip())
    return _ok(body.strip(), extractor, pages=len(pages))


def _docx_textutil(data: bytes, tools: ExtractionTools) -> ExtractResult:
    """macOS builtin fallback: docx → html → markdown (still needs the html pair)."""
    if tools.textutil is None:
        return _fail(REASON_MISSING_DEP, "docx needs python-docx or textutil")
    with tempfile.TemporaryDirectory() as tmp:
        src = Path(tmp) / "object.docx"
        src.write_bytes(data)
        try:
            proc = subprocess.run(
                [str(tools.textutil), "-convert", "html", "-stdout", str(src)],
                capture_output=True,
                timeout=CLI_TIMEOUT,
                check=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            return _fail(REASON_MISSING_DEP, f"docx needs python-docx or textutil: {exc}")
    if proc.returncode != 0 or not proc.stdout:
        return _fail(REASON_EXTRACTION, "textutil could not convert the docx")
    result = _extract_html(proc.stdout, "text/html", tools)
    return result if not result.ok else _ok(result.text, "docx-textutil/1")


def _extract_docx(data: bytes, _mimetype: str, tools: ExtractionTools) -> ExtractResult:
    try:
        import docx
        from docx.oxml.ns import qn
    except ImportError:
        return _docx_textutil(data, tools)
    try:
        document = docx.Document(io.BytesIO(data))
    except Exception as exc:
        # Broad: python-docx raises package-private errors over malformed zips.
        # Recorded as TRANSIENT — the same bytes may parse after a lib upgrade.
        return _fail(REASON_EXTRACTION, f"docx parse failed: {type(exc).__name__}: {exc}")
    parts = [p.text.strip() for p in document.paragraphs if p.text.strip()]
    for table in document.tables:
        rows = [[cell.text for cell in row.cells] for row in table.rows]
        rendered = _md_table(rows)
        if rendered:
            parts.append(rendered)
    for comment in document.comments:
        words = "\n".join(paragraph.text for paragraph in comment.paragraphs)
        parts.append(f"Comment by {comment.author}: {words}")
    for revision in document.element.xpath(".//w:ins | .//w:del"):
        deleted = revision.tag == qn("w:del")
        text = "".join(node.text or "" for node in revision.iter(qn("w:delText" if deleted else "w:t")))
        if text:
            change = "Deletion" if deleted else "Insertion"
            parts.append(f"{change} by {revision.get(qn('w:author'), 'unknown')}: {text}")
    return _ok("\n\n".join(parts), "docx-python-docx/1")


def _extract_xlsx(data: bytes, _mimetype: str, _tools: ExtractionTools) -> ExtractResult:
    try:
        from openpyxl import load_workbook
    except ImportError as exc:
        return _fail(REASON_MISSING_DEP, f"xlsx needs openpyxl: {exc}")
    try:
        book = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    except Exception as exc:
        # Broad: openpyxl raises a wide family over malformed workbooks. TRANSIENT.
        return _fail(REASON_EXTRACTION, f"xlsx parse failed: {type(exc).__name__}: {exc}")
    parts: list[str] = []
    names: list[str] = []
    for sheet in book.worksheets:
        names.append(str(sheet.title))
        rows = [["" if c is None else str(c) for c in row] for row in sheet.iter_rows(values_only=True)]
        rendered = _md_table(rows)
        parts.append(f"## {sheet.title}\n\n{rendered}" if rendered else f"## {sheet.title}\n\n_empty_")
    book.close()
    return _ok("\n\n".join(parts), "xlsx-openpyxl/2", sheets=names)


def _extract_pptx(data: bytes, _mimetype: str, _tools: ExtractionTools) -> ExtractResult:
    try:
        from pptx import Presentation
    except ImportError as exc:
        return _fail(REASON_MISSING_DEP, f"pptx needs python-pptx: {exc}")
    try:
        deck = Presentation(io.BytesIO(data))
    except Exception as exc:
        # Broad: python-pptx raises package-private errors over malformed decks. TRANSIENT.
        return _fail(REASON_EXTRACTION, f"pptx parse failed: {type(exc).__name__}: {exc}")
    parts = []
    slides = list(deck.slides)
    for i, slide in enumerate(slides, start=1):
        # getattr, not `shape.text`: only text-frame shapes carry `.text`, and the
        # base class does not declare it.
        lines = [
            str(getattr(shape, "text", "") or "").strip()
            for shape in slide.shapes
            if getattr(shape, "has_text_frame", False)
        ]
        body = "\n\n".join(line for line in lines if line)
        parts.append(f"<!-- slide {i} -->\n\n" + (body or "_no text_"))
    return _ok("\n\n".join(parts), "pptx-python-pptx/1", pages=len(slides))


_HANDLERS: dict[str, Callable[[bytes, str, ExtractionTools], ExtractResult]] = {
    _FMT_HTML: _extract_html,
    _FMT_TEXT: _extract_text,
    _FMT_CSV: _extract_csv,
    _FMT_PDF: _extract_pdf,
    _FMT_DOCX: _extract_docx,
    _FMT_XLSX: _extract_xlsx,
    _FMT_PPTX: _extract_pptx,
}


def extract(
    data: bytes | Path,
    *,
    name: str = "",
    filetype: str = "",
    mimetype: str = "",
    tools: ExtractionTools,
) -> ExtractResult:
    """Bytes → citable markdown, or a typed refusal. Never raises on content: a
    handler blowing up on a malformed file is `extraction_error` (TRANSIENT — the
    same bytes may parse after a library upgrade), while a format we have no reader
    for is `unsupported_format` (PERMANENT and immediately visible)."""
    fmt = classify_format(name=name, filetype=filetype, mimetype=mimetype)
    suffix = image_suffix(name, filetype, mimetype)
    handler = _HANDLERS.get(fmt)
    if fmt == _FMT_IMAGE and suffix:

        def image_handler(data: bytes, _mime: str, tools: ExtractionTools) -> ExtractResult:
            return extract_image(data, suffix, tools=tools)

        handler = image_handler

    if handler is None:
        return _fail(
            _REFUSAL.get(fmt, REASON_UNSUPPORTED_FORMAT),
            f"no extractor for filetype={filetype!r} mimetype={mimetype!r}",
        )
    try:
        if fmt == _FMT_PDF:
            result = _extract_pdf(data, mimetype, tools)
        else:
            payload = data.read_bytes() if isinstance(data, Path) else data
            result = handler(payload, mimetype, tools)
    except Exception as exc:
        # Broad on purpose: these handlers run third-party parsers over UNTRUSTED
        # bytes. Contain the blast radius here and keep the occurrence retryable —
        # a parser crash is never allowed to take the whole nightly drain down.
        return _fail(REASON_EXTRACTION, f"{type(exc).__name__}: {exc}")
    # A failed extract can still carry the text it could read.
    result.text = INLINE_DATA.sub(r"\1left-out", result.text)
    if not result.ok:
        return result
    if not result.text.strip():
        return _fail(REASON_EXTRACTION, f"{result.extractor} produced no text")
    return result


def extract_image(payload: bytes, suffix: str, *, tools: ExtractionTools) -> ExtractResult:
    if len(payload) < MIN_IMAGE_BYTES:
        return _fail(REASON_IMAGE_TOO_SMALL)
    if (reader := tools.image_reader) is None:
        return _fail(REASON_IMAGE_DEFERRED)
    try:
        result = reader(payload, suffix)
    except Exception as exc:
        # A failed image call must never enter the generic auto-abandon path.
        return _fail(REASON_IMAGE_MODEL, f"{type(exc).__name__}: {exc}")
    if result.record is None:
        return _fail(result.reason or REASON_IMAGE_MODEL, result.detail)
    return _ok(render_record(result.record), "image-model/1")
