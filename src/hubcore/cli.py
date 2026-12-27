from __future__ import annotations

import argparse
import fcntl
import io
import json
import os
import sqlite3
import subprocess
import sys
from collections.abc import Callable
from contextlib import closing, redirect_stderr
from dataclasses import asdict
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from hubcore import (
    binding,
    briefs,
    documents,
    health,
    history,
    index,
    librarian,
    misses,
    openlist,
    queue,
    reader,
    retirement,
    sample,
    vectors,
)
from hubcore.activity import refresh_map
from hubcore.layout import scopes, subjects
from hubcore.people import attach_key, same_names
from hubcore.publish import commit_files, git, publish, repository_branch, skip
from hubcore.recheck import recheck
from hubcore.records import Record
from hubcore.requeue import requeue
from hubcore.scope import (
    FoldedPerson,
    Key,
    add_subject,
    add_subject_aliases,
    make_roots,
    retire_identifier,
    set_subject_org,
    settle,
)
from hubcore.settings import Settings, SettingsError, calendar_day, load
from hubcore.subject_archive import archive_subjects
from hubcore.topics import fold, merge_people


def _parser(add_commands: Callable[[argparse._SubParsersAction], None] | None = None) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="hub", exit_on_error=False)
    # Without the flag, the HUB_SETTINGS variable names the settings file.
    parser.add_argument("--settings", type=Path)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("init", "health", "status", "map", "requeue"):
        commands.add_parser(name, exit_on_error=False)
    retirement_check = commands.add_parser(
        "check-retirement", help="list pages whose vault citations lack queue outcomes", exit_on_error=False
    )
    retirement_check.add_argument("paths", nargs="+", metavar="PAGE_OR_FOLDER")
    seen = commands.add_parser("seen", exit_on_error=False)
    seen.add_argument("--prefix", default="")
    fold_parser = commands.add_parser("fold", exit_on_error=False)
    fold_parser.add_argument("--subject", required=True)
    fold_parser.add_argument("--into", required=True)
    subject = commands.add_parser("subject", exit_on_error=False)
    subject_commands = subject.add_subparsers(dest="subject_command", required=True)
    add = subject_commands.add_parser("add", exit_on_error=False)
    add.add_argument("--title", required=True)
    # Roots are made from the settings file, one per scope, never added by hand.
    add.add_argument("--type", required=True, help="person, project or another kind the brief names")
    add.add_argument("--scope", required=True)
    add.add_argument("--about", default="")
    add.add_argument("--org", default="")
    # A first-party key of the subject, such as a person's mail address. A subject of the same
    # type that already holds one of the keys is returned instead of a new one.
    add.add_argument("--key", action="append", default=[])
    aliases = subject_commands.add_parser("aliases", exit_on_error=False)
    aliases.add_argument("uid")
    aliases.add_argument("--alias", action="append", required=True)
    retire = subject_commands.add_parser("retire", exit_on_error=False)
    retire.add_argument("uid")
    identifier = retire.add_mutually_exclusive_group(required=True)
    identifier.add_argument("--key")
    identifier.add_argument("--alias")
    retire.add_argument("--restore", action="store_true")
    archive = subject_commands.add_parser("archive", help="archive an unreferenced subject", exit_on_error=False)
    archive.add_argument("uids", metavar="UID", nargs="+")
    archive.add_argument("--dry-run", action="store_true")
    org = subject_commands.add_parser("org", exit_on_error=False)
    org.add_argument("uid")
    organization = org.add_mutually_exclusive_group(required=True)
    organization.add_argument("org", nargs="?")
    organization.add_argument("--clear", action="store_true")
    merge = subject_commands.add_parser("merge", exit_on_error=False)
    merge.add_argument("uid")
    merge.add_argument("--into", required=True)
    attach = subject_commands.add_parser("attach", exit_on_error=False)
    attach.add_argument("uid")
    attach.add_argument("--key", required=True)
    same = subject_commands.add_parser("same-names", exit_on_error=False)
    same.add_argument("--scope")
    listed = commands.add_parser("subjects", exit_on_error=False)
    listed.add_argument("--type", default="", help="root, person, project or another kind the brief names")
    enqueue = commands.add_parser("enqueue", exit_on_error=False)
    for name in ("family", "source-id", "path"):
        enqueue.add_argument(f"--{name}")
    enqueue.add_argument("--context", default="")
    # A JSON object per line with family, source_id, path and optional context, scope, keys, fingerprint or recapture.
    enqueue.add_argument("--batch", type=Path)
    # The scope is given, or settled from the source's keys. KEY=NAME is a key that names a party.
    enqueue.add_argument("--scope")
    enqueue.add_argument("--key", action="append", default=[])
    shared = commands.add_parser("documents", exit_on_error=False)
    # One JSON object per line, in share order: token, sha (sha256 of the original's bytes),
    # shared_at (ISO time with offset), place (the thread file), by (author id), extract and title,
    # and optionally words, label, original, upstream (a lasting id such as gdoc:<id>), sensitive,
    # and scope or keys as enqueue takes them. Paths are relative to the hub root. The token is the
    # adapter's stable id for one occurrence, a place where one version was seen: for example the
    # thread file, the message, the file in it and the first 12 hex of sha.
    shared.add_argument("--batch", type=Path, required=True)
    shared.add_argument("--dry-run", action="store_true")
    publish_parser = commands.add_parser("publish", exit_on_error=False)
    publish_parser.add_argument("--source-id", required=True)
    publish_parser.add_argument("--version", required=True)
    publish_parser.add_argument("--records", type=Path, required=True)
    skip_parser = commands.add_parser("skip", exit_on_error=False)
    for name in ("source-id", "version", "reason"):
        skip_parser.add_argument(f"--{name}", required=True)
    for name in ("reopen", "correct"):
        repair = commands.add_parser(name, exit_on_error=False)
        repair.add_argument("--source-id", required=True)
        repair.add_argument("--version", required=True)
        repair.add_argument("--reason", required=True, action="append")
        if name == "reopen":
            repair.add_argument("--context", metavar="TEXT", default="", help="append a line to the writer header")
        repair.add_argument("--settings", type=Path, default=argparse.SUPPRESS)
    again = commands.add_parser("reread", exit_on_error=False, help="read a source again after the brief changed")
    again.add_argument("source_id")
    check = commands.add_parser("recheck", exit_on_error=False)
    check.add_argument("--dry-run", action="store_true")
    check.add_argument("--settings", type=Path, default=argparse.SUPPRESS)
    backfill = commands.add_parser("history", exit_on_error=False)
    backfill.add_argument("--since")
    backfill.add_argument("--until")
    backfill.add_argument("--limit", type=int)
    backfill.add_argument("--workers", type=int)
    backfill.add_argument("--dry-run", action="store_true")
    backfill.add_argument("--stats", action="store_true")
    opened = commands.add_parser("open", exit_on_error=False)
    opened.add_argument("--now", type=datetime.fromisoformat)
    opened.add_argument("--limit", type=int)
    for flag in ("dry-run", "second", "stats", "tidy", "look"):
        opened.add_argument(f"--{flag}", action="store_true")
    open_commands = opened.add_subparsers(dest="open_action")
    add = open_commands.add_parser("add", exit_on_error=False)
    add.add_argument("--kind", choices=openlist.KINDS, required=True)
    add.add_argument("--statement", required=True)
    add.add_argument("--due")
    add.add_argument("--lapses", action="store_true")
    add.add_argument("--person", action="append", default=[])
    add.add_argument("--list", dest="lists", action="append", default=[], metavar="NAME")
    add.add_argument("--words")
    add.add_argument("--sensitive", action="store_true")
    add.add_argument("--now", type=datetime.fromisoformat, default=argparse.SUPPRESS)
    look = open_commands.add_parser("look", exit_on_error=False)
    look.add_argument("entry_id")
    look.add_argument("--outcome", choices=openlist.LOOK_OUTCOMES, required=True)
    look.add_argument("--where", required=True)
    look.add_argument("--quote", default="")
    look.add_argument("--proves", default="")
    look.add_argument("--next", dest="next_look")
    look.add_argument("--rule", default="")
    look.add_argument("--now", type=datetime.fromisoformat, default=argparse.SUPPRESS)
    for action in ("close", "keep", "reopen"):
        mark = open_commands.add_parser(action, exit_on_error=False)
        mark.add_argument("entry_id")
        if action == "close":
            mark.add_argument("--note", default="")
            mark.add_argument("--on", type=date.fromisoformat)
        if action == "reopen":
            mark.add_argument("--said", metavar="WORDS", default="", help="the person's own words")
    file = open_commands.add_parser("file", exit_on_error=False)
    file.add_argument("entry_id")
    file.add_argument("--list", dest="list_name", required=True, metavar="NAME")
    file.add_argument("--off", action="store_true", help="remove the line from the list")
    file.add_argument("--now", type=datetime.fromisoformat, default=argparse.SUPPRESS)
    join = open_commands.add_parser("join", exit_on_error=False)
    join.add_argument("entry_id", metavar="KEEP_ID")
    join.add_argument("retire_id")
    split = open_commands.add_parser("split", exit_on_error=False)
    split.add_argument("entry_id")
    split.add_argument("evidence_ids", nargs="*")
    show = open_commands.add_parser("show", exit_on_error=False)
    show.add_argument(
        "--id", dest="ids", action="append", default=[], metavar="ID", help="show a line by ID (repeatable)"
    )
    show.add_argument(
        "--view", action="append", choices=(*openlist.VIEW_TITLES, "urgent", "kept", "brought"), default=[]
    )
    show.add_argument("--kind", action="append", choices=openlist.KINDS, default=[])
    show.add_argument("--person")
    show.add_argument("--list", dest="list_name", metavar="NAME")
    show.add_argument("--json", action="store_true")
    show.add_argument("--evidence", action="store_true")
    show.add_argument("--closed", action="store_true")
    show.add_argument("--since", type=datetime.fromisoformat)
    show.add_argument("--now", type=datetime.fromisoformat, default=argparse.SUPPRESS)
    due = open_commands.add_parser("due", exit_on_error=False)
    due.add_argument("--json", action="store_true")
    due.add_argument("--limit", dest="due_limit", type=int)
    due.add_argument("--now", type=datetime.fromisoformat, default=argparse.SUPPRESS)
    missed = open_commands.add_parser("misses", exit_on_error=False)
    missed.add_argument("--week", type=date.fromisoformat)
    missed.add_argument("--now", type=datetime.fromisoformat, default=argparse.SUPPRESS)
    missed.add_argument("--dry-run", action="store_true", default=argparse.SUPPRESS)
    missed.add_argument("--stats", action="store_true", default=argparse.SUPPRESS)
    for name in ("index", "embed", "intake", "nightly", "sample", "bind"):
        command = commands.add_parser(name, exit_on_error=False)
        command.add_argument("--stats", action="store_true")
        if name in {"intake", "bind"}:
            command.add_argument("--limit", type=int)
        elif name == "nightly":
            command.add_argument("--flags", type=Path)
        elif name == "sample":
            command.add_argument("--family", action="append", default=[])
            command.add_argument("--subject-type", action="append", default=[])
            command.add_argument("--since", type=date.fromisoformat)
            command.add_argument("--until", type=date.fromisoformat)
            for selector in ("record", "version", "subject"):
                command.add_argument(f"--{selector}", action="append", default=[])
            command.add_argument("--dry-run", action="store_true")
    search_parser = commands.add_parser("search", exit_on_error=False)
    search_parser.add_argument("query")
    search_parser.add_argument("--scope", default="")
    search_parser.add_argument("--k", type=int, default=10)
    # Earlier versions of documents are left out unless asked for.
    search_parser.add_argument("--earlier", action="store_true")
    # The day recency is read against; by default the hub's latest record day.
    search_parser.add_argument("--as-of", type=date.fromisoformat, default=None)
    for name in ("resolve", "read", "related"):
        command = commands.add_parser(name, exit_on_error=False)
        command.add_argument("name")
        if name == "read":
            command.add_argument("--offset", type=int, default=1)
            command.add_argument("--limit", type=int, default=400)
            # One version of a document page, the latest by default, as text, source or image.
            command.add_argument("--version", default="")
            command.add_argument("--view", choices=("text", "source", "image"), default="")
    timeline = commands.add_parser("timeline", exit_on_error=False)
    timeline.add_argument("subject")
    timeline.add_argument("--since", type=date.fromisoformat, required=True)
    timeline.add_argument("--until", type=date.fromisoformat, required=True)
    prompt = commands.add_parser("prompt", exit_on_error=False, help="show a prompt as this hub reads it")
    prompt.add_argument("name", nargs="?", choices=briefs.names(), help="omit to list the prompts and their sections")
    if add_commands is not None:
        add_commands(commands)
    return parser


