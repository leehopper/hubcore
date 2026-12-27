"""Rebuild the queue from the vault after the state folder is lost.

Every record cites `source-id@version`. A document page names its versions. A captured file
names its own version by its content hash. No model is called and nothing is committed.
"""

from __future__ import annotations

import fcntl
import sqlite3
from collections import Counter
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path

from hubcore import corrections, document_reads, documents, queue
from hubcore.publish import (
    HISTORY_TRAILER,
    HistoryCitation,
    commit_citations,
    git,
    history_citations,
)
from hubcore.records import citations
from hubcore.settings import Settings

FAMILY = "requeue"


@dataclass(frozen=True)
class Requeued:
    cited: int = 0
    added: int = 0
    settled: int = 0
    kept: int = 0
    # Cited versions whose file is no longer on disk with those bytes: landed with no path.
    no_path: int = 0


def _versions_on_disk(settings: Settings) -> dict[str, list[str]]:
    sources = settings.layout.sources
    listed = git(settings, "ls-files", "-z", "--cached", "--others", "--exclude-standard", "--", sources)
    found: dict[str, list[str]] = {}
    correction_folder = corrections.FOLDER + "/"
    for relative in filter(None, listed.split("\0")):
        if relative.startswith(correction_folder):
            continue
        path = settings.root / relative
        if path.is_file():
            found.setdefault(queue.file_version(path), []).append(Path(relative).as_posix())
    return found


def _landed_versions(settings: Settings) -> tuple[dict[str, datetime], dict[str, HistoryCitation]]:
    """When versions first landed and which days were read together, from the publish commits."""
    trailer = f"%(trailers:key={HISTORY_TRAILER},valueonly,separator=%x1F)"
    log = git(settings, "log", "--reverse", f"--format=%cI%x09%s%x09{trailer}", "--", settings.layout.records)
    times: dict[str, datetime] = {}
    history: dict[str, HistoryCitation] = {}
    for line in log.splitlines():
        stamp, _, rest = line.partition("\t")
        subject, _, metadata = rest.partition("\t")
        for entry in history_citations(metadata):
            history[entry.citation] = entry
            times.setdefault(entry.citation, datetime.fromisoformat(stamp))
        for citation in commit_citations(subject, ""):
            times.setdefault(citation, datetime.fromisoformat(stamp))
    return times, history


def requeue(settings: Settings, db: sqlite3.Connection, now: datetime | None = None) -> Requeued:
    now = now or datetime.now(UTC)
    counts: Counter[str] = Counter()
    # Held from the scan to the last write, so no record a failed publish then removes is counted.
    with (settings.state / "publish.lock").open("a+b") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        cited = sorted(citations(settings))
        on_disk = _versions_on_disk(settings)
        times, history = _landed_versions(settings)
        filed_corrections = [item for items in corrections.list_for(settings).values() for item in items]
        owner_sources = {(item.source.source_id, item.source.version): item.source for item in filed_corrections}
        corrected = {(item.original, item.original_version): item.source for item in filed_corrections}
        restored = set(cited) | owner_sources.keys() | corrected.keys()
        for entry in history.values():
            source_id, _, version = entry.citation.rpartition("@")
            restored.add((source_id, version))
        paths: dict[str, set[str]] = {}
        for source_id, version in restored:
            if len(on_disk.get(version, ())) == 1:
                paths.setdefault(source_id, set()).add(on_disk[version][0])
        pages = documents.scan(settings) if any(uid.startswith(document_reads.PREFIX) for uid, _ in restored) else {}
        joined = documents.stubs(settings) if pages else {}
        for source_id, version in sorted(restored):
            uid = source_id.removeprefix(document_reads.PREFIX)
            page = documents.resolve_join(uid, pages, joined) if source_id.startswith(document_reads.PREFIX) else None
            if page and (exact := next((v for v in page.versions if v.sha.startswith(version)), None)):
                landed = times.get(f"{source_id}@{version}", now)
                source = document_reads.source_for(settings, page, exact, landed)
                counts[queue.restore_landed(db, replace(source, source_id=source_id, settled_at=landed))] += 1
                continue
            if captured := owner_sources.get((source_id, version)):
                landed = times.get(f"{source_id}@{version}", now)
                counts[queue.restore_landed(db, replace(captured, settled_at=landed))] += 1
                continue
            # A source keeps one file, so an older version takes the path its current version shows.
            found = paths.get(source_id, set())
            key = f"{source_id}@{version}"
            entry = history.get(key)
            path = entry.path if entry else next(iter(found)) if len(found) == 1 else ""
            counts["no_path"] += not path
            landed = times.get(key, now)
            routing = corrected.get((source_id, version))
            source = queue.Source(
                source_id,
                version,
                entry.family if entry else FAMILY,
                path,
                entry.scope if entry else routing.scope if routing else queue.RECOVERED,
                landed,
                state="landed",
                settled_at=landed,
                history_day=entry.day if entry else None,
                history_group=entry.group if entry else "",
                history_stretch=entry.stretch if entry else "",
                keys=routing.keys if routing else (),
            )
            counts[queue.restore_landed(db, source)] += 1
    return Requeued(len(cited), counts["added"], counts["settled"], counts["kept"], counts["no_path"])
