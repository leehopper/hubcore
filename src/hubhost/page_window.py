"""Line windows bounded in decoded text and JSON-escaped text."""

from __future__ import annotations

from dataclasses import dataclass

from hubcore.page_window import bounded_lines, escaped_chars
from hubhost.page_limit import READ_LIMIT_CHARS, READ_LIMIT_ESCAPED_CHARS


@dataclass(frozen=True)
class PageWindow:
    text: str
    first_line: int
    last_line: int
    total_lines: int
    line_cut: bool = False
    first_column: int = 1
    last_column: int = 0
    line_chars: int = 0

    @property
    def next_offset(self) -> int | None:
        if self.line_cut:
            return self.last_line
        return self.last_line + 1 if self.last_line < self.total_lines else None

    @property
    def next_column(self) -> int:
        return self.last_column + 1 if self.line_cut else 1


def _cut_line(line: str) -> str:
    low, high = 0, min(len(line), READ_LIMIT_CHARS)
    while low < high:
        middle = (low + high + 1) // 2
        if escaped_chars(line[:middle]) <= READ_LIMIT_ESCAPED_CHARS:
            low = middle
        else:
            high = middle - 1
    return line[:low]


def read_window(text: str, offset: int = 1, limit: int = 0, column: int = 1) -> PageWindow:
    """Offset and column are 1-based; newline characters belong to their line."""
    pieces = text.split("\n")
    lines = [piece + "\n" for piece in pieces[:-1]]
    if pieces[-1]:
        lines.append(pieces[-1])
    total = len(lines)
    if (
        offset < 1
        or limit < 0
        or offset > max(1, total)
        or column < 1
        or column > (len(lines[offset - 1]) if total else 1)
    ):
        raise ValueError(f"invalid offset {offset}, limit {limit} or column {column}: file has {total} lines")
    stop = min(total, offset - 1 + limit) if limit else total
    candidates = lines[offset - 1 : stop]
    if candidates:
        first_chars = len(candidates[0])
        candidates[0] = candidates[0][column - 1 :]
        selected = bounded_lines(candidates, READ_LIMIT_CHARS, escaped_limit=READ_LIMIT_ESCAPED_CHARS)
        if not selected:
            cut = _cut_line(candidates[0])
            return PageWindow(
                cut,
                offset,
                offset,
                total,
                line_cut=True,
                first_column=column,
                last_column=column - 1 + len(cut),
                line_chars=first_chars,
            )
    else:
        selected = []
    return PageWindow(
        "".join(selected),
        offset if total else 0,
        offset - 1 + len(selected) if total else 0,
        total,
        first_column=column,
    )


def window_footer(window: PageWindow) -> str:
    if window.line_cut:
        return (
            f"[kb: line {window.last_line} of {window.total_lines} shown, "
            f"characters {window.first_column}-{window.last_column} of {window.line_chars}; "
            f"next offset {window.next_offset}, column {window.next_column}]"
        )
    facts = f"lines {window.first_line}-{window.last_line} of {window.total_lines} shown"
    if window.first_column > 1:
        facts += f", starting at character {window.first_column}"
    if window.next_offset is not None:
        facts += f"; next offset {window.next_offset}"
    return f"[kb: {facts}]"
