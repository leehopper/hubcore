"""Shared steps for adapters that capture a rewritten hub source.

A thread file lists the messages it holds in its header; a version is written in one commit under
the hub's publish lock, and a key is kept only when it settles a scope the hub already has.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from pathlib import Path

import yaml

from hubcore.layout import subjects
from hubcore.scope import Key, scope_named
from hubcore.settings import Settings, load
from hubhost.artifact_state import Capture
from hubhost.process import one_line as one_line
from hubhost.vault_commit import Committed, commit_files


def held_files(vault: Path, tree: str) -> dict[str, str]:
    """Each dated source file by id. A source keeps the day it was first captured under."""
    return {file.stem: file.relative_to(vault).as_posix() for file in sorted((vault / tree).glob("*/*/*/*.md"))}


def dated_file(tree: str, day: date, source_id: str, held: dict[str, str]) -> str:
    return held.get(source_id) or f"{tree}/{day:%Y/%m/%d}/{source_id}.md"


# The keys, of those given, that already settle a scope; raises RuntimeError when it cannot tell.
Settles = Callable[[list[str]], list[str]]


def core_settles(settings: Path | Settings) -> Settles:
    """Ask the hub core which keys settle a scope it already has.

    The core makes a new scope from a named key that settles none, and an adapter must never do that.
    """

    def settles(keys: list[str]) -> list[str]:
        if not keys:
            return []
        try:
            known = subjects(settings if isinstance(settings, Settings) else load(settings.resolve()))
            return [key for key in keys if scope_named(known, Key(*key.split("=", 1)))]
        except Exception as error:
            raise RuntimeError(f"the core's scope read failed: {str(error)[-200:]}") from error

    return settles


def read_header(path: Path) -> dict:
    """A captured file's header fields, or none when it has no readable header.

    Reads only as far as the header's closing line: an extract's body can be megabytes.
    """
    with path.open(encoding="utf-8", errors="replace") as stream:
        first = stream.readline()
        if not first.startswith("---"):
            return {}
        lines = [first[3:]]
        for line in stream:
            if line.startswith("---"):
                break
            lines.append(line)
        else:
            return {}
    try:
        loaded = yaml.safe_load("".join(lines))
    except yaml.YAMLError:
        return {}
    return loaded if isinstance(loaded, dict) else {}


def held_message_rows(vault: Path, relative: str) -> list[dict]:
    """The thread file's message entries, including any with withheld content."""
    path = vault / relative
    if not path.is_file():
        return []
    rows = read_header(path).get("messages")
    return [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []


def held_messages(vault: Path, relative: str) -> list[str]:
    """The message ids the thread file in the vault already holds, oldest first."""
    return [str(row.get("id")) for row in held_message_rows(vault, relative)]


@dataclass(frozen=True)
class Version:
    """One thread version to write: files to commit, originals to keep, the commit message."""

    files: tuple[tuple[str, bytes], ...]
    originals: tuple[tuple[str, bytes | Path], ...]
    message: str


Writer = Callable[[Path, Version], Committed]


def dry_writer(vault: Path, version: Version) -> Committed:
    del vault, version
    return Committed()


def locked_writer(publish_lock: Path, *, bin_dir: str | None) -> Writer:
    """A writer that keeps each original, then commits the thread and its extracts in one commit.

    A refused commit puts every file back as it was, so the version stays due for the next run.
    """

    def write(vault: Path, version: Version) -> Committed:
        return commit_files(
            vault, version.files, version.message, publish_lock, originals=version.originals, bin_dir=bin_dir
        )

    return write


@dataclass(frozen=True)
class Output:
    """Where a run's thread versions go, and which of their keys the hub already knows."""

    writer: Writer
    settles: Settles
    capture: Capture | None = None
