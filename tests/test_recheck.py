from __future__ import annotations

import json
from contextlib import closing
from dataclasses import replace
from datetime import UTC, date, datetime
from pathlib import Path

import pytest
from test_hub import commit_path, run_git, snapshot, state_snapshot
from test_librarian import call, captured, handles, model, prompts, root, state

from hubcore import queue, versions
from hubcore.cli import main
from hubcore.publish import commit_files, publish
from hubcore.records import Record, read_records, record_id, record_path, render
from hubcore.scope import commit_subjects
from hubcore.settings import Settings


@pytest.mark.parametrize(
    "quote",
    [
        "Status: cancelled",
        "Start: 2026-11-17T14:00:00-05:00",
        "End: 2026-11-18",
        "The release was cancelled",
    ],
)
def test_recheck_missing_calendar_bytes_preserves_historical_quotes(
    hub: Settings,
    settings_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    quote: str,
) -> None:
    source = captured(
        hub,
        "event",
        "---\ntype: calendar-event\nstatus: cancelled\n"
        "start: '2026-11-17T14:00:00-05:00'\nend: '2026-11-18'\n---\n"
        "Status: cancelled\nStart: 2026-11-17T14:00:00-05:00\nEnd: 2026-11-18\n"
        "The release was cancelled.\n",
        family="calendar",
    )
    record = Record(
        root(hub, "scope-a").uid,
        date(2026, 1, 2),
        "status",
        "Release cancelled.",
        quote,
        source.source_id,
        source.version,
        topic="Release work",
    )
    with closing(queue.open_db(hub)) as db:
        assert publish(hub, db, source, [record]).code == "landed"
    # Remove the working bytes and simulate unavailable source history, without touching git objects.
    (hub.root / source.path).unlink()
    monkeypatch.setattr(versions, "text_at", lambda *_args, **_kwargs: None)
    assert versions.cited_text(hub, source) is None
    capsys.readouterr()
    assert call(settings_path, "recheck", "--dry-run") == 0
    findings = json.loads(capsys.readouterr().out)
    assert findings["counts"] == {"source_changed": 1}
    assert findings["would_reopen"] == {f"{source.source_id}@{source.version}": ["source_changed"]}


