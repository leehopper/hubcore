"""How work filed under a root becomes a subject of its own.

A topic is the title a record under a root carries. It is read from the root's records, so it
has no store. A topic that keeps recurring grows into a subject, and its records stay where they are.
"""

from __future__ import annotations

import fcntl
import sqlite3
import subprocess
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass, replace
from datetime import date, timedelta
from pathlib import Path

from hubcore import queue
from hubcore.activity import ACTIVE as ACTIVE
from hubcore.activity import latest_day, map_content, write_map
from hubcore.layout import (
    Subject,
    bind_topics,
    filing_refusal,
    identifier_key,
    subjects,
    topic_key,
    update_subject_header,
    write_subject,
)
from hubcore.people_holds import reconcile
from hubcore.publish import commit_files, git, repository_branch, write_commit, write_failure_detail
from hubcore.reader import timeline
from hubcore.records import Record, read_records
from hubcore.scope import Key, scope_named, scope_slug
from hubcore.settings import Settings

# A topic is decided on once this many sources on this many days have filed under it.
MIN_SOURCES, MIN_DAYS = 3, 2
# A topic with no record for this long is no longer offered for reuse. Its records stay under the root.
REUSE = timedelta(days=14)


@dataclass(frozen=True)
class Topic:
    root: str
    title: str
    records: tuple[Record, ...]

    @property
    def sources(self) -> int:
        return len({record.source_id for record in self.records})

    @property
    def days(self) -> int:
        return len({record.day for record in self.records})

    @property
    def last(self) -> date:
        return max(record.day for record in self.records)

    @property
    def recurring(self) -> bool:
        return self.sources >= MIN_SOURCES and self.days >= MIN_DAYS


@dataclass(frozen=True)
class Growth:
    """One decision about topics: join an existing subject, or become a new one."""

    topics: tuple[tuple[str, str], ...]
    # The id of the subject that already covers this work. Empty for a new subject.
    into: str = ""
    title: str = ""
    about: str = ""
    kind: str = "project"
    # The scope of a new subject. Empty means the scope of the root the first topic sits under.
    # Work that sources of no settled scope filed under the wrong root names its real scope here.
    scope: str = ""
    # The work is for an outside party that has no scope yet, and the title names that party.
    party: bool = False


@dataclass(frozen=True)
class Grown:
    code: str
    subject: Subject | None = None


def open_topics(settings: Settings, window: timedelta | None = None) -> list[Topic]:
    """Topics under every root that no subject has taken, most recent first.

    With `window`, only topics that recent as of the hub's latest record day.
    """
    known = subjects(settings)
    taken = {(root, topic_key(title)) for subject in known.values() for root, title in subject.topics}
    found: list[Topic] = []
    for root in (s for s in known.values() if s.type == "root" and s.status == "active"):
        groups: dict[str, list[Record]] = {}
        for record in read_records(settings, root.uid):
            if record.topic and (root.uid, topic_key(record.topic)) not in taken:
                groups.setdefault(topic_key(record.topic), []).append(record)
        found += [Topic(root.uid, records[0].topic, tuple(records)) for records in groups.values()]
    latest = latest_day(settings) if window is not None else None
    if window is not None and latest is not None:
        found = [topic for topic in found if latest - topic.last <= window]
    return sorted(found, key=lambda topic: (topic.last, topic.title), reverse=True)


def _scope_of(db: sqlite3.Connection, record: Record, fallback: str, held: Subject) -> str:
    """The scope a record's source was offered with, or `fallback` when the queue no longer knows it.

    A source rebuilt after a lost queue keeps to the scope it was filed in, and one filed under a
    shared subject to shared subjects alone, which the empty scope stands for.
    """
    source = queue.get(db, record.source_id, record.version)
    if source is None:
        return fallback
    if source.scope == queue.RECOVERED:
        return "" if held.scope == "shared" else held.scope
    return source.scope


def source_scopes(settings: Settings, known: dict[str, Subject], topics: list[Topic]) -> set[str]:
    """The scopes of the sources that filed these topics, which decide where the topics may go.

    A source the queue no longer knows counts as its root's scope, the narrowest reading.
    """
    with closing(queue.open_db(settings)) as db:
        return {
            _scope_of(db, record, known[topic.root].scope, known[topic.root])
            for topic in topics
            for record in topic.records
        }


