from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from datetime import datetime
from pathlib import Path

from hubhost.artifact_state import (
    Capture,
    Outcome,
    capture_failures,
    load_state,
    record_artifact,
    record_capture_failures,
)


def test_existing_sqlite_ledger_is_read_and_updated_in_place(tmp_path: Path) -> None:
    path = tmp_path / "capture.sqlite"
    scan = datetime(2026, 10, 1, 10, 20)
    metadata = {
        "thread_capture": {"chat": {"missing-thread": "prior-stamp"}},
        "thread_capture_scan": {"chat": scan.isoformat()},
        "capture_failures": {"chat": {"missing-thread": "interrupted"}},
    }
    row = {"state": "pending", "attempts": 2, "reason": "offline", "object": "originals/file"}
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("CREATE TABLE metadata (id INTEGER PRIMARY KEY, value TEXT NOT NULL)")
        db.execute("CREATE TABLE artifacts (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        db.execute("INSERT INTO metadata VALUES (1, ?)", (json.dumps(metadata),))
        db.execute("INSERT INTO artifacts VALUES (?, ?)", ("artifact", json.dumps(row)))
    identity = path.stat().st_ino

    capture = Capture(path, "chat")
    assert capture.last_scan() == scan
    assert load_state(path)["artifacts"]["artifact"] == row
    assert capture_failures(path, "chat") == {"missing-thread": "interrupted"}
    assert capture.take(["latest-thread"]) == ["missing-thread", "latest-thread"]
    capture.settle(["missing-thread"])
    assert record_capture_failures(path, "chat", {}, {"missing-thread"}) == {}
    assert capture_failures(path, "chat") == {}
    assert Capture(path, "chat", dry_run=True).take([]) == ["latest-thread"]

    final = record_artifact(path, "artifact", Outcome(extract_rel="raw/file.md"), scan.isoformat())
    assert (final["state"], final["object"], final["extract"]) == ("extracted", "originals/file", "raw/file.md")
    assert path.stat().st_ino == identity
    assert load_state(path)["artifacts"]["artifact"] == final


def test_later_capture_owns_its_pending_work_and_keeps_terminal_artifact_failures(tmp_path: Path) -> None:
    path = tmp_path / "capture.sqlite"
    early, later = Capture(path, "chat"), Capture(path, "chat")
    early.take(["thread"])
    assert later.take([]) == ["thread"]
    early.settle(["thread"])
    assert Capture(path, "chat", dry_run=True).take([]) == ["thread"]
    later.settle(["thread"])
    assert Capture(path, "chat", dry_run=True).take([]) == []

    first = record_artifact(path, "artifact", Outcome(reason="offline"), "first")
    assert first["state"] == "pending"
    record_artifact(path, "artifact", Outcome(reason="denied", last_error="gone"), "later", permanent=True)
    final = load_state(path)["artifacts"]["artifact"]
    assert (final["state"], final["reason"], final["last_error"]) == ("permanent", "denied", "gone")
    assert final["attempts"] > first["attempts"]