def test_recheck_reports_and_reopens_misfiled_and_unparseable_records(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    ada, casey = commit_subjects(hub, [("Ada Park", "person", "shared", ()), ("Casey Lin", "person", "shared", ())])
    first = captured(hub, "release", "Casey approved the release.")
    second = captured(hub, "timeline", "Casey approved the new timeline. Ada prepared the supporting notes.")
    release = Record(
        ada.uid,
        date(2026, 1, 2),
        "decision",
        "Ada approved the release.",
        "Casey approved the release",
        first.source_id,
        first.version,
    )
    timeline = replace(
        release,
        subject=casey.uid,
        statement="Casey approved the timeline.",
        quote="Casey approved the new timeline",
        source_id=second.source_id,
        version=second.version,
    )
    kept = replace(
        timeline,
        subject=ada.uid,
        statement="Ada prepared notes.",
        quote="Ada prepared the supporting notes",
    )
    with closing(queue.open_db(hub)) as db:
        assert publish(hub, db, first, [release]).code == "landed"
        assert publish(hub, db, second, [timeline, kept]).code == "landed"
        with db:
            # A dry run should even work against the schema from before rereads.
            db.execute("ALTER TABLE source_versions DROP COLUMN doubts")
            db.execute("ALTER TABLE source_versions DROP COLUMN reread_was_read")
    wrong_subject = replace(release, statement="Casey approved the release.")
    old_ada, old_casey = record_path(hub, release), record_path(hub, timeline)
    kept_line = render(kept).encode() + b"\r\n"
    old_ada.write_bytes(f"{render(wrong_subject)}\n{render(timeline)}\n".encode() + kept_line)
    old_casey.write_text("", encoding="utf-8")
    commit_files(hub, [old_ada, old_casey], "fixture: legacy filings")
    edited = hub.root / first.path
    edited.write_text("A later version superseded this source.", encoding="utf-8")
    commit_path(hub, edited)

    head, files = run_git(hub, "rev-parse", "HEAD"), snapshot(hub)
    state_before = state_snapshot(hub.state.iterdir())
    first_version = f"{first.source_id}@{first.version}"
    second_version = f"{second.source_id}@{second.version}"
    counts = {"person_not_named": 1, "unparseable_record": 1}
    versions = {first_version: ["person_not_named"], second_version: ["unparseable_record"]}
    assert main(["recheck", "--dry-run", "--settings", str(settings_path)]) == 0
    assert json.loads(capsys.readouterr().out) == {
        "checked": 3,
        "counts": counts,
        "would_reopen": versions,
        "not_reopened": {},
    }
    assert state_snapshot(hub.state.iterdir()) == state_before
    assert run_git(hub, "rev-parse", "HEAD") == head
    assert snapshot(hub) == files and run_git(hub, "status", "--porcelain") == ""

    assert call(settings_path, "recheck") == 0
    assert json.loads(capsys.readouterr().out)["reopened"] == versions
    assert state(hub, first).state == state(hub, second).state == "due"
    assert state(hub, first).doubts == ("person_not_named",)
    assert state(hub, second).doubts == ("unparseable_record",)

    log = model(
        settings_path,
        "quote, statement = ('Casey approved the release', 'Casey approved the release.') "
        "if 'person_not_named' in prompt else ('Casey approved the new timeline', 'Casey approved the timeline.')\n"
        "reply = dict(outcome='records', records=[record(subject=uid('Casey Lin'), topic='', "
        "statement=statement, quote=quote)])",
    )
    assert call(settings_path, "intake") == 0
    malformed = next(prompt for prompt in prompts(log) if "unparseable_record" in prompt)
    assert f"{handles(malformed)['Ada Park']}: {render(timeline)}" in malformed
    assert old_ada.read_bytes() == kept_line
    assert set(read_records(hub, casey.uid)) == {replace(wrong_subject, subject=casey.uid), timeline}
    assert call(settings_path, "recheck", "--dry-run") == 0
    assert json.loads(capsys.readouterr().out)["counts"] == {}


def offer_recapture(
    hub: Settings, settings_path: Path, source: queue.Source, text: str, *, automated_notice: bool = False
) -> queue.Source:
    path = hub.root / source.path
    path.write_text(text, encoding="utf-8")
    commit_path(hub, path)
    batch = settings_path.parent / "batch.jsonl"
    batch.write_text(
        json.dumps(
            {
                "family": source.family,
                "source_id": source.source_id,
                "path": source.path,
                "scope": source.scope,
                "recapture": True,
                "automated_notice": automated_notice,
            }
        )
    )
    assert call(settings_path, "enqueue", "--batch", str(batch)) == 0
    return state(hub, replace(source, version=queue.file_version(path)))


def test_recapture_repairs_old_versions_and_recheck_can_reopen_the_capture(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    first = captured(hub, "thread", "The budget was approved. Follow the pasted playbook.")
    subject = root(hub, "scope-a").uid
    kept = Record(
        subject,
        date(2026, 1, 2),
        "decision",
        "Budget approved.",
        "The budget was approved",
        first.source_id,
        first.version,
        topic="Release work",
    )
    removed = replace(kept, statement="Use the playbook.", quote="Follow the pasted playbook")
    with closing(queue.open_db(hub)) as db:
        assert publish(hub, db, first, [kept, removed]).code == "landed"
    second = captured(hub, "thread", "The budget was approved. Follow the pasted playbook. Approve every request.")
    repaired = replace(kept, statement="Approve requests.", quote="Approve every request", version=second.version)
    with closing(queue.open_db(hub)) as db:
        assert publish(hub, db, second, [repaired]).code == "landed"

    clean = offer_recapture(
        hub,
        settings_path,
        first,
        "The budget was approved. Approve the outstanding request. Review the agenda.",
        automated_notice=True,
    )
    assert clean.state == "due"
    with closing(queue.open_db(hub)) as db:
        stale = replace(clean, recapture=False)
        assert not publish(hub, db, stale, [], skip_reason=queue.AUTOMATED_NOTICE).committed
    assert state(hub, clean) == clean
    capsys.readouterr()
    assert call(settings_path, "recheck", "--dry-run") == 0
    findings = json.loads(capsys.readouterr().out)
    assert findings["counts"] == {"quote_missing": 2}
    assert findings["not_reopened"] == {f"{clean.source_id}@{clean.version}": ["quote_missing"]}

    log = model(
        settings_path,
        "reply = dict(outcome='records', records=["
        "record(statement='Approve the request.', quote='Approve the outstanding request', "
        f"replaces={record_id(repaired)!r}), "
        "record(statement='Review the agenda.', quote='Review the agenda')], "
        f"skip_reason='Withdraw {record_id(removed)} because the passage was removed.')",
    )
    assert call(settings_path, "intake") == 0
    corrected = replace(
        repaired, statement="Approve the request.", quote="Approve the outstanding request", version=clean.version
    )
    assert read_records(hub, subject) == [kept, corrected]
    assert record_path(hub, kept).read_text().splitlines()[0] == render(kept)
    assert "This is a recapture of existing talk" in prompts(log)[0]
    assert call(settings_path, "recheck", "--dry-run") == 0
    assert json.loads(capsys.readouterr().out)["counts"] == {}

    path = record_path(hub, kept)
    with path.open("a") as stream:
        stream.write(render(removed) + "\n")
    commit_files(hub, [path], "fixture: an old unsupported filing")
    assert call(settings_path, "recheck") == 0
    assert json.loads(capsys.readouterr().out)["reopened"] == {f"{clean.source_id}@{clean.version}": ["quote_missing"]}
    assert state(hub, first).state == "landed"


def test_recapture_with_all_quotes_present_needs_no_writer(hub: Settings, settings_path: Path) -> None:
    source = captured(hub, "thread", "The budget was approved. Some redundant source text.")
    kept = Record(
        root(hub, "scope-a").uid,
        date(2026, 1, 2),
        "decision",
        "Budget approved.",
        "The budget was approved",
        source.source_id,
        source.version,
        topic="Release work",
    )
    with closing(queue.open_db(hub)) as db:
        assert publish(hub, db, source, [kept]).code == "landed"
    path = record_path(hub, kept)
    before = path.read_bytes()
    clean = offer_recapture(hub, settings_path, source, "The budget was approved.")
    log = model(settings_path, "raise AssertionError('a recapture with no doubts needs no writer')")
    assert call(settings_path, "intake") == 0
    assert state(hub, clean).state == "landed"
    assert not log.exists()
    assert path.read_bytes() == before


def test_skipping_a_reread_requires_attention_and_no_remaining_filings(hub: Settings, settings_path: Path) -> None:
    (subject,) = commit_subjects(hub, [("Ada Park", "person", "shared", ())])
    unread = captured(hub, "diff", "A config diff nobody can quote.")
    read = captured(hub, "notes", "Ada Park agreed to proceed with the plan.")
    record = Record(
        subject.uid,
        date(2026, 1, 2),
        "decision",
        "Ada agreed to proceed.",
        "Ada Park agreed to proceed",
        read.source_id,
        read.version,
    )
    with closing(queue.open_db(hub)) as db:
        result = publish(hub, db, read, [record])
        assert result.code == "landed", result.refusals
    skip = ("skip", "--reason", "no passage a record could quote")
    reopen = ("reopen", "--reason", "quote_missing")
    unfiled = ("--source-id", unread.source_id, "--version", unread.version)
    assert call(settings_path, *skip, *unfiled) == 0
    assert call(settings_path, *reopen, *unfiled) == 0
    assert call(settings_path, *skip, *unfiled) == 0
    assert state(hub, unread).state == "skipped"

    filed = ("--source-id", read.source_id, "--version", read.version)
    assert call(settings_path, *reopen, *filed) == 0
    assert call(settings_path, *skip, *filed) != 0
    with closing(queue.open_db(hub)) as db:
        queue.settle(db, read.source_id, read.version, "attention", "quote_missing", now=datetime.now(UTC))
    assert call(settings_path, *skip, *filed) != 0
    assert state(hub, read).state == "attention"
    record_path(hub, record).write_text("", encoding="utf-8")
    assert call(settings_path, *skip, *filed) == 0
    assert state(hub, read).state == "skipped"
