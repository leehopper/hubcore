"""Select a prefix of lines within the reader's character budgets."""

from __future__ import annotations

import json
from collections.abc import Iterable


def escaped_chars(text: str) -> int:
    """The runtime serializes tool text with ensure_ascii=False."""
    return len(json.dumps(text, ensure_ascii=False)) - 2


def bounded_lines(
    lines: Iterable[str], char_limit: int, *, escaped_limit: int | None = None, separator: str = ""
) -> list[str]:
    selected: list[str] = []
    chars = escaped = 0
    separator_cost = escaped_chars(separator) if escaped_limit is not None else 0
    for line in lines:
        prefix = separator if selected else ""
        chars += len(prefix) + len(line)
        if chars > char_limit:
            break
        if escaped_limit is not None:
            escaped += (separator_cost if selected else 0) + escaped_chars(line)
            if escaped > escaped_limit:
                break
        selected.append(line)
    return selected
