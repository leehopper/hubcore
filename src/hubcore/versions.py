"""What a new version of a source adds over the last version the librarian read.

A source that is rewritten in place keeps its older versions only in git history, so the earlier
text is found there by its content hash. Nothing is stored for it.
"""

from __future__ import annotations

import re
import sqlite3
import subprocess
from collections.abc import Sequence
from dataclasses import replace
from difflib import SequenceMatcher
from pathlib import Path

from hubcore import queue
from hubcore.layout import header_fields
from hubcore.settings import Settings

OPEN = "===== NEW: added or changed since the last version ====="
CLOSE = "===== END NEW ====="
HISTORY = 200
WITHHELD_TURN_MARKER = "its text is not kept"
WITHHELD_BODY = "Message withheld by the secret scan.\n"
MESSAGE_WITHHELD = "[Message withheld by the secret scan]"
CALENDAR_DESCRIPTION_WITHHELD = "(The description is withheld: the vault's secret scan flags it.)"
CLAUDE_TURN_WITHHELD = "[Turn withheld by the secret scan]"
MAIL_ATTACHMENTS_WITHHELD = "## Attachments withheld by the secret scan"
ATTACHMENT_FILENAME_WITHHELD = "(filename withheld)"
WITHHELD_ARTIFACTS_FIELD = "withheld_artifacts"
WITHHOLDING_PLACEHOLDERS = (
    WITHHELD_TURN_MARKER,
    WITHHELD_BODY.rstrip("\n"),
    MESSAGE_WITHHELD,
    CALENDAR_DESCRIPTION_WITHHELD,
    CLAUDE_TURN_WITHHELD,
    MAIL_ATTACHMENTS_WITHHELD,
    ATTACHMENT_FILENAME_WITHHELD,
)
# Above this many lines the comparison takes its faster, coarser path, which can only mark more as new.
EXACT_LINES = 5000
_TURN = re.compile(r"(?m)^### \d\d:\d\d (?P<speaker>[^\n]*)\[id (?P<id>[0-9a-f]{12})\]$")
_HEADER = re.compile(r"\A---\r?\n.*?^---(?:\r?\n|\Z)", re.S | re.M)
_TITLE = re.compile(r"(?m)^title:.*\n")
# A line that only separates or frames text carries nothing to record.
_FRAME = re.compile(r"[\s\-_=*#>|]*")


def body(text: str) -> str:
    """The text without its leading header, whose capture fields change on every version."""
    return _HEADER.sub("", text, count=1)


def withholding_marked(text: str) -> bool:
    header = header_fields(text)
    artifacts = header.get(WITHHELD_ARTIFACTS_FIELD, "")
    return (
        header.get("redacted") == "true"
        or re.fullmatch(r"\+?0*[1-9][0-9]*", artifacts) is not None
        or any(marker in text for marker in WITHHOLDING_PLACEHOLDERS)
    )


