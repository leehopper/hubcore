"""Render captured HTML in a disposable Chromium context with confined asset access."""

from __future__ import annotations

import os
import re
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from contextlib import closing
from http.client import HTTPException, HTTPSConnection
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qsl, urlsplit

if TYPE_CHECKING:
    from hubhost.extractor import ExtractionTools

ORIGIN = "https://document.invalid/"
WIDTH = 1280
HEIGHT = 1500
OVERLAP = 100
SCRIPT_ORIGINS = ("https://cdn.jsdelivr.net", "https://cdnjs.cloudflare.com", "https://unpkg.com")
STYLE_ORIGINS = ("https://fonts.googleapis.com",)
FONT_ORIGINS = ("https://fonts.gstatic.com",)
CSP = (
    f"default-src 'none'; script-src 'unsafe-inline' 'unsafe-eval' blob: {' '.join(SCRIPT_ORIGINS)}; "
    f"style-src 'unsafe-inline' {' '.join((*SCRIPT_ORIGINS, *STYLE_ORIGINS))}; "
    f"img-src data: blob:; font-src data: blob: {' '.join(FONT_ORIGINS)}; "
    "base-uri 'none'; form-action 'none'"
)
FONT_ASSET = re.compile(rb"https://fonts\.gstatic\.com/s/[a-zA-Z0-9_/-]+\.(?:woff2?|ttf)")
LIBRARY_PATH = re.compile(r"(?:/[A-Za-z0-9@_+-][A-Za-z0-9@._+-]*)+\.(?:m?js|css)")
FONT_QUERY = re.compile(r"[A-Za-z0-9 :;,.@|_-]{0,300}")
MAX_ASSET_BYTES = 8 * 1024 * 1024
MERMAID_MODULE = re.compile(
    r"https://cdn\.jsdelivr\.net/npm/mermaid@(11(?:\.\d+\.\d+)?)/dist/"
    r"(mermaid\.esm\.min\.mjs|chunks/mermaid\.esm\.min/[\w-]+\.mjs)"
)
WIDE = """e => e.scrollWidth > e.clientWidth + 8 && e.clientWidth > 200 &&
    ['auto', 'scroll'].includes(getComputedStyle(e).overflowX) && e.getBoundingClientRect().height > 0"""
INCOMPLETE_ASSETS = 2
IMAGE_ASSETS = frozenset({"script", "stylesheet", "font"})


def public_script(url: str, mermaid_dir: Path | None) -> bytes | None:
    if module := MERMAID_MODULE.fullmatch(url):
        if mermaid_dir is None:
            return None
        version, relative = module.groups()
        path = mermaid_dir / f"mermaid-{version}" / "dist" / relative
        return path.read_bytes() if path.is_file() else None
    return _public_library(url)


def _public_library(url: str) -> bytes | None:
    # A library file has a plain path; a query or an encoded segment could carry document text out.
    parsed = urlsplit(url)
    if parsed.query or parsed.fragment or not LIBRARY_PATH.fullmatch(parsed.path):
        return None
    return _public_asset(url, SCRIPT_ORIGINS)


def public_stylesheet(url: str) -> tuple[bytes, set[str]] | None:
    parsed = urlsplit(url)
    if parsed.path.endswith(".css"):
        body = _public_library(url)
        return (body, set()) if body else None
    # Only font selections leave the machine: `text=` would subset a font by literal document text.
    query = parse_qsl(parsed.query, keep_blank_values=True)
    if parsed.path not in {"/css", "/css2"} or any(
        key not in {"family", "display"} or not FONT_QUERY.fullmatch(value) for key, value in query
    ):
        return None
    if not (style := _public_asset(url, STYLE_ORIGINS)):
        return None
    return style, {match.decode("ascii") for match in FONT_ASSET.findall(style)}


