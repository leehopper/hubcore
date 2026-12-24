from __future__ import annotations

import json
import shutil
import subprocess
import sys
from contextlib import closing
from datetime import UTC, date, datetime
from pathlib import Path

import pytest

from hubcore import health, queue
from hubcore.cli import main
from hubcore.layout import subjects
from hubcore.publish import publish, settle_filed
from hubcore.records import Record, citations
from hubcore.settings import Settings
from hubcore.topics import Growth, grow


def call(path: Path, *args: str) -> int:
    return main(["--settings", str(path), *args])


def out(capsys: pytest.CaptureFixture[str]) -> str:
    return capsys.readouterr().out


def landed_source(hub: Settings, path: Path, capsys: pytest.CaptureFixture[str], name: str = "capture") -> str:
    """Capture, commit, queue and publish one source as an adapter and the librarian would; its version."""
    assert call(path, "subject", "add", "--title", "Delivery", "--type", "project", "--scope", "scope-a") == 0
    uid = out(capsys).strip()
    source = hub.root / hub.layout.sources / f"{name}.txt"
    source.write_text("We agreed to proceed with the plan.", encoding="utf-8")
    subprocess.run(["git", "-C", str(hub.root), "add", "."], check=True)
    subprocess.run(
        ["git", "-C", str(hub.root), "-c", "user.name=a", "-c", "user.email=a@b.invalid", "commit", "-qm", "capture"],
        check=True,
    )
    offer = ("enqueue", "--family", "text", "--source-id", name, "--path", f"sources/{name}.txt", "--scope", "scope-a")
    assert call(path, *offer) == 0
    version = queue.file_version(source)
    records = path.parent / "records.json"
    row = {"subject": uid, "day": "2026-01-02", "kind": "decision", "statement": "Proceed."}
    records.write_text(json.dumps([row | {"quote": "We agreed to proceed"}]), encoding="utf-8")
    assert call(path, "publish", "--source-id", name, "--version", version, "--records", str(records)) == 0
    return version


def model_that_logs(path: Path) -> Path:
    log = path.parent / "calls.log"
    script = path.parent / "model.py"
    script.write_text(f"import sys\nopen({str(log)!r}, 'a').write('call\\n')\nsys.exit(1)\n", encoding="utf-8")
    with path.open("a") as stream:
        stream.write(f"\n[librarian]\ncommand = {json.dumps([sys.executable, str(script)])}\n")
    return log


def head(hub: Settings) -> str:
    return subprocess.run(["git", "-C", str(hub.root), "rev-parse", "HEAD"], capture_output=True, text=True).stdout