def _prompt(settings: Settings | None, name: str | None) -> int:
    """Print one prompt, or list them all with a star on each section the brief replaces."""
    brief = settings.brief if settings else briefs.Brief()
    if name:
        text = briefs.prompt(brief, name)
        if settings:
            own = {
                "writer": settings.librarian.writer_prompt,
                "nightly": settings.librarian.nightly_prompt,
                "sample": settings.sample.prompt,
                "sample-skip": settings.sample.skip_prompt,
                "history": settings.history.writer_prompt,
                "open": settings.open.reader_prompt if settings.open else None,
            }
            if path := own.get(name):
                text = briefs.worded(brief, path.read_text(encoding="utf-8"))
            text = text.replace("{owner}", settings.owner.name).replace("{agent}", settings.owner.agent)
        print(text.replace("{{", "{").replace("}}", "}"), end="")
        return 0
    for listed in briefs.names():
        own = brief.sections.get(listed, {})
        print(f"{listed}: " + ", ".join(f"{key}*" if key in own else key for key in briefs.sections(listed)))
    return 0


def _init(settings: Settings) -> None:
    settings.root.mkdir(parents=True, exist_ok=True)
    existing = (settings.root / ".git").exists()
    if not existing:
        git(settings, "init", "--initial-branch", settings.branch)
    if repository_branch(settings) != settings.branch:
        raise ValueError("hub.branch: repository is on another branch")
    folders = (
        settings.layout.sources,
        settings.layout.records,
        *settings.layout.subjects,
        settings.layout.documents,
        "originals",
    )
    for folder in folders:
        (settings.root / folder).mkdir(parents=True, exist_ok=True)
    ignore = settings.root / ".gitignore"
    content = ignore.read_text(encoding="utf-8") if ignore.exists() else ""
    if "originals/" not in content.splitlines():
        separator = "\n" if content and not content.endswith("\n") else ""
        ignore.write_text(content + separator + "originals/\n", encoding="utf-8")
    map_path = settings.root / "map.md"
    if not map_path.exists():
        map_path.write_text("", encoding="utf-8")
    try:
        git(settings, "rev-parse", "--verify", "--quiet", "HEAD")
    except subprocess.CalledProcessError:
        # No commit yet, whether the repository is new or an earlier run stopped half way.
        commit_files(settings, [ignore, map_path], "hub: initialize")
    make_roots(settings)


