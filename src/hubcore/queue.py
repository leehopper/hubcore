from __future__ import annotations

import fcntl
import hashlib
import json
import sqlite3
from collections.abc import Callable, Iterable, Mapping
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, date, datetime
from itertools import islice
from pathlib import Path

from hubcore.records import RECORD_IDS
from hubcore.settings import Settings

DOCUMENT_TEXT = "document-text"
STATES = ("due", "retrying", "landed", "skipped", "attention")
# Skip reasons the core gives itself. A version skipped as UNREAD was never read, so a later
# version is not compared with it.
UNREAD = "the file changed before this version was read"
NOTHING_NEW = "nothing was added or changed since the last version"
RECAPTURED = "an adapter recaptured this source"
FILED_FOR_SEARCH = "filed_for_search"
SETTLED_BY_CODE = "source prefix settled by code"
AUTOMATED_NOTICE = "a bot or system notice"
# Starts the header line that `reopen --context` adds, so a new offer of the source keeps it.
REOPEN_NOTE = "note for this read: "
NO_FILED_CHANGES = "the recapture changed no filed evidence"
# A reread in progress still counts as read until it settles again.
WAS_READ = (
    f"(state = 'landed' OR (state = 'skipped' AND reason NOT IN (?, '{FILED_FOR_SEARCH}')) OR reread_was_read = 1)"
)
# The scope of a version rebuilt from the hub after the queue was lost. It is no scope name, and
# code that decides by a source's scope reads it as a source the queue does not know.
RECOVERED = "(recovered)"


@dataclass(frozen=True)
class Source:
    source_id: str
    version: str
    family: str
    path: str
    scope: str
    seen_at: datetime
    state: str = "due"
    reason: str = ""
    attempts: int = 0
    settled_at: datetime | None = None
    context: str = ""
    # The adapter's hash of what the version holds, when the file's bytes can change without it.
    fingerprint: str = ""
    doubts: tuple[str, ...] = ()
    reread_was_read: bool = False
    recapture: bool = False
    history_day: date | None = None
    history_group: str = ""
    history_stretch: str = ""
    keys: tuple[str, ...] = ()
    automated_notice: bool = False

    @property
    def rereading(self) -> bool:
        return self.recapture or bool(self.doubts)

    @property
    def names_records(self) -> bool:
        """Every doubt names a filed record, so a reread can replace those records and leave the rest."""
        return bool(self.doubts) and all(RECORD_IDS.search(doubt) for doubt in self.doubts)


def utc_iso(now: datetime) -> str:
    if now.tzinfo is None:
        raise ValueError("time must include a timezone")
    return now.astimezone(UTC).isoformat()


def _columns(db: sqlite3.Connection) -> set[str]:
    return {row[1] for row in db.execute("PRAGMA table_info(source_versions)")}


