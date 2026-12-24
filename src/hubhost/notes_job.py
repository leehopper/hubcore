"""Capture the owner's Wispr scratchpad notes and offer their versions to the hub.

A failed detail fetch leaves the other notes eligible. A failed offer retries from the committed file.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import re
import sqlite3
import sys
from collections.abc import Mapping, Sequence
from contextlib import closing, nullcontext
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import yaml

from hubcore import queue
from hubcore.queue import content_version
from hubcore.settings import Settings, SettingsError, load
from hubhost.capture_settings import adapter_table, read_capture_bin_dir
from hubhost.hub_meetings import title_keys
from hubhost.hub_thread import (
    Version,
    Writer,
    dated_file,
    dry_writer,
    held_files,
    locked_writer,
    one_line,
)
from hubhost.offers import offer
from hubhost.vault_commit import GITLEAKS_CONFIG, held, secret_findings
from hubhost.wispr_client import (
    CONTENT_CHARS,
    PAGE_SIZE,
    Client,
    IncompletePage,
    WisprClient,
    WisprError,
    continued_range,
    next_cursor,
    read_page,
)

SOURCE_PREFIX = "wispr-note:"
DAYS_BACK = 7
RAW_TREE = "raw/wispr-notes"
NOTE_ID = re.compile(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")


@dataclass(frozen=True)
class NoteRef:
    note_id: str
    title: str
    modified_at: datetime

    @classmethod
    def parse(cls, raw: Mapping, fallback: NoteRef | None = None) -> NoteRef:
        note_id = raw.get("id", raw.get("note_id", fallback.note_id) if fallback else None)
        if not isinstance(note_id, str) or not NOTE_ID.fullmatch(note_id):
            raise WisprError("scratchpad note has no usable id")
        title = raw.get("title", fallback.title if fallback else "")
        if title is not None and not isinstance(title, str):
            raise WisprError(f"scratchpad note {note_id} has an invalid title")
        modified = raw.get("modified_at")
        if "modified_at" not in raw and fallback:
            return cls(note_id, title or "", fallback.modified_at)
        try:
            if isinstance(modified, str):
                timestamp = datetime.fromisoformat(modified)
                if timestamp.tzinfo is not None:
                    return cls(note_id, title or "", timestamp)
        except ValueError as error:
            raise WisprError(f"scratchpad note {note_id} has an invalid modified_at") from error
        raise WisprError(f"scratchpad note {note_id} has no offset timestamp")


@dataclass(frozen=True)
class Note:
    ref: NoteRef
    text: str


@dataclass
class Result:
    listed: int = 0
    written: list[str] = field(default_factory=list)
    rows: list[dict] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class NotesSettings:
    days_back: int
    raw_tree: str
    bin_dir: str | None


def read_notes_settings(settings: Settings) -> NotesSettings:
    table = adapter_table(settings.extra, "notes")
    days_back = table.get("days_back", DAYS_BACK)
    if type(days_back) is not int or days_back < 0:
        raise SettingsError("[notes] days_back: expected a nonnegative integer")
    value = table.get("raw_tree", RAW_TREE)
    if not isinstance(value, str) or not value.strip():
        raise SettingsError("[notes] raw_tree: expected a relative folder under hub.root")
    tree = Path(value)
    target = (settings.root / tree).resolve()
    if (
        tree.is_absolute()
        or ".." in tree.parts
        or not tree.parts
        or tree.parts[0] == ".git"
        or target == settings.root
        or not target.is_relative_to(settings.root)
        or target.is_relative_to(settings.root / ".git")
    ):
        raise SettingsError("[notes] raw_tree: expected a relative folder under hub.root")
    return NotesSettings(days_back, tree.as_posix(), read_capture_bin_dir(settings))


async def search(client: Client, since: datetime, until: datetime) -> list[NoteRef]:
    refs: dict[str, NoteRef] = {}
    cursors: set[str] = set()
    args = {"since": since.isoformat(), "until": until.isoformat(), "limit": PAGE_SIZE}

    def parse(page: dict) -> tuple[list[NoteRef], str | None]:
        listed = page.get("notes", page.get("scratchpad_notes"))
        if not isinstance(listed, list):
            raise IncompletePage("incomplete scratchpad search response")
        try:
            return [NoteRef.parse(row) for row in listed], next_cursor(page, cursors)
        except WisprError as error:
            raise IncompletePage(error.label) from None

    while True:
        listed, cursor = await read_page(client, "search_scratchpad_notes", args, parse)
        for ref in listed:
            if ref.note_id not in refs or ref.modified_at > refs[ref.note_id].modified_at:
                refs[ref.note_id] = ref
        if cursor is None:
            return list(refs.values())
        cursors.add(cursor)
        args["cursor"] = cursor


async def fetch(client: Client, ref: NoteRef) -> Note:
    parts: list[str] = []
    offset = 0

    def parse(reply: dict) -> tuple[NoteRef, str, int | None]:
        raw = reply.get("note", reply.get("scratchpad_note", reply))
        if not isinstance(raw, Mapping) or not isinstance(raw.get("content"), str):
            raise IncompletePage("scratchpad detail has no text content")
        try:
            current = NoteRef.parse(raw, ref)
        except WisprError as error:
            raise IncompletePage(error.label) from None
        if current.note_id != ref.note_id or (parts and current.modified_at != ref.modified_at):
            raise WisprError("note changed during fetch")
        chunk, following = continued_range(raw["content"])
        return current, chunk, following

    while True:
        ref, chunk, next_offset = await read_page(
            client,
            "get_scratchpad_note",
            {
                "note_id": ref.note_id,
                "view_content": {"start_char": offset, "char_limit": CONTENT_CHARS},
            },
            parse,
            view="view_content",
        )
        if next_offset is None:
            parts.append(chunk)
            return Note(ref, "".join(parts))
        if next_offset <= offset:
            raise WisprError("content pagination did not advance")
        # The continuation offset excludes the separator before the marker.
        parts.append(chunk[: next_offset - offset])
        offset = next_offset


def render(note: Note) -> str:
    header = {
        "type": "wispr-note",
        "source_id": SOURCE_PREFIX + note.ref.note_id,
        "note_id": note.ref.note_id,
        "title": note.ref.title,
    }
    dumped = yaml.safe_dump(header, sort_keys=False, allow_unicode=True, width=1000)
    return f"---\n{dumped}---\n\n{note.text}" + ("" if note.text.endswith("\n") else "\n")


def note_row(note: Note, relative: str, data: bytes, day: date, scopes: Sequence[str]) -> dict:
    return {
        "family": "note",
        "source_id": SOURCE_PREFIX + note.ref.note_id,
        "path": relative,
        "context": "\n".join(("kind: Wispr scratchpad note", f"date: {day}", f"title: {one_line(note.ref.title)}")),
        "keys": title_keys(note.ref.title, scopes),
        "fingerprint": content_version(data),
    }


def write_notes(vault: Path, due: dict[str, str], writer: Writer, result: Result, bin_dir: str | None) -> None:
    flagged = secret_findings(list(due.values()), vault / GITLEAKS_CONFIG, bin_dir=bin_dir)
    files: list[tuple[str, bytes]] = []
    for at, (relative, text) in enumerate(due.items()):
        if at in flagged:
            result.problems.append(f"{relative} was withheld by the secret scan")
        else:
            files.append((relative, text.encode("utf-8")))
    if not files:
        return
    version = Version(tuple(files), (), f"wispr-notes-raw: {len(files)} notes")
    committed = writer(vault, version)
    if not committed.ok:
        said = committed.said or committed.reason
        result.problems.append(f"notes were not committed: {said[-200:]}")
    else:
        result.written = [relative for relative, _ in files]


def capture(
    vault: Path, notes: list[Note], zone: ZoneInfo, scopes: Sequence[str], writer: Writer, config: NotesSettings
) -> Result:
    """Write changed notes, returning rows for the versions now on disk or planned by the dry writer."""
    result = Result(listed=len(notes))
    vault = vault.resolve()
    known = held_files(vault, config.raw_tree)
    due: dict[str, str] = {}
    for note in notes:
        if not note.text.strip():
            continue
        day = note.ref.modified_at.astimezone(zone).date()
        relative = dated_file(config.raw_tree, day, note.ref.note_id, known)
        file = vault / relative
        if file.resolve() != file:
            result.problems.append(f"{relative} crosses a symlink")
            continue
        text = render(note)
        data = text.encode("utf-8")
        if not file.is_file() or data != file.read_bytes():
            due[relative] = text
        result.rows.append(note_row(note, relative, data, day, scopes))
    if due:
        write_notes(vault, due, writer, result, config.bin_dir)
        rejected = due.keys() - set(result.written)
        result.rows = [row for row in result.rows if row["path"] not in rejected]
    return result


def unqueued(settings: Settings, rows: list[dict]) -> list[dict]:
    """Keep versions the core has yet to queue, including files left by a failed offer."""
    if not rows or not (settings.state / "queue.sqlite").is_file():
        return rows
    try:
        with closing(queue.open_db(settings, readonly=True)) as db:
            return [row for row in rows if queue.get(db, row["source_id"], row["fingerprint"]) is None]
    except sqlite3.Error as error:
        raise RuntimeError(f"the hub's note versions could not be read: {error}") from error


async def run(
    client: Client, settings: Settings, settings_path: Path, *, since: date | None = None, dry_run: bool = False
) -> Result:
    config = read_notes_settings(settings)
    publish_lock = settings.state / "publish.lock"
    writer = dry_writer if dry_run else locked_writer(publish_lock, bin_dir=config.bin_dir)
    # A manual catch-up and the daily job must not race for a note's first path or queue version.
    with nullcontext() if dry_run else held(settings.state / "hub-notes.lock"):
        now = datetime.now(settings.timezone)
        start = now - timedelta(days=config.days_back)
        if since:
            start = min(start, datetime.combine(since, time.min, settings.timezone))
        refs = await search(client, start, now)
        notes: list[Note] = []
        problems: list[str] = []
        for ref in refs:
            try:
                notes.append(await fetch(client, ref))
            except WisprError as error:
                if error.stop_run:
                    raise
                reason = " ".join(str(error).split())
                problems.append(f"scratchpad note {ref.note_id} fetch failed: {reason}")
        result = capture(settings.root, notes, settings.timezone, settings.scopes, writer, config)
        result.listed = len(refs)
        result.problems.extend(problems)
        result.rows = unqueued(settings, result.rows)
        if (
            not dry_run
            and result.rows
            and (problem := offer(Path(sys.executable).with_name("hub"), settings_path, result.rows))
        ):
            result.problems.append(f"notes were not queued for the hub: {problem}")
        return result


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="hub-notes", description=__doc__)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--settings", type=Path, default=os.environ.get("HUB_SETTINGS") or None)
    parser.add_argument("--since", type=date.fromisoformat)
    args = parser.parse_args(argv)
    try:
        if args.settings is None:
            raise SettingsError("no settings file; pass --settings or set HUB_SETTINGS")
        settings_path = args.settings.resolve()
        settings = load(settings_path)
        if settings.meetings is None:
            raise SettingsError("configure [meetings] to select the Wispr gateway")
        client = WisprClient.for_profile(settings.meetings.wispr_profile)
        result = asyncio.run(run(client, settings, settings_path, since=args.since, dry_run=args.dry_run))
    except (OSError, ValueError, KeyError, RuntimeError, OverflowError, WisprError) as error:
        result = Result(problems=[" ".join(str(error).split())[-200:]])
    for problem in result.problems:
        print(f"hub-notes: {problem}")
    if args.dry_run and (not result.problems or result.written or result.rows):
        print(
            f"hub-notes dry run: listed {result.listed}, would write {len(result.written)} and offer {len(result.rows)}"
        )
        for path in result.written:
            print(f"write {path}")
        for row in result.rows:
            print(f"offer {row['source_id']} {row['fingerprint']} {row['path']}")
    return 1 if result.problems else 0


if __name__ == "__main__":
    sys.exit(main())
