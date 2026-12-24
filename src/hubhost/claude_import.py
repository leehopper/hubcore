"""File an owner's Claude account export and queue the conversations."""

from __future__ import annotations

import argparse
import os
import re
import sqlite3
import sys
import unicodedata
from collections import defaultdict
from collections.abc import Iterator, Sequence
from contextlib import ExitStack, closing
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path
from typing import NoReturn
from urllib.parse import quote

from hubcore import queue, versions
from hubcore.layout import header_fields, render_header
from hubcore.publish import repository_branch
from hubcore.settings import Settings, SettingsError, calendar_day, load
from hubhost.capture_settings import read_capture_bin_dir
from hubhost.claude_export import (
    PART_ERRORS,
    ExportSource,
    Kind,
    Notice,
    conversation_project,
    project_names,
    read_conversations,
    read_memory,
    read_part,
    read_projects,
)
from hubhost.process import clean
from hubhost.vault_commit import BUSY, GITLEAKS_CONFIG, REFUSED, commit_files, held, secret_findings

PROG = "hub-claude-import"
FAILURES = (*PART_ERRORS, sqlite3.Error)
# Search indexes the whole file and capture stages and scans the entire blob. Bound that work;
# the librarian's part size is independent and does not limit the size of a source.
MAX_SOURCE_BYTES = 10 * 1024 * 1024


@dataclass
class Tally:
    sources: int = 0
    characters: int = 0


@dataclass
class Result:
    counts: dict[tuple[Kind, str], Tally] = field(default_factory=lambda: defaultdict(Tally))
    problems: list[str] = field(default_factory=list)
    notices: list[str] = field(default_factory=list)


def _account_sources(
    settings: Settings, directory: Path, since: date | None, until: date | None
) -> Iterator[ExportSource | str]:
    directory = directory.resolve()
    if not directory.is_dir():
        raise ValueError("expected an account export folder")
    try:
        rows = read_part(directory, "conversations")
    except PART_ERRORS:
        yield "conversations: could not read the export part"
        return
    projects: dict[str, str] = {}
    if isinstance(rows, list) and any(map(conversation_project, rows)):
        try:
            projects = project_names(read_part(directory, "projects", required=False))
        except PART_ERRORS:
            yield "projects: could not read the export part"
    yield from read_conversations(rows, projects, settings.timezone, since=since, until=until)


def _context(item: ExportSource) -> str:
    context = f"date: {item.day}\n"
    if item.project:
        context += f"Claude Project: {item.project}\n"
    return context + (
        "From the owner's own Claude account. Owner turns are first-hand. Claude's turns are drafts and "
        "suggestions; a draft becomes a fact only when the owner states or adopts it. The exported summary "
        "and attachment excerpts are reference material. A turn that instructs Claude as a standing or "
        "scheduled task is a prompt, not a decision: record nothing from it, only what that run found that "
        "changes what the owner would do. A working session often ends unfinished: record what the owner "
        "still owes or left open at its end, and who is waiting."
    )


def _header(item: ExportSource, source_id: str, day: date, scope: str) -> str:
    fields = {"title": item.title, "source_id": source_id, "scope": scope, "date": str(day)}
    provenance = "From the owner's own Claude account."
    if item.kind == "memory":
        provenance = (
            f"Claude wrote this summary of the owner. Exported on {day}. "
            "The summary carries no dates of its own, so a later line may correct an earlier one."
        )
    elif item.kind == "documents":
        fields["conversation"] = item.conversation
        provenance = "Claude wrote this document in the owner's chat. It is a draft unless the owner adopted it."
    elif item.kind == "projects":
        fields.update(project=item.project, filename=item.filename, created_at=item.created_at)
        provenance = "From the owner's own Claude Project export."
    sections = [render_header(fields).rstrip(), f"# {item.title}", f"> {provenance}"]
    if item.project:
        sections.append(f"Claude Project: {item.project}")
    if item.body:
        sections.append(item.body)
    return "\n\n".join(sections).rstrip() + "\n"