def _refusal(settings: Settings, known: dict[str, Subject], growth: Growth, from_scopes: set[str]) -> str:
    if growth.into:
        target = known.get(growth.into)
        if target is None or target.status != "active":
            return "unknown_subject"
        # A topic may join a subject only where every source that filed it could have filed.
        return next((code for scope in from_scopes if (code := filing_refusal(target, scope))), "")
    if growth.party:
        return "" if from_scopes == {"shared"} and scope_slug(growth.title) else "scope_mismatch"
    scope = _new_scope(known, growth)
    rooted = {s.scope for s in known.values() if s.type == "root" and s.status == "active"}
    # The empty scope may stay among shared subjects only.
    allowed = {scope, "shared", ""} if scope == "shared" else {scope, "shared"}
    if scope not in rooted or from_scopes - allowed or growth.kind not in settings.brief.kinds:
        return "scope_mismatch"
    return (
        "" if growth.title.strip() and growth.about.strip() and "|" not in growth.title + growth.about else "bad_title"
    )


def _new_scope(known: dict[str, Subject], growth: Growth) -> str:
    return growth.scope or known[growth.topics[0][0]].scope


def _target(known: dict[str, Subject], growth: Growth) -> Subject | None:
    """The existing subject the topics bind to, or None when the decision makes a new one."""
    if growth.into:
        return known[growth.into]
    # A party the hub already has a scope for joins that scope's root: one party, one scope.
    scope = scope_named(known, Key("", growth.title)) if growth.party else ""
    return next((s for s in known.values() if s.type == "root" and s.scope == scope and s.status == "active"), None)


def _make(settings: Settings, known: dict[str, Subject], growth: Growth) -> Subject:
    if growth.party:
        return write_subject(settings, growth.title, "root", scope_slug(growth.title), topics=growth.topics)
    scope = _new_scope(known, growth)
    return write_subject(settings, growth.title, growth.kind, scope, about=growth.about, topics=growth.topics)


def grow(settings: Settings, growth: Growth) -> Grown:
    """Apply one decision in one commit, or change nothing and say why."""
    with (settings.state / "publish.lock").open("a+b") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        known = subjects(settings)
        opened = {(t.root, topic_key(t.title)): t for t in open_topics(settings)}
        chosen = [opened.get((root, topic_key(title))) for root, title in growth.topics]
        topics = [topic for topic in chosen if topic is not None]
        if not topics or len(topics) != len(chosen):
            return Grown("unknown_topic")
        refusal = _refusal(settings, known, growth, source_scopes(settings, known, topics))
        if refusal:
            return Grown(refusal)
        target = _target(known, growth)
        # A party the hub already has resolves to its root, so these two checks follow the target, not the request.
        if target is not None and any(root == target.uid for root, _ in growth.topics):
            return Grown("same_root")
        records = [record for topic in topics for record in topic.records]
        if target is None and (
            len({r.source_id for r in records}) < MIN_SOURCES or len({r.day for r in records}) < MIN_DAYS
        ):
            return Grown("too_early")
        if repository_branch(settings) != settings.branch:
            return Grown("wrong_branch")
        try:
            subject = _write_commit(
                settings,
                [target.path] if target else [],
                lambda: bind_topics(target, growth.topics) if target else _make(settings, known, growth),
                lambda subject: f"subject: {subject.uid} from {len(growth.topics)} topics",
            )
        except (OSError, ValueError, subprocess.CalledProcessError):
            return Grown("write_failed")
        return Grown("grown", subject)


def _write_commit(
    settings: Settings,
    paths: list[Path],
    write: Callable[[], Subject],
    message: Callable[[Subject], str],
) -> Subject:
    """Write pages and the map, restoring both and resetting their index entries on failure. The lock is held."""
    map_path = settings.root / "map.md"
    pages = settings.root / settings.layout.subjects[0]
    existing = set(pages.glob("*.md"))
    before = {path: path.read_bytes() if path.exists() else None for path in [map_path, *paths]}
    try:
        subject = write()
        write_map(settings)
        made = set(pages.glob("*.md")) - existing
        commit_files(settings, list(dict.fromkeys((*before, *sorted(made)))), message(subject))
    except (OSError, ValueError, subprocess.CalledProcessError):
        made = set(pages.glob("*.md")) - existing
        for path in made:
            path.unlink()
        for path, content in before.items():
            if content is None:
                path.unlink(missing_ok=True)
            else:
                path.write_bytes(content)
        git(settings, "reset", "--", *(str(path.relative_to(settings.root)) for path in (*before, *made)))
        raise
    return subject


@dataclass(frozen=True)
class Folded:
    code: str


def _fold_scope_refusal(settings: Settings, known: dict[str, Subject], subject_id: str, target: Subject) -> str:
    with closing(queue.open_db(settings)) as db:
        # A source the queue no longer knows, filed under a shared subject, could be any scope's.
        # The empty scope stands for it: it may stay under shared subjects and go nowhere else.
        from_scopes = {
            _scope_of(
                db,
                r,
                held.scope if (held := known[r.subject]).scope != "shared" or held.type == "root" else "",
                held,
            )
            for r in timeline(settings, subject_id, date.min, date.max)
        }
    return next((code for scope in sorted(from_scopes) if (code := filing_refusal(target, scope))), "")