def _listed(settings: Settings, kind: str) -> list[dict[str, object]]:
    return [
        {
            "uid": subject.uid,
            "title": subject.title,
            "type": subject.type,
            "scope": subject.scope,
            "status": subject.status,
            "keys": list(subject.keys),
            **(
                {"aliases": list(subject.aliases), "retired": list(subject.retired), "org": subject.org}
                if subject.type == "person"
                else {}
            ),
            "path": str(subject.path.relative_to(settings.root)),
        }
        for subject in subjects(settings).values()
        if not kind or subject.type == kind
    ]


def _records(path: Path, source: queue.Source) -> list[Record]:
    values = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(values, list) or not values:
        raise ValueError("records: expected a nonempty JSON list")
    records: list[Record] = []
    required = {"subject", "day", "kind", "statement", "quote"}
    for value in values:
        if (
            not isinstance(value, dict)
            or not required <= value.keys()
            or value.keys() - required - {"sensitive", "topic"}
        ):
            raise ValueError("records: invalid keys")
        if not all(isinstance(value[key], str) for key in required):
            raise ValueError("records: required fields must be strings")
        if type(value.get("sensitive", False)) is not bool or not isinstance(value.get("topic", ""), str):
            raise ValueError("records: invalid sensitive or topic field")
        records.append(
            Record(
                subject=value["subject"],
                day=date.fromisoformat(value["day"]),
                kind=value["kind"],
                statement=value["statement"],
                quote=value["quote"],
                source_id=source.source_id,
                version=source.version,
                sensitive=value.get("sensitive", False),
                topic=value.get("topic", ""),
            )
        )
    return records


