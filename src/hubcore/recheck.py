"""Check landed records against the evidence they cite, using the publish checks."""

from __future__ import annotations

import fcntl
import sqlite3
from collections import Counter, defaultdict
from contextlib import closing
from dataclasses import dataclass, replace
from datetime import UTC, datetime

from hubcore import queue, versions
from hubcore.layout import subjects
from hubcore.publish import _validate
from hubcore.records import Record, cited_lines, parse, record_path
from hubcore.settings import Settings


@dataclass(frozen=True)
class Recheck:
    checked: int
    counts: dict[str, int]
    versions: dict[str, list[str]]
    not_reopened: dict[str, list[str]]


def _check(settings: Settings, db: sqlite3.Connection, dry_run: bool) -> Recheck:
    now = datetime.now(UTC)
    known = subjects(settings)
    records: dict[tuple[str, str], list[Record]] = defaultdict(list)
    findings: dict[tuple[str, str], Counter[str]] = defaultdict(Counter)
    checked = 0
    for path, line, citation in cited_lines(settings):
        checked += 1
        record = parse(line, path.parent.parent.name)
        if record is None:
            findings[citation]["unparseable_record"] += 1
            continue
        if record_path(settings, record) != path:
            findings[citation]["bad_record_path"] += 1
        records[citation].append(record)

    counts: Counter[str] = Counter()
    reopened: dict[str, list[str]] = {}
    not_reopened: dict[str, list[str]] = {}
    replacements = queue.recaptures(db)
    citations = records.keys() | findings.keys()
    cited_sources = {source for source, _ in citations}
    evidence = {
        key: versions.cited_text(settings, source) for key, source in replacements.items() if key in cited_sources
    }
    by_version: dict[tuple[str, str], Counter[str]] = defaultdict(Counter)
    with db:
        for source_id, version in sorted(citations):
            source = queue.get(db, source_id, version)
            failures = findings[(source_id, version)]
            batch = records.get((source_id, version), [])
            replacement = replacements.get(source_id)
            text = None
            if replacement and source and source.seen_at <= replacement.seen_at:
                source = replacement
                batch = [replace(record, version=source.version) for record in batch]
                text = evidence[source_id]
            if source is None:
                failures["source_not_queued"] += len(batch) + failures["unparseable_record"]
            else:
                failures.update(
                    refusal.code
                    for refusal in _validate(settings, source, batch, now, historical=True, known=known, evidence=text)
                )
            if not failures:
                continue
            counts.update(failures)
            by_version[(source_id, source.version if source else version)].update(failures)
        for (source_id, version), failures in sorted(by_version.items()):
            source = queue.get(db, source_id, version)
            doubts = sorted(failures)
            citation = f"{source_id}@{version}"
            if (
                source is not None
                and source.state in {"landed", "skipped"}
                and (dry_run or queue.reopen_row(settings, db, source_id, version, doubts))
            ):
                reopened[citation] = doubts
            else:
                not_reopened[citation] = doubts
    return Recheck(checked, dict(sorted(counts.items())), reopened, not_reopened)


def recheck(settings: Settings, *, dry_run: bool = False) -> Recheck:
    with closing(queue.open_db(settings, readonly=dry_run)) as db:
        path = settings.state / "publish.lock"
        try:
            lock = path.open("rb" if dry_run else "a+b")
        except FileNotFoundError:
            if dry_run:
                return _check(settings, db, dry_run=True)
            raise
        with lock:
            fcntl.flock(lock, fcntl.LOCK_SH if dry_run else fcntl.LOCK_EX)
            return _check(settings, db, dry_run=dry_run)
