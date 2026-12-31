"""Offer settled document versions to intake and resolve their evidence."""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime

from hubcore import documents, queue, versions
from hubcore.documents import Document, Version
from hubcore.settings import Settings

PREFIX = queue.DOCUMENT_TEXT + ":"
# A document is read in one call. A longer extract is a data export or a manual: search still finds its text.
MAX_PARTS = 6


def _first(page: Document, version: Version) -> datetime:
    first = documents.first_share(page, version)
    return min(first.at, version.first_shared) if first else version.first_shared


def source_for(settings: Settings, page: Document, version: Version, now: datetime) -> queue.Source:
    share = documents.first_share(page, version)
    day = _first(page, version).astimezone(settings.timezone).date()
    header = [
        "Source type: document",
        f"Title: {json.dumps(version.label or page.title, ensure_ascii=False)}",
        f"First shared: {day}",
    ]
    if any(o.sensitive for o in page.occurrences):
        header.append("The sharing context is sensitive. Keep any personal details sensitive.")
    if share:
        header.append(f"Shared in: {json.dumps(share.place, ensure_ascii=False)}")
        if share.words:
            header.append(f"Sharing words (context only): {json.dumps(share.words, ensure_ascii=False)}")
    return queue.Source(
        PREFIX + page.uid,
        version.sha[:16],
        queue.DOCUMENT_TEXT,
        page.path.relative_to(settings.root).as_posix(),
        page.scope or "shared",
        now,
        context="\n".join(header),
    )


def joined_sources(settings: Settings) -> dict[str, str]:
    joined = documents.stubs(settings)
    targets: dict[str, str] = {uid: uid for uid in joined.values()}
    return {PREFIX + uid: PREFIX + target for uid in joined if (target := documents.resolve_join(uid, targets, joined))}


def offer(settings: Settings, db: sqlite3.Connection) -> int:
    """Refresh pending scopes and offer the newest settled version, including after joins."""
    since = settings.librarian.read_documents_from
    rows = db.execute(
        f"SELECT source_id, version, scope, state, seen_at, {queue.WAS_READ} FROM source_versions WHERE family = ?",
        (queue.UNREAD, queue.DOCUMENT_TEXT),
    ).fetchall()
    if since is None and not rows:
        return 0
    aliases = joined_sources(settings)
    waiting = set()
    read_pages = set()
    read_versions = set()
    now = datetime.now(UTC)
    today = now.astimezone(settings.timezone).date()
    pages = documents.scan(settings)
    read = set()
    for source_id, key, scope, state, seen_at, was_read in rows:
        uid = (aliases.get(source_id) or source_id).removeprefix(PREFIX)
        page = pages.get(uid)
        if was_read:
            day = datetime.fromisoformat(seen_at).astimezone(settings.timezone).date()
            read_pages.add(uid)
            read_versions.add((uid, key))
            if day >= today:
                waiting.add(uid)
        if state in {"due", "retrying"}:
            waiting.add(uid)
            if page and scope != (page.scope or "shared"):
                scope = page.scope or "shared"
                queue.update_scope(db, source_id, key, scope)
        read.add((key, scope))
    if since is None:
        return 0
    pending = {
        row[0]
        for row in db.execute(
            "SELECT source_id FROM source_versions WHERE family = ? AND state IN ('due', 'retrying', 'attention')",
            (documents.FAMILY,),
        )
    }
    limit = settings.librarian.part_chars * MAX_PARTS
    count = 0
    for page in pages.values():
        if page.uid in waiting or page.binding != "judged" or documents.PREFIX + page.uid in pending:
            continue
        version = next((v for v in page.versions if v.sha == page.latest), None)
        if (
            version is None
            or (page.uid, version.sha[:16]) in read_versions
            or (version.sha[:16], page.scope or "shared") in read
        ):
            continue
        if page.uid not in read_pages and _first(page, version).astimezone(settings.timezone).date() < since:
            continue
        if _size(settings, version) > limit:
            continue
        source = source_for(settings, page, version, now)
        count += queue.enqueue(db, source)
        read.add((source.version, source.scope))
    return count


def _size(settings: Settings, version: Version) -> int:
    try:
        return sum(path.stat().st_size for path in documents.extract_files(settings, version.extract))
    except (OSError, ValueError):
        return 0


def _page(settings: Settings, source: queue.Source) -> tuple[Document, Version]:
    path = documents.confined(settings, source.path, text=True)
    text = path.read_text(encoding="utf-8")
    page = documents.parse(text, path)
    if not page and documents.joined_into(text, path.stem):
        page = documents.resolve_join(path.stem, documents.scan(settings), documents.stubs(settings))
    if page:
        for version in page.versions:
            if version.sha[:16] == source.version:
                return page, version
    raise ValueError("document: missing version")


def _text(settings: Settings, version: Version) -> str:
    paths = documents.extract_files(settings, version.extract)
    # A long extract is cut into parts at any character, so the parts join with nothing between them.
    return "".join(versions.body(path.read_text(encoding="utf-8")).removeprefix("\n") for path in paths)


def extract(settings: Settings, source: queue.Source) -> str:
    _, version = _page(settings, source)
    return _text(settings, version)