def _enqueue_one(settings: Settings, db: sqlite3.Connection, row: dict[str, object], now: datetime) -> bool:
    family, source_id, relative = (row.get(name) for name in ("family", "source_id", "path"))
    scope, keys, context = row.get("scope") or "", row.get("keys") or [], row.get("context") or ""
    if not all(isinstance(value, str) and value.strip() for value in (family, source_id, relative)):
        raise ValueError("enqueue: family, source-id and path are required")
    fingerprint = row.get("fingerprint") or ""
    recapture = row.get("recapture", False)
    automated_notice = row.get("automated_notice", False)
    if not isinstance(scope, str) or not isinstance(context, str) or not isinstance(keys, list):
        raise ValueError("enqueue: scope and context are text and keys is a list")
    if not isinstance(fingerprint, str):
        raise ValueError("enqueue: fingerprint is text")
    if not isinstance(recapture, bool):
        raise ValueError("enqueue: recapture is a boolean")
    if not isinstance(automated_notice, bool):
        raise ValueError("enqueue: automated_notice is a boolean")
    if scope and keys:
        raise ValueError("scope: give a scope or keys, not both")
    if scope and scope not in scopes(settings):
        raise ValueError("scope: unknown scope")
    if any(char.isspace() for char in str(source_id)):
        raise ValueError("source-id: cannot contain whitespace")
    path = queue.source_path(settings, str(relative))
    if not path.is_file():
        raise ValueError(f"path: no file at {relative}")
    # A source with no scope and no keys is settled like one whose keys name no scope.
    source_keys = [Key(*str(key).split("=", 1)) for key in keys]
    scope = scope or settle(settings, source_keys).scope
    source = queue.Source(
        str(source_id),
        queue.file_version(path),
        str(family),
        str(path.relative_to(settings.root)),
        scope,
        now,
        context=context,
        fingerprint=fingerprint,
        recapture=recapture,
        keys=tuple(key.value for key in source_keys),
        automated_notice=automated_notice,
    )
    if recapture:
        with (settings.state / "publish.lock").open("a+b") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            if queue.file_version(path) != source.version:
                raise ValueError("enqueue: the recaptured file changed before it was queued")
            return queue.enqueue(db, source)
    return queue.enqueue(db, source)


def _enqueue(settings: Settings, db: sqlite3.Connection, args: argparse.Namespace, now: datetime) -> int:
    if args.batch is None:
        if bool(args.scope) == bool(args.key):
            raise ValueError("scope: give one of --scope or --key")
        row = {"family": args.family, "source_id": args.source_id, "path": args.path, "context": args.context}
        _enqueue_one(settings, db, {**row, "scope": args.scope, "keys": args.key}, now)
        return 0
    # Numbered as they sit in the file, so a refused row can be found by its line.
    lines = [(n, line) for n, line in enumerate(args.batch.read_text(encoding="utf-8").splitlines(), 1) if line.strip()]
    # Each row stands alone: a bad one is reported and the rest are queued. A version already
    # queued is left as it is, so an adapter may offer the same sources again.
    added, refused = 0, []
    for number, line in lines:
        try:
            row = json.loads(line)
            if not isinstance(row, dict):
                raise ValueError("enqueue: each batch line is a JSON object")
            # A later line is a later offer, so intake takes rows of one batch in line order.
            added += _enqueue_one(settings, db, row, now + timedelta(microseconds=number))
        except (ValueError, OSError) as error:
            refused.append({"line": number, "reason": " ".join(str(error).split())})
    print(json.dumps({"added": added, "offered": len(lines), "refused": refused}))
    return int(bool(refused))


def _documents(settings: Settings, db: sqlite3.Connection, args: argparse.Namespace) -> int:
    lines = [(n, line) for n, line in enumerate(args.batch.read_text(encoding="utf-8").splitlines(), 1) if line.strip()]
    # Each row stands alone: a bad one is reported and the rest are offered.
    shares: list[documents.Share] = []
    numbers: list[int] = []
    refused: list[tuple[int, str]] = []
    for number, line in lines:
        try:
            row = json.loads(line)
            if not isinstance(row, dict):
                raise ValueError("not_an_object")
            item = documents.share(settings, row)
        except (ValueError, OSError) as error:
            refused.append((number, " ".join(str(error).split())))
            continue
        numbers.append(number)
        shares.append(item)
    outcomes = documents.offer(settings, shares, args.dry_run)
    if not args.dry_run and any(o.code == "document" for o in outcomes):
        # A new document waits for its binding in the queue, where health sees it.
        binding.queue_unjudged(settings, db, datetime.now(UTC))
    counts = {code: sum(o.code == code for o in outcomes) for code in documents.CODES if code != "refused"}
    # offer answers each share in the order given, so a repeated token still maps to its own line.
    refused += [(number, o.reason) for number, o in zip(numbers, outcomes, strict=True) if o.code == "refused"]
    rows = [{"line": number, "reason": reason} for number, reason in sorted(refused)]
    print(json.dumps({"offered": len(lines), **counts, "refused": rows}))
    return int(bool(refused))


