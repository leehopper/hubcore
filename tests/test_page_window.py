from __future__ import annotations

import json
import re

import pytest

from hubcore.page_window import escaped_chars
from hubhost.page_limit import READ_LIMIT_CHARS, READ_LIMIT_ESCAPED_CHARS
from hubhost.page_window import read_window, window_footer


@pytest.mark.parametrize("text", ["", "one", "one\n", "one\ntwo\n", "one\r\ntwo\r\n"])
def test_short_file_is_whole(text: str) -> None:
    window = read_window(text)
    assert window.text == text
    assert window.next_offset is None
    assert not (window.line_cut)


@pytest.mark.parametrize("ending", ["", "\n", "\r\n"])
def test_long_file_continuations_preserve_text(ending: str) -> None:
    text = ("A meeting line with detail.\n" * READ_LIMIT_CHARS) + "last line" + ending
    offset = 1
    parts = []
    while True:
        window = read_window(text, offset)
        assert window.first_line == offset
        assert len(window.text) <= READ_LIMIT_CHARS
        assert not (window.line_cut)
        parts.append(window.text)
        if window.next_offset is None:
            break
        assert window.text.endswith("\n")
        assert window.next_offset == window.last_line + 1
        offset = window.next_offset
    assert "".join(parts) == text


def test_offset_and_line_limit() -> None:
    window = read_window("one\ntwo\nthree\nfour", offset=2, limit=2)
    assert window.text == "two\nthree\n"
    assert (window.first_line, window.last_line, window.total_lines) == (2, 3, 4)
    assert window.next_offset == 4
    assert window_footer(window) == "[kb: lines 2-3 of 4 shown; next offset 4]"


@pytest.mark.parametrize("ending", ["", "\n", "\r\n"])
@pytest.mark.parametrize("line", ["x" * (READ_LIMIT_CHARS + 1), '\t"\\\x01' * READ_LIMIT_CHARS])
def test_cut_lines_round_trip_by_following_footers(line: str, ending: str) -> None:
    text = "intro\n" + line + "\nshort line\n" + line + ending
    offset = column = 1
    parts = []
    while True:
        window = read_window(text, offset=offset, column=column)
        parts.append(window.text)
        assert len(window.text) <= READ_LIMIT_CHARS
        assert escaped_chars(window.text) <= READ_LIMIT_ESCAPED_CHARS
        footer = window_footer(window)
        next_part = re.search(r"next offset (\d+)(?:, column (\d+))?", footer)
        if next_part is None:
            assert window.next_offset is None
            break
        offset = int(next_part[1])
        column = int(next_part[2] or 1)
    assert "".join(parts) == text


def test_final_cut_line_has_column_continuation() -> None:
    window = read_window("x" * (READ_LIMIT_CHARS + 1))
    assert window.line_cut
    assert window.next_offset == 1
    assert window.next_column == READ_LIMIT_CHARS + 1
    assert (
        window_footer(window) == f"[kb: line 1 of 1 shown, characters 1-{READ_LIMIT_CHARS} of {READ_LIMIT_CHARS + 1}; "
        f"next offset 1, column {READ_LIMIT_CHARS + 1}]"
    )
    assert read_window("x" * (READ_LIMIT_CHARS + 1), column=window.next_column).text == "x"


def test_column_continuation_runs_through_following_lines() -> None:
    window = read_window("first\nsecond\nthird\n", offset=2, limit=2, column=3)
    assert window.text == "cond\nthird\n"
    assert window.next_offset is None
    assert window_footer(window) == "[kb: lines 2-3 of 3 shown, starting at character 3]"


def test_prose_at_raw_limit_fits_whole() -> None:
    prose = 'The lead said, "The project ends Friday." More detail follows in the meeting record.\n'
    text = (prose * READ_LIMIT_CHARS)[:READ_LIMIT_CHARS]
    window = read_window(text)
    assert window.text == text
    assert window.next_offset is None
    assert not (window.line_cut)


def test_json_dense_lines_preserve_text_with_runtime_margin() -> None:
    text = ('\t"\\\x01' * 100 + "\n") * 500
    offset = 1
    parts = []
    while True:
        window = read_window(text, offset)
        result = window.text + "\n" + window_footer(window)
        wire_size = len(json.dumps({"result": result}, ensure_ascii=False))
        assert escaped_chars(window.text) <= READ_LIMIT_ESCAPED_CHARS
        assert len(window.text) <= READ_LIMIT_CHARS
        assert 50000 - wire_size > 2000
        assert not (window.line_cut)
        parts.append(window.text)
        if window.next_offset is None:
            break
        offset = window.next_offset
    assert "".join(parts) == text


@pytest.mark.parametrize("column", [0, -1, 5])
def test_invalid_column(column: int) -> None:
    with pytest.raises(ValueError, match="column"):
        read_window("one\ntwo\n", column=column)


@pytest.mark.parametrize("offset,limit", [(0, 0), (-1, 0), (1, -1), (4, 0)])
def test_invalid_arguments_name_line_count(offset: int, limit: int) -> None:
    with pytest.raises(ValueError, match="file has 3 lines"):
        read_window("one\ntwo\nthree\n", offset, limit)


def test_empty_file_invalid_offset_names_zero_lines() -> None:
    with pytest.raises(ValueError, match="file has 0 lines"):
        read_window("", offset=2)