def test_a_lost_state_folder_is_reported_and_reads_do_not_remake_it(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    landed_source(hub, settings_path, capsys)
    shutil.rmtree(hub.state)
    assert call(settings_path, "health") == 0
    report = out(capsys)
    assert "search index is missing" in report and "queue is missing" in report
    assert call(settings_path, "status") == 1
    out(capsys)
    assert not hub.state.exists()


def test_requeue_lands_cited_versions_with_their_files_and_no_commit(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    with settings_path.open("a") as stream:
        stream.write("[reader]\nrecords = 3\n")
    version = landed_source(hub, settings_path, capsys)
    shutil.rmtree(hub.state)
    # Rebuilt in the wrong order: the index stores no source path for the record before the queue is back.
    assert call(settings_path, "init") == 0
    assert call(settings_path, "health") == 0
    assert "not in the queue" in out(capsys)
    before = head(hub)
    assert call(settings_path, "requeue") == 0
    assert json.loads(out(capsys)) == {"cited": 1, "added": 1, "settled": 0, "kept": 0, "no_path": 0}
    assert head(hub) == before
    with closing(queue.open_db(hub)) as db:
        found = queue.get(db, "capture", version)
    assert found is not None and found.state == "landed" and found.path == "sources/capture.txt"
    assert found.scope == queue.RECOVERED
    assert call(settings_path, "health") == 0
    assert out(capsys) == ""
    assert call(settings_path, "search", "proceed") == 0
    assert json.loads(out(capsys))["records"][0]["source"] == "sources/capture.txt"
    # The index stored no path for the record; the next refresh gives it one, and a search inside the
    # source's own file finds it.
    assert call(settings_path, "index") == 0
    assert call(settings_path, "search", "proceed", "--scope", "sources/capture.txt") == 0
    assert json.loads(out(capsys))["records"][0]["source"] == "sources/capture.txt"


def test_intake_lands_a_reoffered_version_already_filed_without_a_model_call(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    landed_source(hub, settings_path, capsys)
    log = model_that_logs(settings_path)
    shutil.rmtree(hub.state)
    offer = (
        "enqueue",
        "--family",
        "text",
        "--source-id",
        "capture",
        "--path",
        "sources/capture.txt",
        "--scope",
        "scope-a",
    )
    assert call(settings_path, *offer) == 0
    before = head(hub)
    assert call(settings_path, "intake", "--stats") == 0
    assert json.loads(out(capsys))["landed"] == 1
    assert not log.exists()
    assert head(hub) == before


def test_settings_come_from_the_environment_when_the_flag_is_absent(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HUB_SETTINGS", str(settings_path))
    assert main(["status"]) == 0
    assert json.loads(out(capsys))["landed"] == 0
    monkeypatch.delenv("HUB_SETTINGS")
    assert main(["status"]) == 2


def test_a_subject_takes_a_description_and_a_timeline_takes_its_title(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    landed_source(hub, settings_path, capsys)
    add = ("subject", "add", "--title", "Garden club", "--type", "project", "--scope", "shared")
    assert call(settings_path, *add, "--about", "The weekly volunteer group.") == 0
    uid = out(capsys).strip()
    assert subjects(hub)[uid].about == "The weekly volunteer group."
    window = ("--since", "2026-01-01", "--until", "2026-01-31")
    assert call(settings_path, "timeline", "delivery", *window) == 0
    assert json.loads(out(capsys))["records"][0]["statement"] == "Proceed."
    assert call(settings_path, "timeline", "No such subject", *window) == 2


def test_a_batch_is_read_in_line_order_and_a_refusal_names_the_path_offered(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    names = ["zulu", "alpha", "mike"]
    for name in names:
        (hub.root / hub.layout.sources / f"{name}.txt").write_text(name, encoding="utf-8")
    rows = [{"family": "text", "source_id": n, "path": f"sources/{n}.txt", "scope": "shared"} for n in names]
    rows.append({"family": "text", "source_id": "gone", "path": "sources/gone.txt", "scope": "shared"})
    batch = settings_path.parent / "batch.jsonl"
    batch.write_text("\n".join(json.dumps(row) for row in rows), encoding="utf-8")
    assert call(settings_path, "enqueue", "--batch", str(batch)) == 1
    (refusal,) = json.loads(out(capsys))["refused"]
    assert "sources/gone.txt" in refusal["reason"] and str(hub.root) not in refusal["reason"]
    with closing(queue.open_db(hub)) as db:
        assert [source.source_id for source in queue.due(db, 10)] == names


def test_a_requeued_version_whose_file_changed_gets_its_path_when_the_source_is_offered_again(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    version = landed_source(hub, settings_path, capsys)
    (hub.root / hub.layout.sources / "capture.txt").write_text("We agreed to proceed. Then more.", encoding="utf-8")
    shutil.rmtree(hub.state)
    assert call(settings_path, "requeue") == 0
    assert json.loads(out(capsys))["no_path"] == 1
    offer = (
        "enqueue",
        "--family",
        "text",
        "--source-id",
        "capture",
        "--path",
        "sources/capture.txt",
        "--scope",
        "shared",
    )
    assert call(settings_path, *offer) == 0
    with closing(queue.open_db(hub)) as db:
        earlier = queue.get(db, "capture", version)
    assert earlier is not None and earlier.path == "sources/capture.txt"


def test_a_filed_version_is_rechecked_under_the_lock_before_it_lands(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    version = landed_source(hub, settings_path, capsys)
    shutil.rmtree(hub.state)
    offer = (
        "enqueue",
        "--family",
        "text",
        "--source-id",
        "capture",
        "--path",
        "sources/capture.txt",
        "--scope",
        "shared",
    )
    assert call(settings_path, *offer) == 0
    files = citations(hub)[("capture", version)]
    # As when a publish that failed restored its record files after they were seen.
    for path in files:
        path.write_text("", encoding="utf-8")
    with closing(queue.open_db(hub)) as db:
        source = queue.get(db, "capture", version)
        assert source is not None
        assert not settle_filed(hub, db, source, files, now=datetime.now(UTC))
        assert queue.due(db, 10) == [source]


def roots(hub: Settings) -> dict[str, str]:
    return {s.scope: s.uid for s in subjects(hub).values() if s.type == "root"}


def shared_source(hub: Settings, name: str, records: list[tuple[str, str]]) -> None:
    """A shared source filing one record a (subject, topic) pair."""
    path = hub.root / hub.layout.sources / f"{name}.txt"
    path.write_text("We agreed to proceed with the plan.", encoding="utf-8")
    source = queue.Source(name, queue.file_version(path), "text", f"sources/{name}.txt", "shared", datetime.now(UTC))
    made = [
        Record(
            uid, date(2026, 1, 2), "decision", f"Proceed {i}.", "We agreed to proceed", name, source.version, topic=t
        )
        for i, (uid, t) in enumerate(records)
    ]
    with closing(queue.open_db(hub)) as db:
        assert queue.enqueue(db, source)
        assert publish(hub, db, source, made).code == "landed"


def test_a_topic_with_a_recovered_source_does_not_cross_scopes(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    add = ("subject", "add", "--title", "Their project", "--type", "project", "--scope", "scope-b")
    assert call(settings_path, *add) == 0
    theirs = out(capsys).strip()
    root = roots(hub)
    shared_source(hub, "known", [(root["scope-a"], "Known work")])
    shared_source(hub, "known-shared", [(root["shared"], "Known shared work")])
    shared_source(hub, "lost", [(root["scope-a"], "Lost work"), (theirs, "")])
    shared_source(hub, "lost-shared", [(root["shared"], "Lost shared work")])
    # A shared source the queue knows may move its topic to another scope.
    assert grow(hub, Growth(((root["scope-a"], "Known work"),), into=root["scope-b"])).code == "grown"
    assert grow(hub, Growth(((root["shared"], "Known shared work"),), into=theirs)).code == "grown"
    shutil.rmtree(hub.state)
    assert call(settings_path, "requeue") == 0
    out(capsys)
    assert grow(hub, Growth(((root["scope-a"], "Lost work"),), into=root["scope-b"])).code == "scope_mismatch"
    assert grow(hub, Growth(((root["shared"], "Lost shared work"),), into=theirs)).code == "scope_mismatch"


def test_health_does_not_report_a_version_that_lands_during_its_scan(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    landed_source(hub, settings_path, capsys)
    real = health.citations
    late = queue.Source("late", "0123456789abcdef", "text", "sources/late.txt", "shared", datetime.now(UTC))

    def landing_meanwhile(settings: Settings) -> dict[tuple[str, str], set[Path]]:
        with closing(queue.open_db(settings)) as db:
            queue.restore_landed(db, late)
        return real(settings) | {("late", late.version): set()}

    monkeypatch.setattr(health, "citations", landing_meanwhile)
    assert call(settings_path, "health") == 0
    assert out(capsys) == ""