def _dispatch(settings: Settings, db: sqlite3.Connection, args: argparse.Namespace) -> int:
    now = datetime.now(UTC)
    if args.command == "init":
        _init(settings)
        with closing(index.open_db(settings, readonly=False)) as indexed:
            index.refresh(settings, indexed)
    elif args.command == "requeue":
        print(json.dumps(asdict(requeue(settings, db, now))))
    elif args.command == "status":
        print(json.dumps(queue.counts(db), sort_keys=True))
    elif args.command == "seen":
        print(json.dumps(queue.seen_ids(db, args.prefix)))
    elif args.command == "subject":
        if args.subject_command == "aliases":
            try:
                print(add_subject_aliases(settings, args.uid, args.alias))
            except FoldedPerson as error:
                print(json.dumps({"code": error.code, "into": error.into}))
                return 1
        elif args.type == "root":
            raise ValueError("subject: a root comes from the settings file's scopes")
        else:
            print(
                add_subject(
                    settings, args.title, args.type, args.scope, tuple(args.key), about=args.about, org=args.org
                )
            )
    elif args.command == "fold":
        result = fold(settings, args.subject, args.into)
        print(result.code)
        return int(result.code != "folded")
    elif args.command == "map":
        refresh_map(settings)
    elif args.command == "intake":
        stats = librarian.intake(settings, db, args.limit)
        if args.stats:
            print(json.dumps(asdict(stats)))
        elif stats.call_failed or stats.write_failed:
            left = stats.call_failed + stats.write_failed
            print(f"intake: {left} sources left due: {stats.first_failure}")
    elif args.command == "history":
        read = history.run(
            settings,
            db,
            since=calendar_day(args.since, "history --since") if args.since is not None else None,
            until=calendar_day(args.until, "history --until") if args.until is not None else None,
            limit=args.limit,
            workers=args.workers,
            dry_run=args.dry_run,
        )
        if args.stats or args.dry_run:
            print(json.dumps(asdict(read), default=str))
        else:
            for failure in read.failures:
                print(f"history: {failure.source_id} through {failure.until}: {failure.reason}")
    elif args.command == "nightly":
        # Without a flags file the night decides again what the last weekly sample flagged, once.
        pending = None if args.flags else (sample.load(settings) or None)
        flags = librarian.read_flags(args.flags) if args.flags else pending.flags if pending else None
        night = librarian.nightly(settings, db, flags)
        if pending and pending.flags.keys() & night.decided:
            sample.clear_flags(settings, night.decided)
        if args.stats:
            failure = {"first_failure": night.first_failure} if night.failed_calls else {}
            busy = {"busy": True} if night.busy else {}
            blocked = (
                {"blocked_writers": [asdict(writer) for writer in night.blocked_writers]}
                if night.blocked_writers
                else {}
            )
            print(
                json.dumps(
                    {
                        "calls": night.calls,
                        "failed_calls": night.failed_calls,
                        **night.results,
                        **failure,
                        **busy,
                        **blocked,
                    }
                )
            )
        elif night.failed_calls:
            print(f"nightly: {night.failed_calls} of {night.calls} calls failed: {night.first_failure}")
    elif args.command == "sample":
        selection = sample.Selection(
            families=tuple(args.family),
            subject_types=tuple(args.subject_type),
            since=args.since,
            until=args.until,
            records=tuple(args.record),
            versions=tuple(args.version),
            subjects=tuple(args.subject),
        )
        taken = sample.take(settings, db, selection=selection, dry_run=args.dry_run)
        counts = sample.counts(taken)
        if args.dry_run:
            if not args.stats:
                counts.pop("writer_inferred")
            print(json.dumps({**counts, "would_reopen": sample.would_reopen(settings, db, taken)}, sort_keys=True))
        elif args.stats:
            print(json.dumps(counts, sort_keys=True))
        elif counts["failed"]:
            failed = sum(counts["failed"].values())
            print(f"sample: {failed} of {counts['sampled']} records not judged: {', '.join(sorted(counts['failed']))}")
    elif args.command == "enqueue":
        return _enqueue(settings, db, args, now)
    elif args.command == "documents":
        return _documents(settings, db, args)
    elif args.command == "bind":
        bound = binding.bind(settings, db, args.limit)
        if args.stats:
            print(json.dumps(asdict(bound)))
        else:
            problems = []
            if bound.call_failed or bound.write_failed:
                left = bound.call_failed + bound.write_failed
                problems.append(f"{left} documents left due: {bound.first_failure}")
            if bound.retrying or bound.attention:
                problems.append(f"{bound.retrying} documents retrying, {bound.attention} need attention")
            if problems:
                print(f"bind: {'; '.join(problems)}")
        # A document needing attention is never retried, so the run that leaves one fails.
        return int(bound.attention > 0)
    else:
        source = queue.get(db, args.source_id, args.version)
        if source is None:
            raise ValueError("source: version is not queued")
        if args.command == "skip":
            skip(settings, db, source, args.reason, now=now)
        else:
            result = publish(settings, db, source, _records(args.records, source))
            for refusal in result.refusals:
                print(f"refused record {refusal.position}: {refusal.code}")
            if result.code not in {"landed", "already_landed", "refused"}:
                print(f"hub {settings.name}: {result.code}")
            return int(result.code not in {"landed", "already_landed"})
    return 0