def open_db(settings: Settings, *, readonly: bool = False) -> sqlite3.Connection:
    if readonly:
        # A missing queue is a fault to report, not an empty one.
        database = settings.state / "queue.sqlite"
        if not database.is_file():
            raise sqlite3.OperationalError("queue is missing")
        db = sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)
        db.row_factory = sqlite3.Row
        return db
    settings.state.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(settings.state / "queue.sqlite")
    # Search citations read the committed queue while a writer is active.
    db.execute("PRAGMA journal_mode=WAL")
    db.row_factory = sqlite3.Row
    db.execute("""
        CREATE TABLE IF NOT EXISTS source_versions (
            source_id TEXT NOT NULL, version TEXT NOT NULL, family TEXT NOT NULL,
            path TEXT NOT NULL, scope TEXT NOT NULL, seen_at TEXT NOT NULL,
            state TEXT NOT NULL CHECK (state IN ('due', 'retrying', 'landed', 'skipped', 'attention')),
            reason TEXT NOT NULL DEFAULT '', attempts INTEGER NOT NULL DEFAULT 0,
            settled_at TEXT, PRIMARY KEY (source_id, version)
        )
    """)
    columns = _columns(db)
    for name, definition in (
        ("context", "TEXT NOT NULL DEFAULT ''"),
        ("fingerprint", "TEXT NOT NULL DEFAULT ''"),
        ("doubts", "TEXT NOT NULL DEFAULT '[]'"),
        ("reread_was_read", "INTEGER NOT NULL DEFAULT 0"),
        ("recapture", "INTEGER NOT NULL DEFAULT 0"),
        ("history_day", "TEXT"),
        ("history_group", "TEXT NOT NULL DEFAULT ''"),
        ("history_stretch", "TEXT NOT NULL DEFAULT ''"),
        ("keys", "TEXT NOT NULL DEFAULT '[]'"),
        ("refused_quotes", "TEXT NOT NULL DEFAULT '[]'"),
        ("automated_notice", "INTEGER NOT NULL DEFAULT 0"),
    ):
        if name not in columns:
            db.execute(f"ALTER TABLE source_versions ADD COLUMN {name} {definition}")
    db.execute("CREATE TABLE IF NOT EXISTS markers (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    db.commit()
    return db


def content_version(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()[:16]


def file_version(path: Path) -> str:
    return content_version(path.read_bytes())


def source_path(settings: Settings, relative: str) -> Path:
    path = Path(relative)
    resolved = (settings.root / path).resolve()
    if path.is_absolute() or not resolved.is_relative_to(settings.root) or resolved == settings.root:
        raise ValueError("path: must be a file under hub.root")
    return resolved


def current_bytes(settings: Settings, source: Source) -> bytes | None:
    """Resolve a document extract or return the working bytes matching this queued version."""
    if source.family == DOCUMENT_TEXT:
        from hubcore.document_reads import extract

        try:
            return extract(settings, source).encode()
        except (OSError, ValueError):
            return None
    try:
        content = source_path(settings, source.path).read_bytes()
    except (OSError, ValueError):
        return None
    return content if content_version(content) == source.version else None


def enqueue(db: sqlite3.Connection, source: Source, *, supersede_unread: bool = False) -> bool:
    # The id is written into record lines, so it must be one printable token.
    if not source.source_id or not source.source_id.isprintable() or any(c.isspace() for c in source.source_id):
        raise ValueError("source_id: must be one printable token")
    if source.context:
        # An adapter's header can quote another file, so any later read takes the newest one.
        with db:
            row = db.execute(
                "SELECT context FROM source_versions WHERE source_id = ? AND version = ?",
                (source.source_id, source.version),
            ).fetchone()
            if row is not None:
                notes = [line for line in row[0].splitlines() if line.startswith(REOPEN_NOTE)]
                db.execute(
                    "UPDATE source_versions SET context = ? WHERE source_id = ? AND version = ?",
                    ("\n".join([source.context, *notes]), source.source_id, source.version),
                )
    if source.fingerprint and not source.recapture and source.history_day is None:
        # Capture can rewrite a file when nothing in it changed for the hub. Such a version is
        # not queued: the last version read already holds what it holds.
        read = db.execute(
            "SELECT fingerprint FROM source_versions WHERE source_id = ? "
            f"AND {WAS_READ} ORDER BY seen_at DESC, rowid DESC LIMIT 1",
            (source.source_id, UNREAD),
        ).fetchone()
        if read is not None and read[0] == source.fingerprint:
            return False
    promoted = False
    seen = utc_iso(source.seen_at)
    history_day = source.history_day.isoformat() if source.history_day else None
    state, reason, settled = ("skipped", FILED_FOR_SEARCH, seen) if history_day else ("due", "", None)
    with db:
        cursor = db.execute(
            """INSERT OR IGNORE INTO source_versions
               (source_id, version, family, path, scope, seen_at, context, fingerprint, recapture,
                state, reason, settled_at, history_day, history_group, keys, automated_notice)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                source.source_id,
                source.version,
                source.family,
                source.path,
                source.scope,
                seen,
                source.context,
                source.fingerprint,
                source.recapture,
                state,
                reason,
                settled,
                history_day,
                source.history_group,
                json.dumps(source.keys),
                source.automated_notice,
            ),
        )
        if cursor.rowcount == 0:
            # The file holds these bytes again, so a version that was closed as never read is due once more.
            cursor = db.execute(
                "UPDATE source_versions SET state = ?, reason = ?, settled_at = ?, seen_at = ? "
                "WHERE source_id = ? AND version = ? AND state = 'skipped' AND reason = ?",
                (state, reason, settled, seen, source.source_id, source.version, UNREAD),
            )
        if history_day:
            previous = db.execute(
                "SELECT history_stretch FROM source_versions WHERE source_id = ? AND history_stretch != '' "
                "ORDER BY seen_at DESC, rowid DESC LIMIT 1",
                (source.source_id,),
            ).fetchone()
            if previous:
                db.execute(
                    "UPDATE source_versions SET history_stretch = ? WHERE source_id = ? AND version = ? "
                    "AND history_stretch = ''",
                    (previous[0], source.source_id, source.version),
                )
            db.execute(
                """UPDATE source_versions SET history_day = ?, history_group = ?,
                   state = CASE WHEN state IN ('due', 'retrying') AND doubts = '[]' AND recapture = 0
                                THEN 'skipped' ELSE state END,
                   reason = CASE WHEN state IN ('due', 'retrying') AND doubts = '[]' AND recapture = 0
                                 THEN ? ELSE reason END,
                   settled_at = CASE WHEN state IN ('due', 'retrying') AND doubts = '[]' AND recapture = 0
                                     THEN ? ELSE settled_at END
                   """
                "WHERE source_id = ? AND history_day IS NULL",
                (history_day, source.history_group, FILED_FOR_SEARCH, seen, source.source_id),
            )
            db.execute(
                "UPDATE source_versions SET scope = ? WHERE source_id = ? AND scope = ?",
                (source.scope, source.source_id, RECOVERED),
            )
        if supersede_unread:
            db.execute(
                "UPDATE source_versions SET state = CASE WHEN reread_was_read = 1 THEN 'landed' ELSE 'skipped' END, "
                "reason = CASE WHEN reread_was_read = 1 THEN '' ELSE ? END, settled_at = ?, reread_was_read = 0 "
                "WHERE source_id = ? AND version != ? AND state IN ('due', 'retrying') "
                "AND history_day IS ? AND doubts = '[]' AND recapture = 0",
                (UNREAD, seen, source.source_id, source.version, history_day),
            )
        if source.recapture:
            # A plain offer can race the recapture offer for the same bytes. Give the explicit
            # recapture precedence and close older unfinished reads in the same transaction.
            promoted = (
                db.execute(
                    "UPDATE source_versions SET recapture = 1, state = 'due', reason = '', "
                    "settled_at = NULL, attempts = 0 WHERE source_id = ? AND version = ? AND recapture = 0",
                    (source.source_id, source.version),
                ).rowcount
                == 1
            )
            db.execute(
                "UPDATE source_versions SET state = 'skipped', reason = ?, settled_at = ?, "
                "doubts = '[]', reread_was_read = 0 "
                "WHERE source_id = ? AND version != ? AND seen_at <= "
                "(SELECT seen_at FROM source_versions WHERE source_id = ? AND version = ?) "
                "AND state IN ('due', 'retrying', 'attention')",
                (
                    RECAPTURED,
                    utc_iso(source.seen_at),
                    source.source_id,
                    source.version,
                    source.source_id,
                    source.version,
                ),
            )
        # A version requeued after its file changed has no path; the source's file is this one,
        # so a new version is compared with what was read before instead of read whole.
        db.execute(
            "UPDATE source_versions SET path = ? WHERE source_id = ? AND path = ''", (source.path, source.source_id)
        )
    return cursor.rowcount == 1 or promoted


def restore_landed(db: sqlite3.Connection, source: Source, *, reopen: Callable[[], bool] | None = None) -> str:
    """Record a version the vault shows was read: `added`, `settled` from due or retrying, or `kept`."""
    with db:
        if reopen is not None and not reopen():
            raise ValueError("source: original version could not be reopened")
        history_day = source.history_day.isoformat() if source.history_day else None
        cursor = db.execute(
            """INSERT OR IGNORE INTO source_versions
               (source_id, version, family, path, scope, seen_at, state, settled_at,
                history_day, history_group, history_stretch, context, keys)
               VALUES (?, ?, ?, ?, ?, ?, 'landed', ?, ?, ?, ?, ?, ?)""",
            (
                source.source_id,
                source.version,
                source.family,
                source.path,
                source.scope,
                utc_iso(source.seen_at),
                utc_iso(source.settled_at or source.seen_at),
                history_day,
                source.history_group,
                source.history_stretch,
                source.context,
                json.dumps(source.keys),
            ),
        )
        if cursor.rowcount:
            return "added"
        if history_day:
            db.execute(
                "UPDATE source_versions SET history_day = ?, history_group = ?, history_stretch = ? "
                "WHERE source_id = ? AND version = ? AND history_stretch = ''",
                (history_day, source.history_group, source.history_stretch, source.source_id, source.version),
            )
        cursor = db.execute(
            "UPDATE source_versions SET state = 'landed', reason = '', settled_at = ? "
            "WHERE source_id = ? AND version = ? AND doubts = '[]' AND recapture = 0 "
            "AND (state IN ('due', 'retrying') OR (? AND state = 'skipped' AND reason = ?))",
            (
                utc_iso(source.settled_at or source.seen_at),
                source.source_id,
                source.version,
                bool(history_day),
                FILED_FOR_SEARCH,
            ),
        )
    return "settled" if cursor.rowcount else "kept"


def _source(row: sqlite3.Row) -> Source:
    values = dict(row)
    values.pop("refused_quotes", None)
    values["doubts"] = tuple(json.loads(values.get("doubts", "[]")))
    values["keys"] = tuple(json.loads(values.get("keys", "[]")))
    values["reread_was_read"] = bool(values.get("reread_was_read", False))
    values["recapture"] = bool(values.get("recapture", False))
    values["automated_notice"] = bool(values.get("automated_notice", False))
    values["seen_at"] = datetime.fromisoformat(values["seen_at"])
    values["settled_at"] = datetime.fromisoformat(values["settled_at"]) if values["settled_at"] else None
    if day := values.get("history_day"):
        values["history_day"] = date.fromisoformat(day)
    return Source(**values)


def get(db: sqlite3.Connection, source_id: str, version: str) -> Source | None:
    row = db.execute(
        "SELECT * FROM source_versions WHERE source_id = ? AND version = ?", (source_id, version)
    ).fetchone()
    return _source(row) if row else None


def sources_at_path(db: sqlite3.Connection, path: str, version: str) -> list[Source]:
    return [
        _source(row)
        for row in db.execute("SELECT * FROM source_versions WHERE path = ? AND version = ?", (path, version))
    ]


def source_at_path(settings: Settings, path: str, version: str) -> Source | None:
    """Look up a version by path if it landed or was read before the current reread."""
    try:
        with closing(open_db(settings, readonly=True)) as db:
            row = db.execute(
                "SELECT * FROM source_versions WHERE path = ? AND version = ? "
                "AND (state = 'landed' OR reread_was_read = 1) LIMIT 1",
                (path, version),
            ).fetchone()
            return _source(row) if row else None
    except sqlite3.Error:
        return None


def recent_skips(db: sqlite3.Connection, since: datetime, *, other_than: str) -> list[Source]:
    """Recent writer skips, newest first."""
    rows = db.execute(
        "SELECT * FROM source_versions WHERE state = 'skipped' AND settled_at >= ? AND family != ? "
        "AND reason NOT IN (?, ?, ?, ?, ?, ?, ?) ORDER BY settled_at DESC, source_id, version",
        (
            utc_iso(since),
            other_than,
            AUTOMATED_NOTICE,
            SETTLED_BY_CODE,
            UNREAD,
            NOTHING_NEW,
            RECAPTURED,
            FILED_FOR_SEARCH,
            NO_FILED_CHANGES,
        ),
    )
    return [source for row in rows if (source := _source(row)) is not None]


def recaptures(db: sqlite3.Connection) -> dict[str, Source]:
    """The latest recapture per source, including work still due."""
    if "recapture" not in {row[1] for row in db.execute("PRAGMA table_info(source_versions)")}:
        return {}
    latest: dict[str, Source] = {}
    for row in db.execute("SELECT * FROM source_versions WHERE recapture = 1 ORDER BY seen_at DESC, rowid DESC"):
        if row["source_id"] not in latest:
            latest[row["source_id"]] = _source(row)
    return latest


def repair_versions(db: sqlite3.Connection, source: Source) -> frozenset[str]:
    if source.history_day is not None:
        return frozenset(
            row[0]
            for row in db.execute(
                "SELECT version FROM source_versions WHERE source_id = ? AND history_day IS NOT NULL",
                (source.source_id,),
            )
        )
    if not source.recapture:
        return frozenset({source.version})
    rows = db.execute(
        "SELECT version FROM source_versions WHERE source_id = ? AND seen_at <= ?",
        (source.source_id, utc_iso(source.seen_at)),
    )
    return frozenset(row[0] for row in rows)


def update_scope(db: sqlite3.Connection, source_id: str, version: str, scope: str) -> None:
    with db:
        db.execute(
            "UPDATE source_versions SET scope = ? WHERE source_id = ? AND version = ? AND state IN ('due', 'retrying')",
            (scope, source_id, version),
        )


def due(db: sqlite3.Connection, limit: int, family: str = "", other_than: str = "") -> list[Source]:
    """Due versions in the order seen, only of `family` when given, and none of `other_than`.

    A history day is read with its stretch, so it is due here only when its doubts name records.
    """
    rows = db.execute(
        "SELECT * FROM source_versions WHERE state IN ('due', 'retrying') AND (? = '' OR family = ?) "
        "AND family != ? ORDER BY seen_at, source_id, version",
        (family, family, other_than),
    )
    found = (source for row in rows if (source := _source(row)).history_day is None or source.names_records)
    return list(islice(found, limit if limit >= 0 else None))


def history_sources(db: sqlite3.Connection, since: date, until: date) -> list[Source]:
    """The latest filed version per day, including settled neighbors needed to rebuild stretches."""
    if "history_day" not in _columns(db):
        return []
    rows = db.execute(
        """WITH selected AS (SELECT * FROM source_versions WHERE history_day BETWEEN ? AND ?),
           stretches AS (SELECT DISTINCT history_group, history_stretch FROM selected WHERE history_stretch != '')
           SELECT s.* FROM source_versions s JOIN (
               SELECT rowid, row_number() OVER (PARTITION BY source_id ORDER BY
                   (state IN ('due', 'retrying') AND doubts != '[]') DESC,
                   seen_at DESC, rowid DESC) AS newest
               FROM source_versions WHERE history_day BETWEEN ? AND ?
               OR (history_group, history_stretch) IN stretches
           ) h ON s.rowid = h.rowid WHERE h.newest = 1 ORDER BY history_group, history_day""",
        (since.isoformat(), until.isoformat(), since.isoformat(), until.isoformat()),
    )
    return [_source(row) for row in rows]


def history_due(source: Source) -> bool:
    if source.names_records:
        return False
    return source.state in {"due", "retrying"} or (source.state == "skipped" and source.reason == FILED_FOR_SEARCH)


def reopen_target(db: sqlite3.Connection, source_id: str, version: str) -> Source | None:
    """The version that will be reread, including a replacement for the cited version."""
    source = get(db, source_id, version)
    if source and source.history_day is not None:
        row = db.execute(
            "SELECT * FROM source_versions WHERE source_id = ? AND history_day IS NOT NULL "
            "ORDER BY seen_at DESC, rowid DESC LIMIT 1",
            (source_id,),
        ).fetchone()
        return _source(row)
    if source and "recapture" in _columns(db):
        row = db.execute(
            "SELECT * FROM source_versions WHERE source_id = ? AND recapture = 1 AND seen_at >= ? "
            "ORDER BY seen_at DESC, rowid DESC LIMIT 1",
            (source_id, utc_iso(source.seen_at)),
        ).fetchone()
        if row:
            return _source(row)
    return source


def reopen(settings: Settings, source_id: str, version: str, reasons: Iterable[str], *, context: str = "") -> bool:
    """Schedule a reread with its doubts and any added context."""
    with closing(open_db(settings)) as db, (settings.state / "publish.lock").open("a+b") as lock, db:
        fcntl.flock(lock, fcntl.LOCK_EX)
        return reopen_row(settings, db, source_id, version, reasons, context=context)


RULES_CHANGED = "filed under earlier rules"


def reread(settings: Settings, source_id: str) -> bool:
    """Schedule a fresh read of a source under changed rules, with every record it gave open to change.

    An edited source is read a version at a time, so each version that filed records is read again,
    and the newest one also when it filed none.
    """
    from hubcore.publish import filing_id
    from hubcore.records import cited_lines

    with closing(open_db(settings)) as db, (settings.state / "publish.lock").open("a+b") as lock, db:
        fcntl.flock(lock, fcntl.LOCK_EX)
        newest = db.execute(
            "SELECT * FROM source_versions WHERE source_id = ? ORDER BY seen_at DESC, rowid DESC LIMIT 1",
            (source_id,),
        ).fetchone()
        if newest is None:
            return False
        if _source(newest).history_day is not None or newest["family"] == "document":
            raise ValueError("reread: use hub history for dated history and hub bind for a shared file")
        filed: dict[str, list[str]] = {newest["version"]: []}
        for path, line, (cited, version) in cited_lines(settings):
            if cited == source_id:
                filed.setdefault(version, []).append(filing_id(settings, path, line))
        for version, records in filed.items():
            reason = f"{RULES_CHANGED}: {', '.join(records)}" if records else "bad_reply"
            if not reopen_row(settings, db, source_id, version, [reason]):
                return False
        return True


def reopen_skip(settings: Settings, sampled: Source, doubt: str) -> bool:
    """Reopen the exact skip the judge saw while its version is still current."""
    with closing(open_db(settings)) as db, (settings.state / "publish.lock").open("a+b") as lock, db:
        fcntl.flock(lock, fcntl.LOCK_EX)
        current = reopen_target(db, sampled.source_id, sampled.version)
        if current is None or current != sampled or current.state != "skipped" or current.settled_at is None:
            return False
        if current_bytes(settings, current) is None:
            return False
        cursor = db.execute(
            "UPDATE source_versions SET state = 'due', reason = '', attempts = 0, settled_at = NULL, "
            "doubts = ?, reread_was_read = 0 "
            "WHERE source_id = ? AND version = ? AND state = 'skipped' AND settled_at = ?",
            (json.dumps([doubt]), sampled.source_id, sampled.version, utc_iso(current.settled_at)),
        )
        return cursor.rowcount == 1


def reopen_row(
    settings: Settings,
    db: sqlite3.Connection,
    source_id: str,
    version: str,
    reasons: Iterable[str],
    *,
    context: str = "",
) -> bool:
    """Reopen a row inside the caller's transaction and publish lock."""
    from hubcore.publish import _cited_files, validate_reopen_reasons

    if isinstance(reasons, str):
        reasons = (reasons,)
    new_doubts = [reason.strip() for reason in reasons if reason.strip()]
    if not new_doubts:
        raise ValueError("reopen: at least one reason is required")
    source = reopen_target(db, source_id, version)
    if source is None:
        return False
    version = source.version
    versions = repair_versions(db, source)
    validate_reopen_reasons(settings, source_id, versions, new_doubts)
    rereading = source.recapture or bool(_cited_files(settings, source_id, versions))
    doubts = tuple(dict.fromkeys([*source.doubts, *new_doubts])) if rereading else ()
    if rereading and source.state in {"due", "retrying"}:
        if doubts != source.doubts:
            db.execute(
                "UPDATE source_versions SET doubts = ? WHERE source_id = ? AND version = ?",
                (json.dumps(doubts), source_id, version),
            )
    else:
        cursor = db.execute(
            """UPDATE source_versions SET state = 'due', reason = '', attempts = 0, settled_at = NULL, doubts = ?,
                   reread_was_read = (? AND
                       (reread_was_read OR state = 'landed' OR (state = 'skipped' AND reason NOT IN (?, ?))))
               WHERE source_id = ? AND version = ? AND state = ?""",
            (json.dumps(doubts), rereading, UNREAD, FILED_FOR_SEARCH, source_id, version, source.state),
        )
        if cursor.rowcount != 1:
            return False
    context = " ".join(context.split())
    if context:
        context = REOPEN_NOTE + context
    if context and f"\n{context}\n" not in f"\n{source.context}\n":
        separator = "\n" if source.context and not source.context.endswith("\n") else ""
        db.execute(
            "UPDATE source_versions SET context = ? WHERE source_id = ? AND version = ?",
            (source.context + separator + context, source_id, version),
        )
    return True


def settle(db: sqlite3.Connection, source_id: str, version: str, state: str, reason: str, *, now: datetime) -> None:
    settle_many(db, [(source_id, version)], state, reason, now=now)


def settle_many(
    db: sqlite3.Connection,
    citations: Iterable[tuple[str, str]],
    state: str,
    reason: str,
    *,
    now: datetime,
    history_stretch: str | None = None,
    refused: bool = False,
    refused_quotes: Mapping[tuple[str, str], list[str]] | None = None,
) -> None:
    if state not in {"landed", "skipped", "retrying", "attention"}:
        raise ValueError("state: invalid settlement")
    if state in {"skipped", "attention"} and not reason.strip():
        raise ValueError("reason: required for skipped or attention")
    timestamp = utc_iso(now) if state != "retrying" else None
    settled = state in {"landed", "skipped"}
    attempt = int(refused or state == "retrying")
    previews = refused_quotes or {}
    with db:
        for source_id, version in citations:
            source_previews = previews.get((source_id, version))
            new_previews = None
            if settled:
                new_previews = "[]"
            elif source_previews:
                new_previews = json.dumps(source_previews)
            cursor = db.execute(
                """UPDATE source_versions SET state = ?, reason = ?, refused_quotes = coalesce(?, refused_quotes),
                   attempts = CASE WHEN ? AND state IN ('landed', 'skipped') THEN 1 ELSE attempts + ? END,
                   settled_at = ?,
                   history_stretch = coalesce(?, history_stretch),
                   doubts = CASE WHEN ? THEN '[]' ELSE doubts END,
                   reread_was_read = CASE WHEN ? THEN 0 WHEN ? AND state = 'landed' THEN 1 ELSE reread_was_read END
               WHERE source_id = ? AND version = ? AND
                   (state NOT IN ('landed', 'skipped') OR (? AND history_day IS NOT NULL))""",
                (
                    state,
                    reason,
                    new_previews,
                    refused and history_stretch is not None,
                    attempt,
                    timestamp,
                    history_stretch,
                    settled,
                    settled,
                    history_stretch is not None,
                    source_id,
                    version,
                    history_stretch is not None,
                ),
            )
            if not cursor.rowcount:
                known = get(db, source_id, version) is not None
                raise ValueError("source: version is already settled" if known else "source: version is not queued")


def counts(db: sqlite3.Connection) -> dict[str, int]:
    result: dict[str, int] = dict.fromkeys(STATES, 0)
    result.update(dict(db.execute("SELECT state, COUNT(*) FROM source_versions GROUP BY state")))
    return result


def seen_ids(db: sqlite3.Connection, prefix: str = "") -> list[str]:
    """Every source id the queue holds in any state, sorted, optionally only those starting with the prefix."""
    rows = db.execute(
        "SELECT DISTINCT source_id FROM source_versions WHERE substr(source_id, 1, ?) = ? ORDER BY source_id",
        (len(prefix), prefix),
    )
    return [row[0] for row in rows]


def newest_by_family(db: sqlite3.Connection) -> dict[str, datetime]:
    """When each family's newest source version was seen."""
    rows = db.execute("SELECT family, MAX(seen_at) FROM source_versions GROUP BY family")
    return {row[0]: datetime.fromisoformat(row[1]) for row in rows}


def oldest_unsettled(db: sqlite3.Connection) -> datetime | None:
    row = db.execute("SELECT MIN(seen_at) FROM source_versions WHERE state IN ('due', 'retrying')").fetchone()
    return datetime.fromisoformat(row[0]) if row[0] else None


def attention_ids(db: sqlite3.Connection) -> list[str]:
    return [
        row[0]
        for row in db.execute(
            "SELECT source_id FROM source_versions WHERE state = 'attention' "
            "ORDER BY seen_at, source_id, version LIMIT 3"
        )
    ]


def overdue_count(db: sqlite3.Connection, before: datetime) -> int:
    return db.execute(
        "SELECT COUNT(*) FROM source_versions WHERE state IN ('due', 'retrying') AND seen_at < ?",
        (utc_iso(before),),
    ).fetchone()[0]


def get_marker(db: sqlite3.Connection, key: str) -> str | None:
    row = db.execute("SELECT value FROM markers WHERE key = ?", (key,)).fetchone()
    return row[0] if row else None


def set_marker(db: sqlite3.Connection, key: str, value: str) -> None:
    with db:
        db.execute("INSERT OR REPLACE INTO markers VALUES (?, ?)", (key, value))


def _cited_path(db: sqlite3.Connection, source_id: str, version: str) -> str:
    row = db.execute(
        "SELECT path FROM source_versions WHERE source_id = ? AND (? = '' OR version = ?) "
        "ORDER BY seen_at DESC LIMIT 1",
        (source_id, version, version),
    ).fetchone()
    return row[0] if row else ""


def cited_path(settings: Settings, citation: str, *, db: sqlite3.Connection | None = None) -> str:
    """The file a record's citation names, as `source-id` or `source-id@version`, or an empty string.

    Read-only, so a reader can follow a citation without ever creating or changing the queue.
    """
    source_id, _, version = citation.rpartition("@") if "@" in citation else (citation, "", "")
    if not source_id or any(char.isspace() for char in citation):
        return ""
    try:
        if db is not None:
            return _cited_path(db, source_id, version)
        database = settings.state / "queue.sqlite"
        if database.is_file():
            with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as opened:
                return _cited_path(opened, source_id, version)
    except sqlite3.Error:
        return ""
    return ""