def git_bytes(root: Path, *args: str) -> bytes | None:
    try:
        result = subprocess.run(  # fixed git call inside the hub
            ["git", "-C", str(root), "--literal-pathspecs", *args],
            capture_output=True,
            check=False,
            timeout=60,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return result.stdout if result.returncode == 0 else None


def source_ids(settings: Settings, source: queue.Source, aliases: dict[str, str] | None = None) -> set[str]:
    if source.family != queue.DOCUMENT_TEXT:
        return {source.source_id}
    from hubcore import document_reads

    if aliases is None:
        aliases = document_reads.joined_sources(settings)
    live = aliases.get(source.source_id, source.source_id)
    return {live} | {key for key, target in aliases.items() if target == live}


def document_history(
    settings: Settings, db: sqlite3.Connection, source: queue.Source
) -> tuple[str | None, set[tuple[str, str]]]:
    """The last text read before this version, and the versions whose records its read is shown.

    A version read again is shown the later ones too, because their records are in the hub by then.
    """
    ids = source_ids(settings, source)
    rows = db.execute(
        "SELECT source_id, path, version, seen_at FROM source_versions "
        f"WHERE source_id IN ({','.join('?' for _ in ids)}) AND version != ? AND {queue.WAS_READ} "
        "ORDER BY seen_at DESC, settled_at DESC",
        (*ids, source.version, queue.UNREAD),
    ).fetchall()
    before = [row for row in rows if row["seen_at"] <= queue.utc_iso(source.seen_at)]
    shown = {(row["source_id"], row["version"]) for row in (rows if source.rereading else before)}
    if not before:
        return None, shown
    latest = replace(source, path=before[0]["path"], version=before[0]["version"])
    return cited_text(settings, latest), shown


def read_before(settings: Settings, db: sqlite3.Connection, source: queue.Source) -> str | None:
    """The text of the last version of this source that the librarian read, or None.

    None means the whole source is new to the hub: no earlier version was read, or its text is no
    longer in history. A version that was replaced before it was read does not count.
    """
    if source.family == queue.DOCUMENT_TEXT:
        return document_history(settings, db, source)[0]
    row = db.execute(
        "SELECT version FROM source_versions WHERE source_id = ? AND path = ? AND version != ? AND seen_at <= ? "
        f"AND (recapture = 1 OR ({queue.WAS_READ} AND reason != ?)) ORDER BY seen_at DESC, settled_at DESC LIMIT 1",
        (source.source_id, source.path, source.version, queue.utc_iso(source.seen_at), queue.UNREAD, queue.RECAPTURED),
    ).fetchone()
    if row is None:
        return None
    return text_at(settings, source.path, row["version"])


def working_bytes(path: Path) -> bytes | None:
    """Read the working file, if available."""
    try:
        return path.read_bytes()
    except OSError:
        return None


def _turns(text: str) -> list[tuple[str, bool, str]]:
    """Each turn's id, whether it is withheld, and its block. The text above the first turn has no id."""
    heads = list(_TURN.finditer(text))
    starts = [head.start() for head in heads] + [len(text)]
    turns = [("", False, text[: starts[0]])]
    for head, end in zip(heads, starts[1:], strict=True):
        block = text[head.start() : end]
        turns.append((head["id"], head["speaker"].startswith("withheld:") and WITHHELD_TURN_MARKER in block, block))
    return turns


def without_withheld(text: str, current: str) -> str:
    """An older version of a conversation, less the turns its current file withholds and a title it dropped."""
    now = _turns(current)
    markers = {identifier: block for identifier, withheld, block in now if withheld}
    if not markers:
        # The title can repeat words from a turn withheld on another day of the same chat.
        header = _HEADER.match(current)
        if header and header_fields(current).get("type") == "session-day" and not _TITLE.search(header[0]):
            return _HEADER.sub(lambda old: _TITLE.sub("", old[0]), text)
        return text
    present = {identifier for identifier, _, _ in now}
    # The old title can repeat words from a withheld turn.
    kept = [now[0][2]]
    hidden = False
    for identifier, _, block in _turns(text)[1:]:
        # A long turn's further parts leave the file with it, so they are in the older version alone.
        hidden = identifier in markers or (hidden and identifier not in present)
        if identifier in markers:
            kept.append(markers[identifier])
        elif not hidden:
            kept.append(block)
    return "".join(kept)


def cited_text(settings: Settings, source: queue.Source, *, working: bytes | None = None) -> str | None:
    """The exact cited version, using the working file or supplied snapshot when its hash matches.

    A turn withheld since then is left out, and so is a title taken off with one.
    """
    if source.family == queue.DOCUMENT_TEXT:
        content = queue.current_bytes(settings, source)
        return content.decode() if content is not None else None
    try:
        path = queue.source_path(settings, source.path)
    except ValueError:
        return None
    content = working if working is not None else working_bytes(path)
    if content is not None and queue.content_version(content) == source.version:
        return content.decode("utf-8", errors="replace")
    text = text_at(settings, source.path, source.version, history=None)
    if text is not None and content is not None:
        return without_withheld(text, content.decode("utf-8", errors="replace"))
    return text


def text_at(settings: Settings, path: str, version: str, *, history: int | None = HISTORY) -> str | None:
    """The text of one version of a source file, found in git by its content hash."""
    limit = () if history is None else (f"-n{history}",)
    commits = git_bytes(settings.root, "log", *limit, "--format=%H", "--", path)
    for commit in (commits or b"").decode().split():
        blob = git_bytes(settings.root, "show", f"{commit}:{path}")
        if blob is not None and queue.content_version(blob) == version:
            return blob.decode("utf-8", errors="replace")
    return None


def _plain(line: str) -> str:
    return line.replace("=====", "= = =") if OPEN in line or CLOSE in line else line


def _changes(earlier: str, latest: str) -> tuple[list[str], list[str], Sequence[tuple[str, int, int, int, int]]]:
    """Both texts as lines without their trailing space, and what turns the first into the second.

    The earlier text is a whole file and the latest is already without its header, so a re-rendered
    file is not a new version of its text.
    """
    old = [line.rstrip() for line in body(earlier).splitlines()]
    new = [line.rstrip() for line in latest.splitlines()]
    return old, new, SequenceMatcher(None, old, new, autojunk=len(new) > EXACT_LINES).get_opcodes()


def new_lines(earlier: str, latest: str) -> list[bool] | None:
    """For each line of the latest text, whether it was added or changed; None when nothing was."""
    _, new, changes = _changes(earlier, latest)
    flags = [False] * len(new)
    for tag, _, _, start, end in changes:
        if tag in {"insert", "replace"} and any(not _FRAME.fullmatch(line) for line in new[start:end]):
            flags[start:end] = [True] * (end - start)
    return flags if any(flags) else None


def replaced_text(earlier: str, latest: str) -> str:
    """The earlier lines the latest text no longer has, each run set apart by a line of three dots."""
    old, _, changes = _changes(earlier, latest)
    runs = (old[start:end] for tag, start, end, _, _ in changes if tag in {"delete", "replace"})
    return "\n...\n".join("\n".join(run) for run in runs if any(line.strip() for line in run))


def mark_parts(pieces: list[str], flags: list[bool]) -> list[str]:
    """The parts that hold a new line, each with its new runs between marks.

    The marks go in after the text is cut, so no cut can split one, and a line cut in two is new
    in both parts. A source line that looks like a mark is changed so it cannot pass for one: the
    text is whatever people wrote.
    """
    kept: list[str] = []
    line = 0
    for piece in pieces:
        out: list[str] = []
        inside = found = False
        for chunk in piece.splitlines(keepends=True):
            new = line < len(flags) and flags[line]
            if new != inside:
                out.append((OPEN if new else CLOSE) + "\n")
                inside = new
            found = found or new
            out.append(_plain(chunk))
            # A chunk with no line end was cut mid-line and goes on in the next part.
            line += len(chunk.splitlines()[0]) < len(chunk)
        if inside:
            out.append(("" if out[-1].endswith("\n") else "\n") + CLOSE + "\n")
        if found:
            kept.append("".join(out))
    return kept