def _health(settings: Settings) -> int:
    try:
        db = queue.open_db(settings, readonly=True)
    except sqlite3.OperationalError:
        db = None
    try:
        problems = health.check(settings, db, datetime.now(UTC))
    finally:
        if db is not None:
            db.close()
    # A daily check: its findings are the report, delivered on stdout, so the run itself succeeded.
    if any(problem.code not in {"open_waiting", "open_fallback", "held_offers"} for problem in problems):
        print(f"revision {health.revision()}")
    for problem in problems:
        print(health.render(problem))
    return 0


def _print_look_result(settings: Settings, result: openlist.ActionResult) -> int:
    record = result.look
    if result and record is not None:
        print(f"open: recorded {record.outcome} look for item {result.item_id}")
        return 0
    print(f"open: item {result.item_id} refused ({result.reason})")
    if record is not None:
        day = openlist._local_day(settings.timezone, record.at)
        print(f"Settled on {day} at {record.where}. Quote {json.dumps(record.quote, ensure_ascii=False)}")
    if result.reason == "reopen_contested":
        print(
            "Show the person this proof and ask once whether to reopen. "
            "If they say to reopen, use --said with their answer."
        )
    elif result.reason == "reopen_answer_required":
        print("Wait for the person's answer. If they say to reopen, use --said with their answer.")
    elif record is not None or result.reason == "settled_with_proof":
        print("A moved or settled look must quote new evidence from a hub source file.")
        print("Use reopen --said to record the person's conflicting words.")
    if result.reason == "source_not_found":
        print("Pass the source file path with --where.")
    if result.reason == "report_not_citable":
        print("Claude reports count only in the open pass. Quote the item's own source or another hub file.")
    return 1


def _open_due(settings: Settings, now: datetime, limit: int | None, as_json: bool) -> int:
    if limit is not None and limit < 0:
        raise ValueError("open due: --limit must be nonnegative")
    rows = openlist.due(settings, now=now)[:limit]
    if as_json:
        print(json.dumps([asdict(row) for row in rows], ensure_ascii=False))
    elif rows:
        blocks = []
        for row in rows:
            sensitive = " **sensitive**" if row.sensitive else ""
            lines = [
                f"- `{row.id}` {row.statement}{sensitive}",
                f"  Due: {row.due or '—'} | People: {', '.join(row.people) or '—'} | Kind: {row.kind} | "
                f"Reason: {row.reason}" + (f" | Quiet for {row.quiet_days} days" if row.quiet_days else ""),
            ]
            if row.latest_look:
                lines.append(f"  {row.latest_look}")
            if row.contest:
                lines.append(f"  Contest {row.contest.day} (`{row.contest.citation}`)")
                lines.extend(f"  > {line}" for line in row.contest.quote.splitlines())
                if row.contest.reopen_words:
                    lines.append("  Awaiting the person's answer.")
            blocks.append("\n".join(lines))
        print("\n\n".join(blocks))
    else:
        print("No open entries due for a look.")
    return 0


def _open_show(settings: Settings, args: argparse.Namespace, now: datetime) -> int:
    ids = tuple(dict.fromkeys(args.ids))
    if ids:
        filters = (
            ("--view", bool(args.view)),
            ("--kind", bool(args.kind)),
            ("--person", args.person is not None),
            ("--list", args.list_name is not None),
            ("--closed", args.closed),
            ("--since", args.since is not None),
        )
        conflicts = ", ".join(flag for flag, used in filters if used)
        if conflicts:
            print(f"open show: --id cannot be combined with {conflicts}", file=sys.stderr)
            return 2
    if args.closed:
        if args.view or args.kind or args.person or args.list_name is not None:
            raise ValueError("open show: --closed has its own output; use --since to filter it")
        since = args.since
        if since is not None and since.tzinfo is None:
            since = since.replace(tzinfo=settings.timezone)
        print(
            openlist.show_closed(settings, now=now, since=since, evidence_ids=args.evidence, as_json=args.json), end=""
        )
        return 0
    if args.since is not None:
        raise ValueError("open show: --since requires --closed")
    selection = openlist.show(
        settings, now=now, views=args.view, kinds=args.kind, person=args.person or "", list_name=args.list_name, ids=ids
    )
    if args.json:
        print(json.dumps(list(openlist.list_rows(selection)), ensure_ascii=False))
    else:
        print(openlist.render_show(selection, evidence_ids=args.evidence), end="")
    if ids:
        found = {row.item.id for rows in selection.readers.values() for row in rows}
        missing = [item_id for item_id in ids if item_id not in found]
        if missing:
            sys.stdout.flush()
            for item_id in missing:
                print(f"open show: no line with ID {item_id!r}", file=sys.stderr)
            return 1
    return 0


def _open_misses(settings: Settings, args: argparse.Namespace, now: datetime) -> int:
    with closing(queue.open_db(settings, readonly=True)) as db:
        count = misses.take(settings, db, args.week or misses.last_week(settings, now), now=now)
    if not args.dry_run:
        misses.save(settings, count)
    if args.stats:
        print(misses.dump(settings, count), end="")
    return 0