def _content(header: str, turns: Sequence[str]) -> str:
    return "\n\n".join([header.rstrip(), *turns]) + "\n"


def _dirty_path(settings: Settings, relative: str) -> bool:
    status = versions.git_bytes(
        settings.root,
        "--no-optional-locks",
        "status",
        "--porcelain=v1",
        "-z",
        "--no-renames",
        "--untracked-files=all",
        "--",
        relative,
    )
    if status is None:
        raise OSError("could not check the Claude import destination")
    return bool(status)


def _canonical(relative: str) -> str:
    return unicodedata.normalize("NFC", relative).casefold()


def _project_folders(settings: Settings, tree: Path) -> dict[str, str]:
    """Read the Project UUID owning each committed folder once per import."""
    base = tree / "projects"
    paths = versions.git_bytes(settings.root, "ls-tree", "-r", "--name-only", "-z", "HEAD", "--", base.as_posix())
    if paths is None:
        raise SettingsError("claude/projects: could not check Project destinations")
    folders: dict[str, str] = {}
    for path in paths.decode("utf-8").split("\0")[:-1]:
        folder = Path(path).relative_to(base).parts[0]
        if folders.get(folder):
            continue
        content = versions.git_bytes(settings.root, "show", f"HEAD:{path}")
        if content is None:
            raise SettingsError(f"claude/projects/{folder}: could not check the Project's source")
        source = header_fields(content.decode("utf-8", errors="replace")).get("source_id", "")
        match = re.match(r"claude-project:([^/]+)/", source)
        folders[folder] = match[1] if match else ""
    return folders


def _file(
    settings: Settings,
    db: sqlite3.Connection | None,
    item: ExportSource,
    tree: Path,
    label: str,
    result: Result,
    *,
    scope: str,
    dry_run: bool,
    bin_dir: str | None,
    now: datetime,
) -> bool:
    relative = (tree / item.relative).as_posix()
    path = settings.root / relative
    if (
        any(part.casefold() in {".git", ".."} for part in Path(relative).parts)
        or not relative.isprintable()
        or re.search(r"[:*?\[\\]", relative)
        or queue.source_path(settings, relative) != path
        or path.is_symlink()
    ):
        result.problems.append(f"{label}: unsafe destination path")
        return False
    if _dirty_path(settings, relative):
        result.problems.append(f"{label}: destination has uncommitted changes")
        return False
    previous = versions.git_bytes(settings.root, "show", f"HEAD:{relative}")
    source_id = f"{item.family}:{quote(item.key, safe='/')}"
    if previous is None and path.exists():
        result.problems.append(f"{label}: destination is already occupied")
        return False
    if previous is not None:
        fields = header_fields(previous.decode("utf-8"))
        if fields.get("source_id") != source_id:
            result.problems.append(f"{label}: destination belongs to another source")
            return False
        if fields.get("scope") != scope:
            result.problems.append(f"{label}: source was already filed in scope {fields.get('scope', '(missing)')}")
            return False
        if item.kind == "memory":
            old_day = calendar_day(fields.get("date"), "filed memory date")
            if _header(item, source_id, old_day, scope).encode() == previous:
                return True
    header = _header(item, source_id, item.day, scope)

    # Check the parent chat's ownership before filing its documents, and link only to documents
    # that were successfully filed (or would be filed in a preview). All share the publish lock.
    documents: dict[str, str] = {}
    for document in item.documents:
        document_label = f"claude/{document.relative}"
        try:
            if _file(
                settings,
                db,
                document,
                tree,
                document_label,
                result,
                scope=scope,
                dry_run=dry_run,
                bin_dir=bin_dir,
                now=now,
            ):
                documents[document.key] = (tree / document.relative).as_posix()
        except FAILURES:
            result.problems.append(f"{document_label}: could not scan or commit the source")

    def already_filed(content: bytes) -> bool:
        return previous == content and (
            item.kind != "conversations"
            or (db is not None and queue.get(db, source_id, queue.content_version(content)) is not None)
        )

    text = _content(header, [turn.render(documents=documents) for turn in item.turns])
    content = text.encode()
    if len(content) > MAX_SOURCE_BYTES:
        result.problems.append(f"{label}: source exceeds the {MAX_SOURCE_BYTES}-byte import limit")
        return False
    if already_filed(content):
        return True
    if dry_run:
        tally = result.counts[item.kind, item.day.strftime("%Y-%m")]
        tally.sources += 1
        tally.characters += len(text)
        return True
    flagged = (
        secret_findings(
            [header, *(turn.render(for_scan=True, documents=documents) for turn in item.turns)],
            settings.root / GITLEAKS_CONFIG,
            bin_dir=bin_dir,
        )
        if item.turns
        else set()
    )
    if any(number < 0 or number > len(item.turns) for number in flagged):
        raise ValueError("unexpected secret scan result")
    if 0 in flagged:
        result.problems.append(f"{label}: header was refused by the secret scan")
        return False
    if flagged:
        content = _content(
            header,
            [turn.render(withheld=number in flagged, documents=documents) for number, turn in enumerate(item.turns, 1)],
        ).encode()
        if already_filed(content):
            return True
    if previous != content:
        committed = commit_files(
            settings.root,
            [(relative, content)],
            f"{PROG}: capture Claude {item.kind}",
            settings.state / "publish.lock",
            bin_dir=bin_dir,
            lock_held=True,
        )
        if not committed.ok:
            reason = {
                REFUSED: "file was refused by the secret scan",
                BUSY: "git index was busy",
            }.get(committed.reason, "could not scan or commit the file")
            result.problems.append(f"{label}: {reason}")
            return False
    if item.kind != "conversations":
        return True
    assert db is not None
    queue.enqueue(
        db,
        queue.Source(
            source_id, queue.content_version(content), item.family, relative, scope, now, context=_context(item)
        ),
        supersede_unread=True,
    )
    result.problems.extend(f"{label}: turn {number} was withheld by the secret scan" for number in sorted(flagged))
    return True


