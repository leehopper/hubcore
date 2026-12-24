from __future__ import annotations

from pathlib import Path
from unittest.mock import Mock

import pytest

from hubhost import extractor as sax
from hubhost import html_markdown, html_preview


def test_html_capture_keeps_rendered_labels_and_the_replaced_diagram_source(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def draw(source: bytes, *, tools: sax.ExtractionTools) -> bytes:
        assert b"<script>draw()</script>" in source
        return b'<svg aria-label="Release process"><text>Open a release</text></svg>'

    monkeypatch.setattr(html_markdown, "render", draw)
    result = sax.extract(
        b'<pre class="mermaid">Start --&gt; End</pre><script>draw()</script>',
        name="flow.html",
        tools=sax.ExtractionTools(),
    )
    assert result.ok
    for words in ("Open a release", "Release process", "Start --> End"):
        assert words in result.text


@pytest.mark.parametrize(
    ("markup", "evidence"),
    [
        (b'<div data-description="The queue holds receipts"></div>', "The queue holds receipts"),
        (
            b'<h1>Release checklist</h1><script type="application/ld+json">{}</script>',
            "Release checklist",
        ),
    ],
)
def test_static_html_evidence_needs_no_browser(monkeypatch: pytest.MonkeyPatch, markup: bytes, evidence: str) -> None:
    monkeypatch.setattr(html_markdown, "render", lambda _data, **_kwargs: pytest.fail("browser started"))
    result = sax.extract(markup, name="checklist.html", tools=sax.ExtractionTools())
    assert result.ok
    assert evidence in result.text


def test_external_diagram_assets_are_served_from_the_installed_package(tmp_path: Path) -> None:
    relative = "chunks/mermaid.esm.min/flowchart-AB12.mjs"
    filename = tmp_path / "mermaid-11/dist" / relative
    filename.parent.mkdir(parents=True)
    filename.write_bytes(b"export default 'chart';")
    url = f"https://cdn.jsdelivr.net/npm/mermaid@11/dist/{relative}"
    assert html_preview.public_script(url, tmp_path) == filename.read_bytes()


def test_public_assets_allow_new_versions_and_font_queries_on_csp_hosts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    font = "https://fonts.gstatic.com/s/robotoflex/v1/family.woff2"
    css = f"@font-face {{ src: url({font}); }}".encode()
    connection = Mock()
    connection.getresponse.return_value = Mock(status=200, read=Mock(return_value=css))
    https = Mock(return_value=connection)
    monkeypatch.setattr(html_preview, "HTTPSConnection", https)
    selector = "/css2?family=Roboto+Flex:opsz,wght@8..144,200..900&display=swap"
    url = "https://fonts.googleapis.com" + selector
    assert html_preview.public_stylesheet(url + "&text=private") is None
    assert html_preview.public_stylesheet(url + "&note=private") is None
    library = "https://cdn.jsdelivr.net/npm/reveal.js@5.1.0/dist/reveal.css"
    assert html_preview.public_stylesheet(library + "?private=text") is None
    for refused in (
        "https://cdn.jsdelivr.net.example.org/other.js",
        "https://unpkg.com/react@18.3.1/umd/react.production.min.js?private=text",
        "https://cdn.jsdelivr.net/npm/private%20text/reveal.js",
    ):
        assert html_preview.public_script(refused, tmp_path) is None
    https.assert_not_called()
    assert html_preview.public_stylesheet(url) == (css, {font})
    connection.request.assert_called_once_with("GET", selector)
    script = "/react@18.3.1/umd/react.production.min.js"
    assert html_preview.public_script("https://unpkg.com" + script, tmp_path) == css
    connection.request.assert_called_with("GET", script)
    assert html_preview.public_stylesheet(library) == (css, set())
    rules = {name: value for name, value in (rule.split(maxsplit=1) for rule in html_preview.CSP.split("; "))}
    assert "https://cdn.jsdelivr.net" in rules["style-src"].split()
    assert "blob:" in rules["font-src"].split()


def test_missing_renderer_keeps_static_evidence(tmp_path: Path) -> None:
    tools = sax.ExtractionTools(renderer_python=tmp_path / "missing-python")
    result = sax.extract(b"<h1>Release plan</h1><script>draw()</script>", name="plan.html", tools=tools)
    assert not result.ok
    assert result.reason == sax.REASON_HTML_RENDERER
    assert result.extractor == sax.HTML_STATIC_EXTRACTOR
    assert "Release plan" in result.text


def test_one_page_the_browser_cannot_finish_keeps_static_text_without_a_renderer_fault(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(html_markdown, "render", lambda _data, **_kwargs: None)
    monkeypatch.setattr(html_markdown, "renderer_ready", lambda _tools: True)
    result = sax.extract(
        b"<h1>Fern inventory</h1><script>draw()</script>", name="inventory.html", tools=sax.ExtractionTools()
    )
    assert result.reason == sax.REASON_HTML_DYNAMIC
    assert "Fern inventory" in result.text