def _open_command(settings: Settings, args: argparse.Namespace) -> int:
    if settings.open is None:
        raise ValueError("open: configure [open] in settings")
    now = args.now
    if now is not None and now.tzinfo is None:
        now = now.replace(tzinfo=settings.timezone)
    if args.open_action == "misses":
        return _open_misses(settings, args, now or datetime.now(UTC))
    if args.open_action and (
        args.dry_run or args.second or args.stats or args.tidy or args.look or args.limit is not None
    ):
        raise ValueError("open: pass flags apply only to the main command")
    if args.open_action == "due":
        return _open_due(settings, now or datetime.now(UTC), args.due_limit, args.json)
    if args.open_action == "show":
        return _open_show(settings, args, now or datetime.now(UTC))
    if args.limit is not None and args.limit < 0:
        raise ValueError("open: --limit must be nonnegative")
    if args.tidy and args.look:
        raise ValueError("open: choose one of --look and --tidy")
    if (args.tidy or args.look) and args.limit is not None:
        raise ValueError("open: --limit applies to message reads")
    with closing(queue.open_db(settings, readonly=True)) as db:
        if args.open_action == "add":
            item_id, added = openlist.add(
                settings,
                db,
                args.kind,
                args.statement,
                now=now or datetime.now(UTC),
                due=args.due,
                lapses=args.lapses,
                people=args.person,
                words=args.words,
                sensitive=args.sensitive,
                lists=args.lists,
            )
            if added:
                print(json.dumps({"added": item_id}))
                return 0
            print(f"open: duplicate statement for item {item_id}")
            return 1
        if args.open_action == "look":
            result = openlist.look(
                settings,
                db,
                args.entry_id,
                args.outcome,
                now=now or datetime.now(UTC),
                where=args.where,
                quote=args.quote,
                proves=args.proves,
                next_look=args.next_look,
                rule=args.rule,
            )
            return _print_look_result(settings, result)
        if args.open_action:
            targets = (args.retire_id,) if args.open_action == "join" else tuple(getattr(args, "evidence_ids", ()))
            action = args.open_action
            note = getattr(args, "note", "")
            if action == "file":
                action = "unfile" if args.off else "file"
                note = args.list_name
            result = openlist.mark(
                settings,
                db,
                args.entry_id,
                action,
                now=now or datetime.now(UTC),
                on=getattr(args, "on", None),
                note=note,
                targets=targets,
                said=getattr(args, "said", ""),
            )
            if result.look is not None or result.reason in {
                "settled_with_proof",
                "reopen_contested",
                "reopen_answer_required",
            }:
                return _print_look_result(settings, result)
            if result:
                return 0
            if result.reason == "not_on_list":
                print(f"open: item {args.entry_id} is not on list {note.strip()}")
            elif args.open_action in {"join", "split"}:
                print(f"open: cannot {args.open_action} item {args.entry_id} with the given IDs")
            else:
                print(f"open: no visible entry with id {args.entry_id}")
            return 1
        stats = openlist.run(
            settings,
            db,
            now=now,
            second=args.second,
            limit=args.limit,
            dry_run=args.dry_run,
            tidy=args.tidy,
            look=args.look,
        )
    if args.stats:
        print(json.dumps(asdict(stats)))
    else:
        for usage in stats.usage:
            print(json.dumps(asdict(usage)), file=sys.stderr)
        for conversation, code in stats.failures:
            print(f"open: {conversation} left due ({code})")
        if stats.dropped:
            if args.tidy:
                print(f"open: skipped {stats.dropped} proposed joins")
            else:
                print(f"open: refused {stats.dropped} {'operation' if stats.dropped == 1 else 'operations'}")
    return 0


def _reader_command(settings: Settings, args: argparse.Namespace) -> int:
    if args.command == "embed" and settings.search.vectors is None:
        if args.stats:
            print(json.dumps(asdict(vectors.EmbedStats())))
        return 0
    if args.command == "timeline":
        uid = reader.subject_id(settings, args.subject)
        records = reader.timeline(settings, uid, args.since, args.until)
        output = {"records": [asdict(record) for record in records]}
        if settings.reader.mentions:
            # The records come from their files, so an index that cannot answer costs only the mentions.
            try:
                with closing(index.open_db(settings)) as db:
                    mentions = reader.mentions_for(settings, db, uid, args.since, args.until, subjects(settings))
            except (sqlite3.Error, OSError):
                mentions = ()
                print("timeline: mentions left out, the index cannot be read", file=sys.stderr)
            if mentions:
                output["mentions"] = [asdict(hit) for hit in mentions]
        print(json.dumps(output, default=str))
        return 0
    if args.command == "search":
        # An index that cannot answer is an error, never an empty result: empty means nothing matched.
        with closing(index.open_db(settings)) as db:
            result = reader.search_answer(settings, db, args.query, args.scope, args.k, args.earlier, args.as_of)
        output = asdict(result)
        for hit in output["hits"]:
            for key in ("document", "sensitive"):
                if not hit[key]:
                    del hit[key]
        if not result.records:
            del output["records"]
        if not output["note"]:
            del output["note"]
        if not output["exact_missing"]:
            del output["exact_missing"]
        print(json.dumps(output))
        return 0
    if args.command == "embed" and not (settings.state / "index.sqlite").is_file():
        raise sqlite3.OperationalError("index is unavailable")
    with closing(index.open_db(settings, readonly=args.command not in {"index", "embed"})) as db:
        if args.command == "index":
            stats = index.refresh(settings, db)
            if args.stats:
                print(json.dumps(asdict(stats)))
        elif args.command == "embed":
            stats = vectors.embed_pending(settings, db)
            if args.stats:
                print(json.dumps(asdict(stats)))
        elif args.command == "resolve":
            print(json.dumps(asdict(reader.resolve(settings, db, args.name))))
        elif args.command == "read":
            result = reader.read(
                settings,
                db,
                args.name,
                args.offset,
                args.limit,
                settings.reader.latest,
                args.version,
                args.view,
                settings.reader.documents,
            )
            output = asdict(result)
            for key in ("version", "size", "retired"):
                if not output[key]:
                    del output[key]
            if not output["latest"]["subject"] and not output["latest"]["notes"]:
                del output["latest"]
            print(json.dumps(output))
        else:
            print(json.dumps(asdict(reader.related(settings, db, args.name))))
    return 0


