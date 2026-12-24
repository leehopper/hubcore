"""Archive an unreferenced subject in one hub publish."""

from __future__ import annotations

import fcntl
import posixpath
import re
import sqlite3
import string
import subprocess
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import closing, nullcontext
from dataclasses import dataclass, replace
from functools import cache
from pathlib import Path
from urllib.parse import unquote

from hubcore import queue, reader, retirement
from hubcore.activity import map_entry_prefix
from hubcore.layout import Subject, header_fields, header_list, subjects, topic_key
from hubcore.people_holds import pending
from hubcore.publish import git, repository_branch, write_commit, write_failure_detail
from hubcore.records import read_records
from hubcore.scope import retire_identifiers
from hubcore.settings import Settings
from hubcore.versions import git_bytes

_WIKI_LINK = re.compile(r"\[\[[^\]\r\n]+\]\]")
_MARKDOWN_LINK = re.compile(r"\]\(\s*|^[ \t]{0,3}\[[^\]\r\n]+\]:[ \t]*", re.MULTILINE)
_DESTINATION = re.compile(r"<([^<>\r\n]+)>|(\S+)")
_PARENS = re.compile(r"\\[\\()]|[()]")
_ESCAPE = re.compile(rf"\\([{re.escape(string.punctuation)}])")
_URI = re.compile(r"^(?:[\w+.-]+:|//)")


@dataclass(frozen=True)
class Archived:
    code: str
    uid: str
    detail: str = ""
    into: str = ""
    remove: tuple[str, ...] = ()
    retired: tuple[str, ...] = ()


def _markdown_destination(text: str) -> str:
    depth = 0
    for paren in _PARENS.finditer(text):
        if paren[0] == "(":
            depth += 1
        elif paren[0] == ")":
            if depth == 0:
                return text[: paren.start()]
            depth -= 1
    return text


def _link_names(text: str, origin: str) -> Iterator[str]:
    for match in _WIKI_LINK.finditer(text):
        yield match[0]
    for link in _MARKDOWN_LINK.finditer(text):
        match = _DESTINATION.match(text, link.end())
        if match is None:
            continue
        name = match[1] or _markdown_destination(match[2])
        name = unquote(_ESCAPE.sub(r"\1", name).split("#", 1)[0])
        if name and not _URI.match(name) and not name.startswith("/"):
            if origin:
                yield posixpath.normpath(posixpath.join(posixpath.dirname(origin), name))
            if not name.startswith(("./", "../")):
                yield name  # Vault links can also be written relative to the hub root.
    if text.startswith(("---\n", "---\r\n")) and (page := header_fields(text).get("page")):
        yield page


def _pages(folder: Path) -> Iterator[Path]:
    for path in folder.iterdir():
        if path.name.startswith(".") or path.name in {"pairing", "mcp-tokens"} or path.is_symlink():
            continue
        if path.is_dir():
            yield from _pages(path)
        elif path.suffix.lower() in retirement.PAGE_SUFFIXES and path.is_file():
            yield path


def _map_entry(lines: list[bytes], uid: str) -> bytes | None:
    prefix = map_entry_prefix(uid).encode()
    return next((line for line in lines if line.startswith(prefix)), None)