def _public_asset(url: str, origins: tuple[str, ...]) -> bytes | None:
    parsed = urlsplit(url)
    if f"{parsed.scheme}://{parsed.netloc}" not in origins:
        return None
    target = parsed.path or "/"
    if parsed.query:
        target += f"?{parsed.query}"
    try:
        with closing(HTTPSConnection(parsed.netloc, timeout=5)) as http:
            # Never forward browser headers or follow redirects to other origins.
            http.request("GET", target)
            response = http.getresponse()
            if response.status == 200:
                body = response.read(MAX_ASSET_BYTES + 1)
                if len(body) <= MAX_ASSET_BYTES:
                    return body
    except (OSError, HTTPException):
        # The caller decides whether the missing asset affects its view.
        return None
    return None


def render(data: bytes, *, tools: ExtractionTools, image: int = 0) -> bytes | None:
    """Return the view, empty bytes for missing script evidence, or None if rendering failed."""
    return _render(data, tools, str(image))


def renderer_ready(tools: ExtractionTools, *, images: bool = False) -> bool:
    """True when the browser draws a trivial scripted page, so a failed page is that page's own.

    Probe the path that failed: page images take screenshots, extraction reads text.
    """
    if not images:
        return bool(_render(_PROBE, tools, "0"))
    with tempfile.TemporaryDirectory(prefix="html-probe-") as directory:
        return render_images(_PROBE, Path(directory), tools=tools) and (Path(directory) / "page-1.png").is_file()


_PROBE = b"<p id=probe></p><script>document.getElementById('probe').textContent = 'ready'</script>"
SAVE_ALL_SECONDS = 180


def render_images(data: bytes, directory: Path, *, tools: ExtractionTools) -> bool:
    """Save page and figure images in display order from one browser render."""
    return _render(data, tools, "-1", str(directory)) is not None