def main(
    argv: list[str] | None = None, *, add_commands: Callable[[argparse._SubParsersAction], None] | None = None
) -> int:
    failure = "hub: write_failed"
    sqlite_failure = failure
    try:
        with redirect_stderr(io.StringIO()):
            try:
                args = _parser(add_commands).parse_args(argv)
            except SystemExit as error:
                if error.code == 0:
                    return 0
                raise ValueError("usage: invalid arguments; see hub --help") from error
        where = args.settings or os.environ.get("HUB_SETTINGS")
        if args.command == "prompt":
            # A new owner reads the general prompts before there are any settings.
            return _prompt(load(Path(where).resolve()) if where else None, args.name)
        if not where:
            raise ValueError("usage: give --settings PATH or set HUB_SETTINGS")
        settings = load(Path(where).resolve())
        if hasattr(args, "run_command"):
            return args.run_command(settings, args)
        if args.command == "embed":
            failure = f"hub {settings.name}: embed_unavailable"
        if args.command in {"index", "search", "resolve", "read", "related"}:
            failure = f"hub {settings.name}: index_unavailable"
        elif args.command in {"health", "status", "seen", "subjects", "timeline", "check-retirement"}:
            failure = f"hub {settings.name}: read_failed"
        sqlite_failure = f"hub {settings.name}: index_unavailable" if args.command == "embed" else failure
        if args.command in {"index", "embed", "search", "resolve", "read", "related", "timeline"}:
            return _reader_command(settings, args)
        if args.command == "health":
            return _health(settings)
        if args.command == "open":
            return _open_command(settings, args)
        if args.command == "check-retirement":
            failures = retirement.check(settings, args.paths)
            print(
                json.dumps(
                    {"failures": {path: [asdict(issue) for issue in issues] for path, issues in failures.items()}}
                )
            )
            return int(bool(failures))
        if args.command == "subjects":
            # Subjects are pages, so listing them needs no queue or index.
            print(json.dumps({"subjects": _listed(settings, args.type)}))
            return 0
        if args.command == "subject" and args.subject_command == "same-names":
            listed = same_names(settings, args.scope)
            print(json.dumps({key: value for key, value in asdict(listed).items() if value or key == "groups"}))
            return int(listed.code != "listed")
        if args.command == "subject" and args.subject_command == "archive":
            results = archive_subjects(settings, args.uids, dry_run=args.dry_run)
            for result in results:
                print(json.dumps({key: value for key, value in asdict(result).items() if value}))
            return int(any(result.code not in {"archived", "would_archive"} for result in results))
        if args.command == "subject" and args.subject_command in {"retire", "merge", "org", "attach"}:
            if args.subject_command == "retire":
                kind, value = ("key", args.key) if args.key is not None else ("alias", args.alias)
                result = retire_identifier(settings, args.uid, kind, value, restore=args.restore)
            elif args.subject_command == "merge":
                result = merge_people(settings, args.uid, args.into)
            elif args.subject_command == "attach":
                result = attach_key(settings, args.uid, args.key)
            else:
                result = set_subject_org(settings, args.uid, args.org)
            print(json.dumps({key: value for key, value in asdict(result).items() if value}))
            return int(result.code not in {"retired", "restored", "merged", "org_set", "org_cleared", "attached"})
        if args.command == "reopen":
            if not queue.reopen(settings, args.source_id, args.version, args.reason, context=args.context):
                raise ValueError("reopen: version is not queued")
            return 0
        if args.command == "reread":
            if not queue.reread(settings, args.source_id):
                raise ValueError("reread: no such source in the queue; see hub seen")
            return 0
        if args.command == "correct":
            result = librarian.correct(settings, args.source_id, args.version, args.reason)
            if result.replacements is not None:
                assert result.correction is not None
                replaced = {target: ids for target, ids in result.replacements.items() if ids}
                withdrawn = sorted(target for target, ids in result.replacements.items() if not ids)
                print(
                    json.dumps(
                        {"replaced": replaced, "withdrawn": withdrawn, "correction": asdict(result.correction)},
                        sort_keys=True,
                    )
                )
                return 0
            if result.code == "busy":
                print("busy: another librarian pass holds the lock")
                return 3
            if result.correction is not None:
                print(f"{result.code} (correction {result.correction.source_id} filed, {args.source_id} still due)")
            else:
                print(result.code)
            return 1
        if args.command == "recheck":
            if args.dry_run:
                failure = sqlite_failure = f"hub {settings.name}: read_failed"
            checked = recheck(settings, dry_run=args.dry_run)
            print(
                json.dumps(
                    {
                        "checked": checked.checked,
                        "counts": checked.counts,
                        "would_reopen" if args.dry_run else "reopened": checked.versions,
                        "not_reopened": checked.not_reopened,
                    }
                )
            )
            return 0
        # Reads never make a state folder or an empty queue.
        readonly = args.command in {"status", "seen"} or (args.command in {"sample", "history"} and args.dry_run)
        with closing(queue.open_db(settings, readonly=readonly)) as db:
            return _dispatch(settings, db, args)
    except (SettingsError, ValueError, OSError, argparse.ArgumentError) as error:
        print(" ".join(str(error).splitlines()))
        return 2
    except sqlite3.Error:
        print(sqlite_failure)
        return 1
    except (vectors.EmbedError, subprocess.CalledProcessError):
        print(failure)
        return 1
