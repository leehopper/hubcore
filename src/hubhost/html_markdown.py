"""Convert an HTML document body to Markdown for capture."""

from __future__ import annotations

import re
from enum import Enum
from typing import TYPE_CHECKING

from hubhost.html_preview import render, renderer_ready

if TYPE_CHECKING:
    from bs4 import BeautifulSoup

    from hubhost.extractor import ExtractionTools

_CHARSET_RE = re.compile(r"charset=([A-Za-z0-9_.:+-]+)")
_DESCRIPTION = re.compile(r"[A-Za-z]{3,}\s+[A-Za-z]{2,}")


def declared_charset(mimetype: str) -> str | None:
    match = _CHARSET_RE.search(str(mimetype or "").lower())
    return match.group(1) if match else None


class HtmlView(Enum):
    STATIC = "static"
    RENDERED = "rendered"
    MISSING_DYNAMIC = "missing_dynamic"
    RENDERER_UNAVAILABLE = "renderer_unavailable"


def _static_markdown(soup: BeautifulSoup) -> str:
    from markdownify import markdownify

    # html.parser can nest body text under head when its optional end tag is omitted.
    for tag in soup(["script", "style", "noscript", "template", "title", "meta", "link", "base"]):
        tag.decompose()
    body = soup.body
    node = body if body is not None else soup
    descriptions = {}
    for tag in (node, *node.find_all(True)):
        for name, value in tag.attrs.items():
            if not isinstance(value, str):
                continue
            words = " ".join(value.split())
            if words and (
                name in {"title", "aria-label", "alt"} or (name.startswith("data-") and _DESCRIPTION.search(words))
            ):
                descriptions[words] = None
    text = markdownify(str(node), heading_style="ATX") if node.get_text().strip() else ""
    extras = "\n".join(f"- {words}" for words in descriptions if words not in text)
    if extras:
        text = f"{text.rstrip()}\n\n## Descriptions\n\n{extras}"
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def html_to_markdown(data: bytes, mimetype: str, *, tools: ExtractionTools) -> tuple[str, HtmlView]:
    from bs4 import BeautifulSoup, UnicodeDammit

    encoding = declared_charset(mimetype)
    soup = BeautifulSoup(data, "html.parser", from_encoding=encoding)
    dynamic = any(
        (script.get("src") or script.string)
        and str(script.get("type", "")).lower().split(";", 1)[0].strip()
        in {"", "module", "application/javascript", "text/javascript", "text/ecmascript"}
        for script in soup.find_all("script")
    )
    static = _static_markdown(soup)
    if not dynamic:
        return static, HtmlView.STATIC
    decoded = UnicodeDammit(data, known_definite_encodings=[encoding] if encoding else [], is_html=True)
    rendered = render(decoded.unicode_markup.encode(), tools=tools) if decoded.unicode_markup else b""
    if rendered is None:
        # One page the browser cannot finish keeps its static text quietly; only a down renderer alerts.
        return static, HtmlView.MISSING_DYNAMIC if renderer_ready(tools) else HtmlView.RENDERER_UNAVAILABLE
    if not rendered:
        return static, HtmlView.MISSING_DYNAMIC
    drawn = _static_markdown(BeautifulSoup(rendered, "html.parser", from_encoding="utf-8"))
    shown = set(drawn.splitlines())
    replaced = "\n".join(line for line in static.splitlines() if line not in shown).strip()
    if drawn and replaced:
        return f"{drawn}\n\n## Source text before rendering\n\n{replaced}", HtmlView.RENDERED
    return drawn or static, HtmlView.RENDERED