def _scan_references(
    settings: Settings,
    candidates: Mapping[str, Subject],
    known: dict[str, Subject],
    resolver: reader.Resolver,
    queued: sqlite3.Connection,
    map_lines: list[bytes],
) -> dict[str, Archived]:
    wanted = set(candidates)
    paths = {subject.path.resolve(): uid for uid, subject in candidates.items()}
    choices = "|".join(map(re.escape, candidates))
    uid_pattern = re.compile(rf"(?<![A-Z0-9])(?:{choices})(?![A-Z0-9])", re.I)
    blocked: dict[str, Archived] = {}

    @cache
    def linked_uids(name: str) -> frozenset[str]:
        return frozenset(
            uid for path in resolver.resolve(name).paths if (uid := paths.get((settings.root / path).resolve()))
        )

    def mentions(text: str) -> set[str]:
        return {found[0].upper() for found in uid_pattern.finditer(text)}

    def references(text: str, origin: str, *, include_mentions: bool = True) -> set[str]:
        found = mentions(text) if include_mentions else set()
        for name in _link_names(text, origin):
            found.update(linked_uids(name))
        return found

    def refuse(uids: set[str], code: str, detail: str) -> None:
        for uid in wanted & uids:
            blocked[uid] = Archived(code, uid, detail=detail)
        wanted.difference_update(uids)

    folders = (
        ((settings.root / settings.layout.records).resolve(), "record_reference"),
        ((settings.root / settings.layout.documents).resolve(), "document_reference"),
        *(((settings.root / folder).resolve(), "subject_reference") for folder in settings.layout.subjects),
    )
    for path in _pages(settings.root):
        if not wanted:
            return blocked
        origin = path.relative_to(settings.root).as_posix()
        resolved = path.resolve()
        own = paths.get(resolved, "")
        if origin == "map.md" or not resolved.is_relative_to(settings.root) or wanted == {own}:
            continue
        code = next((code for folder, code in folders if resolved.is_relative_to(folder)), "page_reference")
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except FileNotFoundError:
            continue  # An unlocked preview can overlap a page deletion.
        found = references(text, origin, include_mentions=code != "page_reference")
        if code != "page_reference":
            found.update(mentions(origin))
        found.discard(own)
        refuse(found, code, origin)

    @cache
    def record_topics(root: str) -> set[str]:
        return {topic_key(record.topic) for record in read_records(settings, root)}

    for uid in tuple(wanted):
        for root, title in candidates[uid].topics:
            if topic_key(title) in record_topics(root):
                refuse({uid}, "record_reference", f"topic {title} under {root}")
                break

    for uid in tuple(wanted):
        remaining = map_lines.copy()
        if own_line := _map_entry(remaining, uid):
            remaining.remove(own_line)
        if uid in references(b"".join(remaining).decode("utf-8"), "map.md"):
            refuse({uid}, "map_reference", "map.md")

    if wanted:
        for offer in pending(settings, known):
            for value in (offer.name, offer.source, offer.scope, *offer.keys, *offer.namesakes):
                refuse(references(value, ""), "offer_reference", offer.source)
            if not wanted:
                return blocked

    if wanted:
        for row in queued.execute(
            "SELECT * FROM source_versions WHERE state IN ('due', 'retrying', 'attention') OR reason = ?",
            (queue.FILED_FOR_SEARCH,),
        ):
            for value in row:
                if isinstance(value, str):
                    refuse(references(value, row["path"]), "queue_reference", row["source_id"])
            if not wanted:
                break
    return blocked


@dataclass(frozen=True)
class _Plan:
    result: Archived
    changes: Mapping[Path, bytes | None] | None = None
    message: str = ""


def _map_lines(settings: Settings) -> list[bytes]:
    try:
        return (settings.root / "map.md").read_bytes().splitlines(keepends=True)
    except FileNotFoundError:
        return []


def _plan_subject(settings: Settings, head: str, subject: Subject, lines: list[bytes]) -> _Plan:
    uid = subject.uid
    path = subject.path.relative_to(settings.root).as_posix()
    try:
        content = subject.path.read_bytes()
    except FileNotFoundError:
        return _Plan(Archived("uncommitted_subject", uid, detail=path))
    if subject.path.is_symlink() or git_bytes(settings.root, "show", f"{head}:{path}") != content:
        return _Plan(Archived("uncommitted_subject", uid, detail=path))
    # Read the lists explicitly to include folded header lines and refuse malformed lists.
    header = content.decode("utf-8")
    subject = replace(subject, aliases=header_list(header, "aliases"), retired=header_list(header, "retired"))
    identifiers = (
        *(f"key:{key}" for key in subject.keys),
        *(f"alias:{alias}" for alias in (*subject.aliases, subject.title)),
    )
    retired = retire_identifiers(subject, identifiers).retired
    changes: dict[Path, bytes | None] = {subject.path: None}
    remove = (path,)
    if own_line := _map_entry(lines, uid):
        lines.remove(own_line)
        changes[settings.root / "map.md"] = b"".join(lines)
        remove += ("map.md entry",)
    return _Plan(
        Archived("would_archive", uid, remove=remove, retired=retired),
        changes,
        retirement.subject_archive_message(uid, path, subject.type, retired),
    )


