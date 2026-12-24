"""The file capture ledger, for artifacts and upstream threads.

First write imports the legacy JSON under the same lock and keeps it for rollback.
SQLite failures stop capture rather than resetting retry or discovery state.
"""

from __future__ import annotations

import fcntl
import json
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from uuid import UUID, uuid4

STATE_PENDING = "pending"
STATE_EXTRACTED = "extracted"
STATE_PERMANENT = "permanent"
LAST_ERROR_CAP = 200


@dataclass
class Outcome:
    """One artifact result. A missing reason means extraction succeeded."""

    reason: str | None = None
    last_error: str = ""
    object_rel: str | None = None
    extract_rel: str | None = None
    content_sha: str | None = None


def ledger_artifacts(ledger: dict[str, Any]) -> dict[str, Any]:
    """Return the artifact rows, creating the bucket if needed."""
    bucket = ledger.get("artifacts")
    if not isinstance(bucket, dict):
        bucket = {}
        ledger["artifacts"] = bucket
    return bucket


def apply_outcome(
    bucket: dict[str, Any], key: str, outcome: Outcome, at: str, *, permanent: bool = False
) -> dict[str, Any]:
    """Record one occurrence's outcome in the ledger bucket and return the row.

    Transient failures stay pending and accumulate attempts. A permanent failure
    is visible immediately and stays out of normal retries. The caller classifies its reasons."""
    prior = bucket.get(key)
    row: dict[str, Any]
    if isinstance(prior, dict):
        row = prior
    else:
        row = {"attempts": 0}
        bucket[key] = row
    row["at"] = at
    if outcome.reason is None:
        row.update({"state": STATE_EXTRACTED, "reason": None, "last_error": ""})
    else:
        row["state"] = STATE_PERMANENT if permanent else STATE_PENDING
        row["reason"] = outcome.reason
        row["last_error"] = str(outcome.last_error or "")[:LAST_ERROR_CAP]
        try:
            attempts = int(row.get("attempts", 0))
        except (TypeError, ValueError):
            attempts = 0
        row["attempts"] = attempts + 1
    for column, value in (
        ("object", outcome.object_rel),
        ("extract", outcome.extract_rel),
        ("content_sha", outcome.content_sha),
    ):
        if value:
            row[column] = value
    return row


def _legacy_state(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.with_suffix(".json").read_text())
    except (OSError, ValueError):
        # Preserve the legacy collector's fail-open behavior for unreadable JSON.
        return {}
    return data if isinstance(data, dict) else {}


@contextmanager
def _connection(path: Path) -> Iterator[sqlite3.Connection]:
    target = f"{path.absolute().as_uri()}?mode=rw"
    try:
        with closing(sqlite3.connect(target, uri=True)) as db, db:
            yield db
    except sqlite3.Error as error:
        raise OSError("file capture ledger unavailable") from error


def load_state(path: Path, *, include_artifacts: bool = True) -> dict[str, Any]:
    if not path.exists():
        return _legacy_state(path)
    with _connection(path) as db:
        db.execute("BEGIN")
        data = _metadata(db)
        if include_artifacts:
            data["artifacts"] = {key: json.loads(row) for key, row in db.execute("SELECT key, value FROM artifacts")}
        return data


def _metadata(db: sqlite3.Connection) -> dict[str, Any]:
    row = db.execute("SELECT value FROM metadata WHERE id = 1").fetchone()
    return json.loads(row[0]) if row else {}


def _save_metadata(db: sqlite3.Connection, data: dict[str, Any]) -> None:
    metadata = {key: value for key, value in data.items() if key != "artifacts"}
    db.execute("INSERT OR REPLACE INTO metadata VALUES (1, ?)", (json.dumps(metadata),))


def _replace_state(db: sqlite3.Connection, data: dict[str, Any]) -> None:
    _save_metadata(db, data)
    db.execute("DELETE FROM artifacts")
    db.executemany(
        "INSERT INTO artifacts VALUES (?, ?)",
        ((key, json.dumps(row)) for key, row in ledger_artifacts(data).items()),
    )