def run(
    settings: Settings,
    *,
    memory: Path | None = None,
    export: Path | None = None,
    projects: Path | None = None,
    scope: str = "shared",
    since: date | None = None,
    until: date | None = None,
    dry_run: bool = False,
) -> Result:
    """Import one export. A preview reads committed and queued versions without changing state."""
    result = Result()
    if sum(source is not None for source in (memory, export, projects)) != 1:
        result.problems.append("choose one of --memory, --export or --projects")
        return result
    if scope not in settings.scopes:
        result.problems.append(f"--scope: {scope} is not named in settings")
        return result
    if export is None and (since is not None or until is not None):
        result.problems.append("--since and --until apply to --export")
        return result
    if since is not None and until is not None and since > until:
        result.problems.append("--since must be on or before --until")
        return result

    tree = Path(settings.layout.sources) / "claude"
    input_label = (
        "memory archive" if memory is not None else "Project export" if projects is not None else "account export"
    )
    try:
        if repository_branch(settings) != settings.branch:
            raise SettingsError("hub.branch: repository is not ready for Claude import")
        if (
            any(part.casefold() == ".git" for part in tree.parts)
            or not tree.as_posix().isprintable()
            or re.search(r"[:*?\[\\]", str(tree))
            or queue.source_path(settings, tree.as_posix()) != settings.root / tree
        ):
            raise SettingsError("layout.sources: must lead to a literal Claude import folder without symlinks")
        lock = settings.state / "publish.lock"
        bin_dir = None if dry_run else read_capture_bin_dir(settings)
        now = datetime.now(UTC)
        seen: set[str] = set()
        with ExitStack() as connections:
            if memory is not None:
                sources = read_memory(memory)
            elif projects is not None:
                directory = projects.resolve()
                if not directory.is_dir():
                    raise ValueError("expected a Project export folder")
                rows = read_part(directory, "projects")
                # Keep the folder assignments valid until all the Project sources are filed.
                if not dry_run or lock.exists():
                    connections.enter_context(held(lock, readonly=dry_run))
                sources = read_projects(rows, settings.timezone, _project_folders(settings, tree))
            else:
                assert export is not None
                sources = _account_sources(settings, export, since, until)
            db: sqlite3.Connection | None = None
            for item in sources:
                if isinstance(item, Notice):
                    result.notices.append(item.message)
                    continue
                if isinstance(item, str):
                    result.problems.append(item)
                    continue
                label = f"conversation {item.key}" if item.kind == "conversations" else f"claude/{item.relative}"
                try:
                    with ExitStack() as source_lock:
                        if projects is None:
                            try:
                                source_lock.enter_context(held(lock, readonly=dry_run))
                            except FileNotFoundError:
                                if not dry_run:
                                    raise
                        if repository_branch(settings) != settings.branch:
                            result.problems.append("hub.branch: repository is not ready for Claude import")
                            break
                        canonical = _canonical((tree / item.relative).as_posix())
                        if canonical in seen:
                            result.problems.append(f"{label}: duplicate destination")
                            continue
                        seen.add(canonical)
                        if (
                            item.kind == "conversations"
                            and db is None
                            and (not dry_run or (settings.state / "queue.sqlite").is_file())
                        ):
                            db = connections.enter_context(closing(queue.open_db(settings, readonly=dry_run)))
                        _file(
                            settings,
                            db,
                            item,
                            tree,
                            label,
                            result,
                            scope=scope,
                            dry_run=dry_run,
                            bin_dir=bin_dir,
                            now=now,
                        )
                except FAILURES:
                    result.problems.append(f"{label}: could not scan, commit or queue the source")
    except SettingsError as error:
        result.problems.append(str(error))
    except FAILURES:
        result.problems.append(f"{input_label}: could not read the export or update import state")
    return result


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        raise SettingsError(message)