def _render(data: bytes, tools: ExtractionTools, *args: str) -> bytes | None:
    python = tools.renderer_python
    if python is None or not python.is_file():
        return None
    with tempfile.TemporaryDirectory(prefix="html-preview-") as scratch:
        env = {
            "HOME": scratch,
            "TMPDIR": scratch,
            "PATH": os.defpath,
            # Host validation writes a marker into Hermes's package store. The store's digest
            # then stops matching and the next install replaces the browser app under macOS.
            "PLAYWRIGHT_SKIP_VALIDATE_HOST_REQUIREMENTS": "1",
        }
        if tools.browsers_dir is not None:
            env["PLAYWRIGHT_BROWSERS_PATH"] = str(tools.browsers_dir)
        if tools.mermaid_dir is not None:
            env["HUB_HTML_MERMAID_DIR"] = str(tools.mermaid_dir)
        try:
            # Python finds pyvenv.cfg beside the invoked path or its parent.
            if python.is_symlink():
                python = python.parent / python.readlink()
            result = subprocess.run(
                [str(python), "-IB", __file__, *args],
                input=data,
                cwd=scratch,
                env=env,
                capture_output=True,
                # Saving every page of a long report takes about a minute.
                timeout=SAVE_ALL_SECONDS if args[0] == "-1" else 30,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            # Fail closed on rendering. Capture can still keep its static text and original.
            return None
    if result.returncode == INCOMPLETE_ASSETS and args == ("0",):
        return b""
    return result.stdout if result.returncode == 0 else None


def _positions(total: int, size: int) -> Iterator[int]:
    for position in range(0, max(1, total), size - OVERLAP):
        yield position
        if position + size >= total:
            break


def _clips(page: Any) -> Iterator[dict[str, float]]:
    # A full-page shot can reflow a page that sizes itself to the window, so measure after one.
    page.screenshot(full_page=True, clip={"x": 0, "y": 0, "width": 1, "height": 1}, timeout=5000)
    height = page.evaluate("document.documentElement.scrollHeight")
    for top in _positions(height, HEIGHT):
        yield {"x": 0, "y": top, "width": WIDTH, "height": min(HEIGHT, height - top)}
    for figure in page.query_selector_all("body *"):
        if not figure.evaluate(WIDE):
            continue
        box = figure.bounding_box()
        if box is None:
            continue
        width, total = figure.evaluate("e => [e.clientWidth, e.scrollWidth]")
        for left in _positions(total, width):
            figure.evaluate("(e, x) => { e.scrollLeft = x }", left)
            for top in _positions(int(box["height"]), HEIGHT):
                yield {
                    "x": box["x"],
                    "y": box["y"] + top,
                    "width": width,
                    "height": min(HEIGHT, box["height"] - top),
                }


def _route_document(context: Any, data: bytes, mermaid_dir: Path | None) -> None:
    fonts: set[str] = set()

    def route(request: Any) -> None:
        url = request.request.url
        kind = request.request.resource_type
        if url == ORIGIN:
            request.fulfill(
                body=data,
                content_type="text/html; charset=utf-8",
                headers={"Content-Security-Policy": CSP},
            )
            return
        body, content_type = None, ""
        if request.request.method == "GET":
            if kind == "script":
                body, content_type = public_script(url, mermaid_dir), "application/javascript"
            elif kind == "stylesheet" and (stylesheet := public_stylesheet(url)):
                body, allowed_fonts = stylesheet
                fonts.update(allowed_fonts)
                content_type = "text/css"
            elif kind == "font" and url in fonts:
                body, content_type = _public_asset(url, FONT_ORIGINS), "application/octet-stream"
        if body:
            request.fulfill(
                body=body,
                content_type=content_type,
                headers={"Access-Control-Allow-Origin": "*"},
            )
            return
        request.abort()

    context.route("**/*", route)
    context.route_web_socket("**/*", lambda socket: socket.close())


def main(argv: list[str] | None = None) -> int:
    from playwright.sync_api import sync_playwright  # pyright: ignore[reportMissingImports]  # Installed in the renderer's PM environment.

    args = sys.argv[1:] if argv is None else argv
    image = int(args[0])
    data = sys.stdin.buffer.read()
    with sync_playwright() as engine:
        browser = engine.chromium.launch(
            channel="chromium",
            chromium_sandbox=True,
            args=["--force-webrtc-ip-handling-policy=disable_non_proxied_udp"],
            proxy={"server": "http://127.0.0.1:9", "bypass": "<-loopback>"},
        )
        context = browser.new_context(
            viewport={"width": WIDTH, "height": HEIGHT},
            service_workers="block",
            accept_downloads=False,
        )
        errors: list[object] = []

        def record_page_error(error: object) -> None:
            errors.append(error)

        mermaid_dir = os.environ.get("HUB_HTML_MERMAID_DIR")
        _route_document(context, data, Path(mermaid_dir) if mermaid_dir else None)
        page = context.new_page()
        # Playwright attaches listener metadata to the callable.
        page.on("pageerror", record_page_error)
        # Font and stylesheet failures can change an image without losing generated text.
        required_assets = IMAGE_ASSETS if image else {"script"}
        page.on(
            "requestfailed",
            lambda request: errors.append(request) if request.resource_type in required_assets else None,
        )
        page.goto(ORIGIN, wait_until="load", timeout=12000)
        if image:
            page.evaluate("document.querySelectorAll('details').forEach(d => d.open = true)")
            page.evaluate("async () => { await document.fonts.ready; }")
        if errors:
            return INCOMPLETE_ASSETS
        if image:
            for number, clip in enumerate(_clips(page), 1):
                if image == -1:
                    page.screenshot(
                        path=str(Path(args[1]) / f"page-{number}.png"),
                        full_page=True,
                        clip=clip,
                        timeout=5000,
                    )
                elif number == image:
                    sys.stdout.buffer.write(page.screenshot(full_page=True, clip=clip, timeout=5000))
                    break
        else:
            sys.stdout.write(page.content())
        browser.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