@contextmanager
def _write(path: Path) -> Iterator[sqlite3.Connection]:
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(dir=path.parent) as scratch:
            temporary = Path(scratch) / "ledger"
            temporary.touch(mode=0o600)
            with _connection(temporary) as db:
                db.execute("CREATE TABLE metadata (id INTEGER PRIMARY KEY, value TEXT NOT NULL)")
                db.execute("CREATE TABLE artifacts (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
                _replace_state(db, _legacy_state(path))
            temporary.replace(path)
    with _connection(path) as db:
        yield db


def save_state(path: Path, data: dict[str, Any]) -> None:
    """Replace a maintenance snapshot while the caller holds the ledger lock."""
    with _write(path) as db:
        _replace_state(db, data)


def record_artifact(path: Path, key: str, outcome: Outcome, at: str, *, permanent: bool = False) -> dict[str, Any]:
    with state_lock(path), _write(path) as db:
        saved = db.execute("SELECT value FROM artifacts WHERE key = ?", (key,)).fetchone()
        bucket = {key: json.loads(saved[0])} if saved else {}
        row = apply_outcome(bucket, key, outcome, at, permanent=permanent)
        db.execute("INSERT OR REPLACE INTO artifacts VALUES (?, ?)", (key, json.dumps(row)))
        return row


def capture_failures(path: Path, family: str) -> dict[str, str]:
    return load_state(path, include_artifacts=False).get("capture_failures", {}).get(family, {})


def record_capture_failures(path: Path, family: str, failed: dict[str, str], recovered: set[str]) -> dict[str, str]:
    """Keep capture gaps visible in the ledger and return those not yet reported."""
    if not failed and not recovered:
        return {}
    with state_lock(path), _write(path) as db:
        ledger = _metadata(db)
        bucket = ledger.setdefault("capture_failures", {})
        prior = bucket.get(family, {})
        current = {key: reason for key, reason in prior.items() if key not in recovered}
        current.update(failed)
        if current != prior:
            bucket[family] = current
            _save_metadata(db, ledger)
        return {key: reason for key, reason in failed.items() if key not in prior}


@contextmanager
def state_lock(path: Path) -> Iterator[None]:
    lock_path = Path(path).with_suffix(".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("w") as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX)
            yield
        finally:
            fcntl.flock(stream, fcntl.LOCK_UN)


@dataclass(frozen=True)
class Capture:
    """A run's pending source IDs, kept before their raw files can enter the hub queue."""

    path: Path
    family: str
    dry_run: bool = False
    stamp: UUID = field(default_factory=uuid4, init=False)

    def last_scan(self) -> datetime | None:
        saved = load_state(self.path, include_artifacts=False).get("thread_capture_scan", {}).get(self.family)
        return datetime.fromisoformat(saved) if saved else None

    def scanned(self, started: datetime) -> None:
        if self.dry_run:
            return
        with state_lock(self.path), _write(self.path) as db:
            ledger = _metadata(db)
            scans = ledger.setdefault("thread_capture_scan", {})
            saved = scans.get(self.family)
            if not saved or datetime.fromisoformat(saved) < started:
                scans[self.family] = started.isoformat()
                _save_metadata(db, ledger)

    def take(self, found: list[str]) -> list[str]:
        def due(ledger: dict[str, Any]) -> list[str]:
            pending = ledger.get("thread_capture", {}).get(self.family, {})
            refused = ledger.get("thread_capture_refused", {}).get(self.family, {})
            # Older refusals were removed from pending and may no longer be listed upstream.
            return list(dict.fromkeys((*pending, *refused, *found)))

        if self.dry_run:
            return due(load_state(self.path, include_artifacts=False))
        with state_lock(self.path), _write(self.path) as db:
            ledger = _metadata(db)
            ids = due(ledger)
            if ids:
                ledger.setdefault("thread_capture", {})[self.family] = dict.fromkeys(ids, self.stamp.hex)
                _save_metadata(db, ledger)
            return ids

    def refuse(self, source_id: str, reason: str) -> bool:
        """Keep the thread pending and tell its owning run to report the first refusal."""
        if self.dry_run:
            return False
        with state_lock(self.path), _write(self.path) as db:
            ledger = _metadata(db)
            pending = ledger.get("thread_capture", {}).get(self.family, {})
            if pending.get(source_id) != self.stamp.hex:
                return False
            refused = ledger.setdefault("thread_capture_refused", {}).setdefault(self.family, {})
            if source_id in refused:
                return False
            refused[source_id] = reason
            _save_metadata(db, ledger)
            return True

    def settle(self, completed: list[str]) -> None:
        if self.dry_run or not completed:
            return
        with state_lock(self.path), _write(self.path) as db:
            ledger = _metadata(db)
            pending = ledger.get("thread_capture", {}).get(self.family, {})
            refused = ledger.get("thread_capture_refused", {}).get(self.family, {})
            for source_id in completed:
                # A concurrent run can take over an ID while this run is reading it.
                if pending.get(source_id) == self.stamp.hex:
                    del pending[source_id]
                    refused.pop(source_id, None)
            _save_metadata(db, ledger)