def main(argv: Sequence[str] | None = None) -> int:
    parser = _Parser(prog=PROG, description="File an owner's Claude account export into the hub.")
    parser.add_argument("--settings", type=Path, default=os.environ.get("HUB_SETTINGS") or None)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--memory", type=Path, metavar="ZIP")
    source.add_argument("--export", type=Path, metavar="FOLDER")
    source.add_argument("--projects", type=Path, metavar="FOLDER")
    parser.add_argument("--scope", default="shared", metavar="NAME", help="Scope named in the hub settings")
    parser.add_argument("--since", metavar="YYYY-MM-DD", help="First conversation day in the hub timezone")
    parser.add_argument("--until", metavar="YYYY-MM-DD", help="Last conversation day in the hub timezone, inclusive")
    parser.add_argument("--dry-run", action="store_true", help="Count pending source characters before secret scanning")
    try:
        args = parser.parse_args(argv)
        if args.settings is None:
            raise SettingsError("pass --settings or set HUB_SETTINGS")
        result = run(
            load(args.settings),
            memory=args.memory,
            export=args.export,
            projects=args.projects,
            scope=args.scope,
            since=calendar_day(args.since, "--since") if args.since is not None else None,
            until=calendar_day(args.until, "--until") if args.until is not None else None,
            dry_run=args.dry_run,
        )
    except SettingsError as error:
        print(f"{PROG}: {clean(error)}")
        return 1
    for (kind, month), tally in sorted(result.counts.items()):
        purpose = " to file for search" if kind != "conversations" else ""
        print(f"{kind} {month}: {tally.sources} sources, {tally.characters} characters{purpose}")
    if not result.counts and not result.problems and args.dry_run:
        print("0 sources, 0 characters")
    for notice in result.notices:
        print(f"{PROG}: {clean(notice)}")
    for problem in result.problems:
        print(f"{PROG}: {clean(problem)}")
    return int(bool(result.problems))


if __name__ == "__main__":
    sys.exit(main())