def _scan(
    settings: Settings,
    uids: Sequence[str],
    head: str,
    indexed: sqlite3.Connection,
    queued: sqlite3.Connection,
    archives: Callable[[], Mapping[str, retirement.ArchivedSubject]],
) -> list[_Plan]:
    known = subjects(settings)
    candidates: dict[str, Subject] = {}
    blocked: dict[str, Archived] = {}
    for uid in uids:
        subject = known.get(uid)
        if subject is None:
            blocked[uid] = Archived("unknown_subject", uid)
        elif subject.status == "folded":
            blocked[uid] = Archived("folded_subject", uid, into=subject.into)
        elif subject.status != "active" or subject.type == "root":
            blocked[uid] = Archived("protected_subject", uid)
        else:
            candidates[uid] = subject
    lines = _map_lines(settings)
    if candidates:
        resolver = reader.Resolver(settings, indexed, known=known, archives=archives, queue_db=queued)
        blocked.update(_scan_references(settings, candidates, known, resolver, queued, lines))
    return [
        _Plan(blocked[uid]) if uid in blocked else _plan_subject(settings, head, candidates[uid], lines) for uid in uids
    ]


def _publish(settings: Settings, plans: Sequence[_Plan]) -> list[Archived]:
    results = []
    failed = False
    for plan in plans:
        result = plan.result
        if plan.changes is None:
            results.append(result)
        elif failed:
            results.append(Archived("not_tried", result.uid))
        else:
            try:
                write_commit(settings, plan.changes, plan.message)
            except (OSError, ValueError, sqlite3.Error, subprocess.CalledProcessError) as error:
                failed = True
                results.append(Archived("write_failed", result.uid, detail=write_failure_detail(error)))
            else:
                results.append(replace(result, code="archived"))
    return results


def _open_existing(path: Path, mode: str) -> sqlite3.Connection:
    db = sqlite3.connect(f"{path.as_uri()}?mode={mode}", uri=True)
    db.row_factory = sqlite3.Row
    return db


def archive_subjects(settings: Settings, uids: Sequence[str], *, dry_run: bool = False) -> list[Archived]:
    ordered = tuple(dict.fromkeys(uids))
    mode = "ro" if dry_run else "rw"
    try:
        with nullcontext() if dry_run else (settings.state / "publish.lock").open("a+b") as lock:
            if lock is not None:
                fcntl.flock(lock, fcntl.LOCK_EX)
            if repository_branch(settings) != settings.branch:
                return [Archived("wrong_branch", uid) for uid in ordered]
            head = git(settings, "rev-parse", "HEAD")
            with (
                closing(_open_existing(settings.state / "queue.sqlite", mode)) as queued,
                closing(_open_existing(settings.state / "index.sqlite", mode)) as indexed,
            ):
                if not dry_run:
                    # Enqueue and index refresh also write without taking the publish lock.
                    queued.execute("BEGIN IMMEDIATE")
                    indexed.execute("BEGIN IMMEDIATE")
                plans = _scan(
                    settings, ordered, head, indexed, queued, lambda: retirement.archived_subjects(settings, head)
                )
                return [plan.result for plan in plans] if dry_run else _publish(settings, plans)
    except (OSError, ValueError, sqlite3.Error, subprocess.CalledProcessError) as error:
        detail = write_failure_detail(error)
        return [Archived("write_failed", uid, detail=detail) for uid in ordered]
