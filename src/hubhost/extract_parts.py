"""Split a long text extract into parts that each fit one hub read, keeping every character."""

from __future__ import annotations

from collections.abc import Callable

from hubcore.page_window import escaped_chars
from hubhost.page_limit import READ_LIMIT_CHARS, READ_LIMIT_ESCAPED_CHARS

# Renders one extract file from its header fields and body.
Render = Callable[[dict, str], str]


def _fits(text: str) -> bool:
    return len(text) <= READ_LIMIT_CHARS and escaped_chars(text) <= READ_LIMIT_ESCAPED_CHARS


def render_part(render: Render, fields: dict, body: str) -> str:
    return render(fields, "").rstrip("\n") + "\n\n" + body


def extract_parts(rel: str, fields: dict, body: str, render: Render) -> list[tuple[str, bytes]]:
    """The extract at `rel`, or its parts `<stem>.part-NNNN.extract.md` each naming the next.

    Raises ValueError when the header alone does not fit one read.
    """
    whole = render(fields, body)
    if _fits(whole):
        return [(rel, whole.encode())]
    writes = []
    remaining = body
    index = 1
    while remaining:
        next_rel = rel.removesuffix(".extract.md") + f".part-{index + 1:04}.extract.md"
        part_fields = {**fields, "part": index, "next_part": next_rel}
        low, high = 0, min(len(remaining), READ_LIMIT_CHARS)
        while low < high:
            mid = (low + high + 1) // 2
            if _fits(render_part(render, part_fields, remaining[:mid])):
                low = mid
            else:
                high = mid - 1
        if low == 0:
            raise ValueError("artifact frontmatter exceeds one hub read")
        part_rel = rel if index == 1 else rel.removesuffix(".extract.md") + f".part-{index:04}.extract.md"
        if low == len(remaining):
            part_fields.pop("next_part")
        writes.append((part_rel, render_part(render, part_fields, remaining[:low]).encode()))
        remaining = remaining[low:]
        index += 1
    return writes