def _folded_into(known: dict[str, Subject], subject: Subject) -> list[Subject]:
    return [subject, *(s for s in known.values() if s.status == "folded" and s.into == subject.uid)]


def fold(settings: Settings, subject_id: str, into: str) -> Folded:
    """Fold one subject into another in one commit, or change nothing and say why."""
    with (settings.state / "publish.lock").open("a+b") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        known = subjects(settings)
        subject, target = known.get(subject_id), known.get(into)
        if subject is None or subject.status != "active" or subject.type in {"root", "person"}:
            return Folded("unknown_subject")
        if target is None or target.status != "active" or target.type == "person" or subject_id == into:
            return Folded("unknown_target")
        refusal = _fold_scope_refusal(settings, known, subject_id, target)
        if refusal:
            return Folded(refusal)
        if repository_branch(settings) != settings.branch:
            return Folded("wrong_branch")
        folded = _folded_into(known, subject)

        def write() -> Subject:
            for page in folded:
                page.path.write_bytes(update_subject_header(page, into=into))
            return subject

        try:
            _write_commit(
                settings,
                [s.path for s in folded],
                write,
                lambda _: f"subject: {subject_id} folded into {into}",
            )
        except (OSError, ValueError, subprocess.CalledProcessError):
            return Folded("write_failed")
        return Folded("folded")


@dataclass(frozen=True)
class Merged:
    code: str
    detail: str = ""
    into: str = ""


def _merge_person(subject: Subject, target: Subject) -> Subject:
    retired = {identifier_key(item): item for item in target.retired}
    # Where the pages disagree, keep the survivor's decision about the identifier.
    held = {identifier_key(f"key:{key}") for key in target.keys} | {
        f"alias:{alias.casefold()}" for alias in target.aliases
    }
    for item in subject.retired:
        match = identifier_key(item)
        if match not in held:
            retired.setdefault(match, item)
    keys = tuple(
        key for key in dict.fromkeys((*target.keys, *subject.keys)) if identifier_key(f"key:{key}") not in retired
    )
    names = subject.aliases
    title = subject.title.strip()
    if (
        "@" not in title
        and any(char.isalpha() for char in title)
        and title.casefold() != target.title.strip().casefold()
    ):
        names = (*names, title)
    aliases: dict[str, str] = {}
    for alias in (*target.aliases, *names):
        match = alias.casefold()
        if f"alias:{match}" not in retired:
            aliases.setdefault(match, alias)
    return replace(
        target,
        keys=keys,
        aliases=tuple(aliases.values()),
        retired=tuple(retired.values()),
        org=target.org or subject.org,
    )


def merge_people(settings: Settings, subject_id: str, into: str) -> Merged:
    """Merge two active people, keeping records in their original files."""
    try:
        with (settings.state / "publish.lock").open("a+b") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            known = subjects(settings)
            subject, target = known.get(subject_id), known.get(into)
            if subject is not None and subject.type == "person" and subject.status == "folded":
                return Merged("folded_subject", into=subject.into)
            if target is not None and target.type == "person" and target.status == "folded":
                return Merged("folded_target", into=target.into)
            if subject is None or subject.status != "active" or subject.type != "person":
                return Merged("unknown_subject")
            if target is None or target.status != "active" or target.type != "person" or subject_id == into:
                return Merged("unknown_target")
            folded = _folded_into(known, subject)
            outside_scopes = {page.scope for page in (*folded, *_folded_into(known, target)) if page.scope != "shared"}
            if len(outside_scopes) > 1:
                return Merged("scope_mismatch")
            refusal = _fold_scope_refusal(settings, known, subject_id, target)
            if refusal:
                return Merged(refusal)
            if repository_branch(settings) != settings.branch:
                return Merged("wrong_branch")

            survivor = _merge_person(subject, target)
            after: dict[Path, bytes] = {}
            if survivor != target:
                after[target.path] = update_subject_header(
                    target, keys=survivor.keys, aliases=survivor.aliases, retired=survivor.retired, org=survivor.org
                )
                known[target.uid] = survivor
            for page in folded:
                keys = () if page.uid == subject_id else None
                after[page.path] = update_subject_header(page, keys=keys, into=into)
                known[page.uid] = replace(page, status="folded", into=into, keys=page.keys if keys is None else keys)
            map_path = settings.root / "map.md"
            rendered = map_content(settings, known)
            if not map_path.exists() or map_path.read_bytes() != rendered:
                after[map_path] = rendered
            write_commit(settings, after, f"subject: {subject_id} merged into {into}")
            reconcile(settings, known)
    except (OSError, ValueError, sqlite3.Error, subprocess.CalledProcessError) as error:
        return Merged("write_failed", detail=write_failure_detail(error))
    return Merged("merged")
