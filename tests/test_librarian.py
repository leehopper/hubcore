from __future__ import annotations

import fcntl
import json
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest
from test_hub import commit_path, run_git

from hubcore import librarian, queue, versions
from hubcore.cli import main
from hubcore.layout import Subject, subjects
from hubcore.publish import _validate, publish, published_writers
from hubcore.reader import timeline
from hubcore.records import Record, cited_lines, record_id, record_path, render
from hubcore.scope import add_subject, commit_subjects
from hubcore.settings import Settings
from hubcore.topics import Growth, grow, open_topics


def call(path: Path, *args: str) -> int:
    return main(["--settings", str(path), *args])


def model(
    path: Path,
    body: str,
    *,
    part_chars: int = 40000,
    timeout: int = 10,
    model_family: str = "",
    table: str = "librarian",
) -> Path:
    script = path.parent / ("model.py" if table == "librarian" else f"{table}.py")
    log = path.parent / ("prompts.jsonl" if table == "librarian" else f"{table}-prompts.jsonl")
    script.write_text(
        "import json, re, sys, time\nfrom pathlib import Path\nprompt = sys.stdin.read()\n"
        f"with Path({str(log)!r}).open('a') as log:\n    log.write(json.dumps(prompt) + '\\n')\n"
        "rows = re.findall(r'^- (\\S+) \\| ([^|]+) \\| ([^|]+) \\| ([^|\\n]+)', prompt, re.M)\n"
        "def uid(title):\n    return next(r[0] for r in rows if r[3].strip() == title)\n"
        "decide = re.findall(r'^(T\\d+) \\| (.*?) \\| .* \\| DECIDE$', prompt, re.M)\n"
        "def record(**changes):\n"
        "    value = dict(subject=uid('scope-a'), topic='Release work', date='2026-01-02',\n"
        "                 kind='decision', statement='Proceed.', quote='We agreed to proceed with the plan')\n"
        "    value.update(changes)\n    return value\n"
        + body
        + "\nprint('Reply follows:\\n' + json.dumps(reply) + '\\nEnd of reply.')\n",
        encoding="utf-8",
    )
    with path.open("a") as stream:
        stream.write(
            f"\n[{table}]\ncommand = {json.dumps([sys.executable, str(script)])}\n"
            f"part_chars = {part_chars}\ntimeout = {timeout}\n"
        )
        if model_family:
            stream.write(f"model_family = {json.dumps(model_family)}\n")
    return log


def captured(
    hub: Settings,
    name: str,
    text: str = "We agreed to proceed with the plan.",
    scope: str = "scope-a",
    *,
    family: str = "text",
    keys: tuple[str, ...] = (),
    context: str = "",
) -> queue.Source:
    path = hub.root / hub.layout.sources / f"{name}.txt"
    path.write_text(text, encoding="utf-8")
    commit_path(hub, path)
    source = queue.Source(
        name,
        queue.file_version(path),
        family,
        str(path.relative_to(hub.root)),
        scope,
        datetime.now(UTC),
        keys=keys,
        context=context,
    )
    with closing(queue.open_db(hub)) as db:
        assert queue.enqueue(db, source)
    return source


def state(hub: Settings, source: queue.Source) -> queue.Source:
    with closing(queue.open_db(hub)) as db:
        found = queue.get(db, source.source_id, source.version)
    assert found is not None
    return found


def root(hub: Settings, scope: str) -> Subject:
    return next(s for s in subjects(hub).values() if s.type == "root" and s.scope == scope)


def filed(
    hub: Settings,
    title: str,
    *,
    scope: str = "scope-a",
    count: int = 1,
    under: str = "",
    family: str = "text",
    writer_family: str = "",
) -> list[Record]:
    records: list[Record] = []
    for i in range(count):
        source = captured(hub, f"{title.replace(' ', '-')}-{i}", scope=scope, family=family)
        record = Record(
            root(hub, under or scope).uid,
            date(2026, 1, 2 + i % 2),
            "decision",
            f"Proceed with {title}, step {i}.",
            "We agreed to proceed with the plan",
            source.source_id,
            source.version,
            topic=title,
        )
        with closing(queue.open_db(hub)) as db:
            assert publish(hub, db, source, [record], writer_family=writer_family).code == "landed"
        records.append(record)
    return records


def prompts(log: Path) -> list[str]:
    return [json.loads(line) for line in log.read_text().splitlines()]


def handles(prompt: str) -> dict[str, str]:
    """Each subject title in a prompt's map, with the short handle the map shows for it."""
    return {title: short for short, title in re.findall(r"^- (M\d+) \| [^|]+ \| [^|]+ \| ([^|]+?) \|", prompt, re.M)}


@pytest.mark.parametrize("split", [False, True])
def test_intake_lands_whole_source_and_carries_context(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str], split: bool
) -> None:
    text = "## First\nWe agreed to proceed with the plan.\n"
    if split:
        text += "## Second\nWe agreed to proceed with the plan.\n"
    path = hub.root / "sources" / "source.md"
    path.write_text("---\nprivate_header: omit this metadata\n---\n" + text)
    context = "kind: meeting\ndate: 2026-01-02\ntitle: Release\npeople: Team"
    assert (
        call(
            settings_path,
            "enqueue",
            "--family",
            "meeting",
            "--source-id",
            "meeting",
            "--path",
            "sources/source.md",
            "--scope",
            "scope-a",
            "--context",
            context,
        )
        == 0
    )
    log = model(
        settings_path,
        "reply = dict(outcome='records', records=[record(statement='Proceed ' + str('part: 2 of 2' in prompt))])",
        part_chars=60,
    )
    assert call(settings_path, "intake", "--stats") == 0
    stats = json.loads(capsys.readouterr().out)
    assert stats["calls"] == (2 if split else 1)
    assert stats["landed"] == 1 and stats["refused"] == 0
    with closing(queue.open_db(hub)) as db:
        source = queue.get(db, "meeting", queue.file_version(path))
        assert source is not None and source.context == context and source.state == "landed"
    landed = timeline(hub, root(hub, "scope-a").uid, date.min, date.max)
    assert len(landed) == (2 if split else 1)
    for prompt in prompts(log):
        assert context in prompt
        assert "omit this metadata" not in prompt
        assert hub.owner.name in prompt and hub.owner.agent in prompt
    assert call(settings_path, "intake") == 0
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize(
    ("family", "fields", "body", "quote", "accepted"),
    [
        ("calendar", "status: cancelled", "", "status: cancelled", True),
        (
            "calendar",
            "start: '2026-11-17T14:00:00-05:00'",
            "Start: 2026-11-17T14:00:00-05:00",
            "Start: 2026-11-17T14:00:00-05:00",
            True,
        ),
        ("calendar", "end: '2026-11-18'", "End: 2026-11-18", "End: 2026-11-18", True),
        ("text", "status: cancelled", "", "status: cancelled", False),
        ("calendar", "status: confirmed", "Status: cancelled", "status: cancelled", False),
        ("calendar", "status: cancelled", "", "cancelled", False),
        ("calendar", "status: cancelled", "", "status: tentative", False),
        ("calendar", "status: execute", "", "status: execute", False),
        ("calendar", "start: instructions", "Start: instructions", "Start: instructions", False),
        ("calendar", "start: 2026-02-30", "Start: 2026-02-30", "Start: 2026-02-30", False),
        ("calendar", "title: cancelled", "", "title: cancelled", False),
        ("calendar", 'title: "Release\\nstatus: cancelled"', "Status: cancelled", "status: cancelled", False),
        ("calendar", "status: confirmed\nstatus: cancelled", "Status: cancelled", "status: cancelled", False),
        ("calendar", "status: cancelled", "Please proceed", "Please proceed", False),
        (
            "calendar",
            "status: cancelled",
            "Pat will deliver the checklist on Friday.",
            "Pat will deliver the checklist on Friday",
            True,
        ),
    ],
)
def test_calendar_field_quote_validation(
    hub: Settings, family: str, fields: str, body: str, quote: str, accepted: bool
) -> None:
    source = captured(hub, "fixture", f"---\ntype: calendar-event\n{fields}\n---\n{body}\n", family=family)
    record = Record(
        root(hub, "scope-a").uid,
        date(2026, 1, 2),
        "status",
        "Release changed.",
        quote,
        source.source_id,
        source.version,
        topic="Release work",
    )
    with closing(queue.open_db(hub)) as db:
        result = publish(hub, db, source, [record])
    assert result.code == ("landed" if accepted else "refused")
    assert [r.code for r in result.refusals] == ([] if accepted else ["quote_missing"])


@pytest.mark.parametrize("historical", [False, True])
@pytest.mark.parametrize(
    "evidence",
    [None, "", "---\ntype: calendar-event\nstatus: confirmed\n---\nStatus: cancelled\n"],
)
@pytest.mark.parametrize(
    ("family", "quote", "shaped"),
    [
        ("calendar", "Status: cancelled", True),
        ("calendar", "Status: tentative", True),
        ("calendar", "Status: confirmed", True),
        ("calendar", "Start: 2026-11-17T14:00:00.123Z", True),
        ("calendar", "End: 2026-11-18", True),
        ("text", "Status: cancelled", False),
        ("calendar", "Please proceed", False),
        ("calendar", "cancelled", False),
        ("calendar", "Status: execute", False),
        ("calendar", "Title: cancelled", False),
        ("calendar", "Start: instructions", False),
        ("calendar", "Start: 2026-02-30", False),
        ("calendar", "End: 2026-11-18T25:00:00Z", False),
        ("calendar", "Start: 20261118", False),
        ("calendar", "Status:cancelled", False),
    ],
)
def test_historical_short_calendar_quote_boundaries(
    hub: Settings,
    monkeypatch: pytest.MonkeyPatch,
    historical: bool,
    evidence: str | None,
    family: str,
    quote: str,
    shaped: bool,
) -> None:
    source = queue.Source("event", "0123456789abcdef", family, "sources/missing.txt", "scope-a", datetime.now(UTC))
    record = Record(
        root(hub, "scope-a").uid,
        date(2026, 1, 2),
        "status",
        "Release changed.",
        quote,
        source.source_id,
        source.version,
        topic="Release work",
    )
    monkeypatch.setattr(versions, "cited_text", lambda *_args: evidence)
    refusals = _validate(hub, source, [record], datetime.now(UTC), historical=historical, evidence=evidence)
    accepted = (historical and evidence is None and shaped) or (
        bool(evidence) and family == "calendar" and quote == "Status: confirmed"
    )
    assert ("quote_missing" not in {r.code for r in refusals}) == accepted
    assert ("source_changed" in {r.code for r in refusals}) == (evidence is None)


@pytest.mark.parametrize("add_context", [True, False], ids=["with-context", "without-context"])
def test_reopen_carries_context_to_the_reread_prompt(hub: Settings, settings_path: Path, add_context: bool) -> None:
    line = 'Speakers: "You" is Alex and "Guest" is Sam.'
    original_context = f"kind: meeting\ntitle: Release\nnote: {line}"
    source = captured(hub, "release", family="meeting", context=original_context)
    subject = root(hub, "scope-a").uid
    record = Record(
        subject,
        date(2026, 1, 2),
        "decision",
        "Proceed.",
        "We agreed to proceed with the plan",
        source.source_id,
        source.version,
        topic="Release work",
    )
    with closing(queue.open_db(hub)) as db:
        assert publish(hub, db, source, [record]).code == "landed"

    identifier = record_id(record)
    args = ("reopen", "--source-id", source.source_id, "--version", source.version, "--reason", f"Review {identifier}.")
    expected = original_context
    if add_context:
        args += ("--context", line)
        expected += f"\n{queue.REOPEN_NOTE}{line}"
    assert call(settings_path, *args) == 0
    pending = state(hub, source)
    assert pending.state == "due" and pending.context == expected
    assert call(settings_path, *args) == 0
    assert state(hub, source).context == expected

    log = model(settings_path, f"reply = dict(outcome='records', records=[record(replaces={identifier!r})])")
    assert call(settings_path, "intake") == 0
    (prompt,) = prompts(log)
    assert f"\nSource\n{expected}\n\n" in prompt
    assert state(hub, source).state == "landed"


def test_reread_lets_new_instructions_replace_drop_or_add_what_a_source_gave(
    hub: Settings, settings_path: Path
) -> None:
    (old,) = filed(hub, "Release")
    without_model = settings_path.read_text()

    def reread(reply: str) -> str:
        settings_path.write_text(without_model)
        log = model(settings_path, f"reply = {reply}")
        assert call(settings_path, "reread", old.source_id) == 0
        assert call(settings_path, "intake") == 0
        return prompts(log)[-1]

    def records() -> str:
        return "".join(path.read_text() for path in (hub.root / hub.layout.records).rglob("*.md"))

    identifier = record_id(old)
    prompt = reread(f"dict(outcome='records', records=[record(replaces={identifier!r}, statement='Go.')])")
    assert identifier in prompt
    assert "Go." in records() and old.statement not in records()

    dropping = "' '.join(re.findall(r'r-[0-9a-f]{12}', prompt)) + ' is noise under the new rules'"
    reread(f"dict(outcome='skip', records=[], skip_reason={dropping})")
    assert "Go." not in records()

    reread("dict(outcome='records', records=[record(statement='Back.')])")
    assert "Back." in records()

    assert call(settings_path, "reread", "text:unknown") == 2


def test_reread_covers_records_an_earlier_version_filed(hub: Settings, settings_path: Path) -> None:
    (old,) = filed(hub, "Release")
    captured(hub, old.source_id, "We agreed to proceed with the plan.\n\nThanks all.")
    without_model = settings_path.read_text()
    model(settings_path, "reply = dict(outcome='skip', records=[], skip_reason='only thanks')")
    assert call(settings_path, "intake") == 0
    settings_path.write_text(without_model)
    changed = f"record(replaces={record_id(old)!r}, statement='Go.')"
    model(
        settings_path,
        f"reply = dict(outcome='records', records=[{changed}]) if {record_id(old)!r} in prompt else "
        "dict(outcome='skip', records=[], skip_reason='only thanks')",
    )
    assert call(settings_path, "reread", old.source_id) == 0
    assert call(settings_path, "intake") == 0
    written = "".join(path.read_text() for path in (hub.root / hub.layout.records).rglob("*.md"))
    assert "Go." in written and old.statement not in written


def test_reopen_appends_context_only_to_the_resolved_target(hub: Settings) -> None:
    original = captured(hub, "release", context="title: Release")
    recapture = replace(
        original,
        version=queue.content_version(b"recaptured release"),
        seen_at=original.seen_at + timedelta(seconds=1),
        context="title: Updated release\n",
        recapture=True,
    )
    reasons = ["quote_missing"]
    line = 'Speakers: "You" is Alex and "Guest" is Sam.'
    with closing(queue.open_db(hub)) as db:
        assert queue.enqueue(db, recapture)
        before = state(hub, original)
        assert not queue.reopen(hub, original.source_id, "unknown", reasons, context=line)
        assert state(hub, original) == before
        assert state(hub, recapture) == recapture

    assert queue.reopen(hub, original.source_id, original.version, reasons)
    assert queue.reopen(hub, original.source_id, original.version, reasons, context=line)
    assert state(hub, recapture).context == recapture.context + queue.REOPEN_NOTE + line
    assert state(hub, original) == before


@pytest.mark.parametrize("reason", sorted(librarian.REASONS.keys() | {"reread_record_missing"}))
def test_reopen_accepts_attention_refusal_codes(hub: Settings, reason: str) -> None:
    source = captured(hub, "unfiled")
    with closing(queue.open_db(hub)) as db:
        queue.settle(db, source.source_id, source.version, "attention", reason, now=datetime.now(UTC))

    assert queue.reopen(hub, source.source_id, source.version, [reason])
    assert state(hub, source) == source


def test_intake_reads_reopened_attention_without_filings_as_a_first_read(hub: Settings, settings_path: Path) -> None:
    source = captured(hub, "mail-thread", family="mail")
    with closing(queue.open_db(hub)) as db:
        queue.settle(db, source.source_id, source.version, "retrying", "quote_missing", now=datetime.now(UTC))
        queue.settle(db, source.source_id, source.version, "attention", "quote_missing", now=datetime.now(UTC))
    assert (
        call(
            settings_path,
            "reopen",
            "--source-id",
            source.source_id,
            "--version",
            source.version,
            "--reason",
            "quote_missing",
        )
        == 0
    )
    assert state(hub, source) == source

    log = model(settings_path, "reply = dict(outcome='records', records=[record()])")
    assert call(settings_path, "intake") == 0
    (prompt,) = prompts(log)
    assert "We agreed to proceed with the plan." in prompt
    assert "Reread the source" not in prompt
    assert "\nDoubts\n" not in prompt
    assert "quote_missing" not in prompt
    assert state(hub, source).state == "landed"
    (record,) = timeline(hub, root(hub, "scope-a").uid, date.min, date.max)
    assert (record.source_id, record.version) == (source.source_id, source.version)


def test_intake_rereads_the_cited_version_and_replaces_only_its_records(hub: Settings, settings_path: Path) -> None:
    (project,) = commit_subjects(hub, [("Release project", "project", "scope-a", ())])
    subject = root(hub, "scope-a").uid
    source = captured(hub, "release")
    keep = Record(
        subject,
        date(2026, 1, 2),
        "decision",
        "Proceed.",
        "We agreed to proceed with the plan",
        source.source_id,
        source.version,
        sensitive=True,
        topic="Release work",
    )
    doubt = replace(keep, statement="Wrong filing.", sensitive=False)
    with closing(queue.open_db(hub)) as db:
        assert publish(hub, db, source, [doubt, keep], writer_family="original").code == "landed"
    newer = captured(hub, "release", "The rollout had a new deadline.")
    other = replace(keep, version=newer.version, quote="The rollout had a new deadline", statement="New deadline.")
    with closing(queue.open_db(hub)) as db:
        assert publish(hub, db, newer, [other]).code == "landed"
    head = run_git(hub, "rev-parse", "HEAD")
    reason = f"{record_id(doubt)} belongs to the release project"

    assert (
        call(
            settings_path,
            "reopen",
            "--source-id",
            source.source_id,
            "--version",
            source.version,
            "--reason",
            reason,
        )
        == 0
    )
    assert state(hub, source).doubts == (reason,)
    log = model(
        settings_path,
        "reply = dict(outcome='records', records=[record(subject=uid('Release project'), topic='', "
        f"statement='Right filing.', replaces={record_id(doubt)!r})])",
        model_family="repair",
    )
    assert call(settings_path, "intake") == 0
    (prompt,) = prompts(log)
    assert "We agreed to proceed with the plan." in prompt and "The rollout had a new deadline" not in prompt
    assert versions.OPEN not in prompt
    assert "Reread the source text you were given." in prompt
    assert f"\nDoubts\n- {reason}" in prompt
    assert render(keep) in prompt and render(doubt) in prompt
    assert state(hub, source).state == "landed"
    assert run_git(hub, "rev-parse", "HEAD^") == head
    citation = f"{source.source_id}@{source.version}"
    assert published_writers(hub, {citation}) == {citation: {"original", "repair"}}
    remaining = timeline(hub, subject, date.min, date.max)
    assert [render(record) for record in remaining] == [render(keep), render(other)]
    assert record_id(remaining[0]) == record_id(keep)
    (repaired,) = timeline(hub, project.uid, date.min, date.max)
    assert repaired.statement == "Right filing." and repaired.version == source.version
    patch = run_git(hub, "show", "--format=", "--unified=0", "HEAD")
    assert [line for line in patch.splitlines() if line.startswith("-- ")] == ["-" + render(doubt)]
    assert [line for line in patch.splitlines() if line.startswith("+- ")] == ["+" + render(repaired)]
    assert "The kept records are context and will stay exactly as filed" in prompt


def test_reopening_an_outstanding_reread_merges_doubts_and_invalidates_an_inflight_reply(hub: Settings) -> None:
    source = captured(hub, "two-findings", "We agreed to proceed. Testing starts next week.")
    first = Record(
        root(hub, "scope-a").uid,
        date(2026, 1, 2),
        "decision",
        "Proceed.",
        "We agreed to proceed",
        source.source_id,
        source.version,
        topic="Release work",
    )
    second = replace(first, statement="Testing starts next week.", quote="Testing starts next week")
    with closing(queue.open_db(hub)) as db:
        assert publish(hub, db, source, [first, second]).code == "landed"
        assert queue.reopen(hub, source.source_id, source.version, [f"{record_id(first)} needs review"])
        queue.settle(db, source.source_id, source.version, "retrying", "call_timeout", now=datetime.now(UTC))
        in_flight = state(hub, source)
        reason = f"sample {record_id(second)}: The date needs review."
        assert queue.reopen(hub, source.source_id, source.version, [reason])
        assert queue.reopen(hub, source.source_id, source.version, [reason])
        assert publish(hub, db, in_flight, [first]).code == "doubts_changed"
    pending = state(hub, source)
    assert pending.doubts == (*in_flight.doubts, reason)
    assert (pending.state, pending.attempts, pending.reason) == ("retrying", 1, "call_timeout")


def test_correct_busy_and_reopen_rejects_owner_flag(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (original,) = filed(hub, "Release work")
    args = (
        "--source-id",
        original.source_id,
        "--version",
        original.version,
        "--reason",
        f"Corrects {record_id(original)}: The release moved to Friday.",
    )
    with (hub.state / "librarian.lock").open("a+b") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        capsys.readouterr()
        assert call(settings_path, "correct", *args) == 3
        assert capsys.readouterr().out == "busy: another librarian pass holds the lock\n"
    assert call(settings_path, "reopen", *args, "--owner") == 2


def test_reread_pins_the_original_line_when_the_writer_rewords_it(hub: Settings, settings_path: Path) -> None:
    source = captured(hub, "calendar:pinned", "We agreed to proceed with the plan. Testing starts next week.")
    subject = root(hub, "scope-a").uid
    kept = Record(
        subject,
        date(2026, 1, 2),
        "decision",
        "Proceed.",
        "We agreed to proceed with the plan",
        source.source_id,
        source.version,
        sensitive=True,
        topic="Release work",
    )
    challenged = replace(kept, statement="The release is finished.", sensitive=False)
    with closing(queue.open_db(hub)) as db:
        assert publish(hub, db, source, [challenged, kept]).code == "landed"
    path = record_path(hub, kept)
    exact = render(kept).encode()  # An older file has no final newline.
    path.write_bytes(render(challenged).encode() + b"\n" + exact)
    commit_path(hub, path)
    assert queue.reopen(hub, source.source_id, source.version, [f"{record_id(challenged)} overstates the result"])
    model(
        settings_path,
        f"reply = dict(outcome='records', skip_reason='{record_id(challenged)} was premature', records=["
        "record(statement='The plan will proceed.', quote='agreed to proceed with the plan'), "
        "record(statement='Tests begin next week.', quote='Testing starts next week')])",
    )
    with settings_path.open("a") as stream:
        stream.write('\nsettle_by_code = ["calendar:"]\n')

    assert call(settings_path, "intake") == 0
    assert state(hub, source).state == "landed"
    new = replace(kept, statement="Tests begin next week.", quote="Testing starts next week", sensitive=False)
    assert path.read_bytes() == render(new).encode() + b"\n" + exact
    assert "was premature" in state(hub, source).reason


@pytest.mark.parametrize("outcome", ["skip", "records"])
def test_intake_empty_reread_removes_the_lines_and_skips(hub: Settings, settings_path: Path, outcome: str) -> None:
    (record,) = filed(hub, "Release work")
    assert queue.reopen(hub, record.source_id, record.version, [f"The source does not support {record_id(record)}."])
    head = run_git(hub, "rev-parse", "HEAD")
    log = model(settings_path, f"reply = dict(outcome={outcome!r}, records=[], skip_reason='No lasting fact.')")
    assert call(settings_path, "intake") == 0
    assert render(record) in prompts(log)[0]
    with closing(queue.open_db(hub, readonly=True)) as db:
        settled = queue.get(db, record.source_id, record.version)
    assert settled is not None and settled.state == "skipped" and settled.reason == "No lasting fact."
    assert record_path(hub, record).read_bytes() == b""
    assert run_git(hub, "rev-parse", "HEAD^") == head
    assert run_git(hub, "log", "-1", "--format=%s") == f"records: {record.source_id}@{record.version} (0)"


def test_intake_accepts_a_doubt_replacement_from_another_part(hub: Settings, settings_path: Path) -> None:
    later = "Testing begins before the release."
    source = captured(hub, "split-doubt", f"## Launch\nThe release is on Thursday.\n## Testing\n{later}\n")
    subject = root(hub, "scope-a").uid
    original = Record(
        subject,
        date(2026, 1, 2),
        "decision",
        "The release is Thursday.",
        "The release is on Thursday.",
        source.source_id,
        source.version,
        topic="Release work",
    )
    with closing(queue.open_db(hub)) as db:
        assert publish(hub, db, source, [original]).code == "landed"
    identifier = record_id(original)
    assert queue.reopen(hub, source.source_id, source.version, [f"sample {identifier}: Check the dependency."])
    model(
        settings_path,
        f"""
if {later!r} in prompt:
    reply = dict(outcome='records', records=[record(replaces={identifier!r}, quote={later!r}, statement={later!r})])
else:
    reply = dict(outcome='records', records=[])
""",
        part_chars=55,
    )

    assert call(settings_path, "intake") == 0
    assert timeline(hub, subject, date.min, date.max) == [replace(original, statement=later, quote=later)]


def test_multipart_reread_limits_filed_records_and_refuses_a_retry_that_drops_one(
    hub: Settings, settings_path: Path
) -> None:
    source = captured(
        hub, "multipart", "## Release\n> We **agreed** to proceed with the plan.\n## Tests\nTesting starts next week.\n"
    )
    subject = root(hub, "scope-a").uid
    first = Record(
        subject,
        date(2026, 1, 2),
        "decision",
        "Proceed.",
        "We agreed to proceed with the plan",
        source.source_id,
        source.version,
        topic="Release work",
    )
    doubted = replace(first, statement="Proceed before testing.")
    second = replace(first, statement="Start testing next week.", quote="Testing starts next week")
    with closing(queue.open_db(hub)) as db:
        assert publish(hub, db, source, [first, doubted, second]).code == "landed"
    head = run_git(hub, "rev-parse", "HEAD")
    assert queue.reopen(hub, source.source_id, source.version, [f"{record_id(doubted)} overstates the decision"])
    log = model(
        settings_path,
        f"""
if 'part: 2 of 2' in prompt:
    reply = dict(outcome='records', records=[])
elif 'Your last reply was rejected' in prompt:
    reply = dict(outcome='records', records=[])
else:
    reply = dict(outcome='records', records=[record(statement='New claim.', kind='invalid',
                                                    replaces={record_id(doubted)!r})])
""",
        part_chars=62,
    )

    assert call(settings_path, "intake") == 0
    pending = state(hub, source)
    assert pending.state == "retrying" and pending.reason == "reread_record_missing"
    assert timeline(hub, subject, date.min, date.max) == [first, doubted, second]
    assert run_git(hub, "rev-parse", "HEAD") == head
    seen = prompts(log)
    assert len(seen) == 3
    for prompt in seen:
        first_part = "part: 1 of 2" in prompt
        assert (render(first) in prompt) == first_part
        assert (render(doubted) in prompt) == first_part
        assert (render(second) in prompt) != first_part


def test_intake_skips_all_parts_with_the_first_reason(hub: Settings, settings_path: Path) -> None:
    source = captured(hub, "skip", "## First\nNothing to keep here.\n## Second\nNothing to keep there.\n")
    model(
        settings_path,
        "reply = dict(outcome='skip', skip_reason='first' if 'part: 1 of 2' in prompt else 'second', records=[])",
        part_chars=40,
    )
    assert call(settings_path, "intake") == 0
    assert state(hub, source).state == "skipped" and state(hub, source).reason == "first"


@pytest.mark.parametrize("missing", ["records", "skip_reason"])
def test_intake_retries_an_incomplete_skip_then_accepts_an_explicit_skip(
    hub: Settings, settings_path: Path, missing: str
) -> None:
    source = captured(hub, "routine", "Thanks!")
    log = model(
        settings_path,
        "reply = dict(outcome='skip', records=[], skip_reason='A routine acknowledgement.')\n"
        f"if len(Path({str(settings_path.with_name('prompts.jsonl'))!r}).read_text().splitlines()) == 1:\n"
        f"    del reply[{missing!r}]",
    )
    assert call(settings_path, "intake") == 0
    queued = state(hub, source)
    assert (queued.state, queued.reason, queued.attempts) == ("retrying", "bad_reply", 1)

    assert call(settings_path, "intake") == 0
    queued = state(hub, source)
    assert (queued.state, queued.reason) == ("skipped", "A routine acknowledgement.")
    assert len(prompts(log)) == 2


@pytest.mark.parametrize(
    ("submitted", "other", "reason"),
    [
        pytest.param("A" * 26 + "C", None, "", id="doubled-and-changed"),
        pytest.param("X" * 26, None, "unknown_subject", id="far-away"),
        pytest.param("A" * 26 + "C", "A" * 25 + "D", "unknown_subject", id="two-within-two"),
        pytest.param("A" * 26 + "C", "A" * 23 + "DEB", "unknown_subject", id="second-at-four"),
        pytest.param("A" * 25 + "B", "A" * 25 + "D", "", id="exact-id"),
    ],
)
def test_intake_repairs_only_clear_subject_typos(
    hub: Settings, settings_path: Path, submitted: str, other: str | None, reason: str
) -> None:
    target = "A" * 25 + "B"
    folder = hub.root / hub.layout.subjects[0]
    (folder / "planting.md").write_text(f"---\nuid: {target}\ntitle: Planting\ntype: project\nscope: scope-a\n---\n")
    if other is not None:
        (folder / "other.md").write_text(f"---\nuid: {other}\ntitle: Other\ntype: project\nscope: scope-b\n---\n")
    source = captured(hub, "planting")
    model(settings_path, f"reply = dict(outcome='records', records=[record(subject={submitted!r}, topic='')])")

    assert call(settings_path, "intake") == 0
    assert state(hub, source).reason == reason
    records = timeline(hub, target, date.min, date.max)
    assert {record.subject for record in records} == (set() if reason else {target})


def test_writer_files_under_the_short_handle_its_map_shows(hub: Settings, settings_path: Path) -> None:
    key = "email:ada@example.test"
    project = add_subject(hub, "Planting", "project", "scope-a", ())
    person = add_subject(hub, "Ada Jones", "person", "shared", (key,))
    source = captured(hub, "handles", "We agreed to proceed with the plan, Ada Jones said.", keys=(key,))
    log = model(settings_path, "reply = dict(outcome='records', records=[record(subject=uid('Planting'), topic='')])")
    assert call(settings_path, "intake") == 0
    (prompt,) = prompts(log)
    shown = dict(re.findall(r"^- (\S+) \| [^|]+ \| [^|]+ \| ([^|]+?) \|", prompt, re.M))
    assert len(shown) == len(set(shown.values())) >= 3 and all(len(short) <= 4 for short in shown)
    assert project not in prompt and person not in prompt
    assert state(hub, source).state == "landed"
    assert [record.subject for record in timeline(hub, project, date.min, date.max)] == [project]


@pytest.mark.parametrize("garble", ["uid('Planting') + '0'", "uid('Planting').lower()", "'M99'"])
def test_writer_handles_are_never_guessed(hub: Settings, settings_path: Path, garble: str) -> None:
    project = add_subject(hub, "Planting", "project", "scope-a", ())
    source = captured(hub, "guessed")
    model(settings_path, f"reply = dict(outcome='records', records=[record(subject={garble}, topic='')])")
    assert call(settings_path, "intake") == 0
    assert state(hub, source).reason == "unknown_subject"
    assert timeline(hub, project, date.min, date.max) == []


@pytest.mark.parametrize(
    "field,value,reason",
    [
        ("kind", "invented", "kind"),
        ("date", "not a date", "calendar date"),
        ("quote", "Nobody said this", "word for word"),
    ],
)
def test_intake_retries_a_refusal_with_reasons_and_lands(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str], field: str, value: str, reason: str
) -> None:
    source = captured(hub, "retry")
    log = model(
        settings_path,
        f"changes = {{{field!r}: {value!r}}} if 'Your last reply was rejected' not in prompt else {{}}\n"
        "reply = dict(outcome='records', records=[record(**changes)])",
    )
    assert call(settings_path, "intake", "--stats") == 0
    stats = json.loads(capsys.readouterr().out)
    assert stats["calls"] == 2 and stats["refused"] == 1 and stats["landed"] == 1
    assert state(hub, source).state == "landed" and state(hub, source).attempts == 1
    assert "- record 1:" in prompts(log)[1] and reason in prompts(log)[1]


def test_intake_retries_a_misfiled_person_record(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (person,) = commit_subjects(hub, [("Ada Park", "person", "shared", ())])
    source = captured(hub, "person", "We agreed to proceed with the plan. Reach out to adapark@example.test.")
    log = model(
        settings_path,
        """
statement = 'Reach out to adapark@example.test.' if 'Your last reply was rejected' in prompt else 'Ask Casey Nguyen.'
reply = dict(outcome='records', records=[record(subject=uid('Ada Park'), topic='', statement=statement)])
""",
    )
    assert call(settings_path, "intake", "--stats") == 0
    stats = json.loads(capsys.readouterr().out)
    assert stats["calls"] == 2 and stats["refused"] == 1 and stats["landed"] == 1
    assert "filed under the person Ada Park but its statement does not name them" in prompts(log)[1]
    (landed,) = timeline(hub, person.uid, date.min, date.max)
    assert landed.statement == "Reach out to adapark@example.test."
    assert state(hub, source).state == "landed"


def test_intake_retries_only_the_refused_part_with_local_numbers(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    source = captured(
        hub, "parts", "## First\nWe agreed to proceed with the plan.\n## Second\nWe agreed to proceed with the plan.\n"
    )
    log = model(
        settings_path,
        """
second = 'part: 2 of 2' in prompt
bad = second and 'Your last reply was rejected' not in prompt
reply = dict(outcome='records', records=[record(statement='Second' if second else 'First',
                                               kind='wrong' if bad else 'decision')])
""",
        part_chars=60,
    )
    assert call(settings_path, "intake", "--stats") == 0
    stats = json.loads(capsys.readouterr().out)
    assert stats["calls"] == 3 and stats["landed"] == 1
    seen = prompts(log)
    assert sum("part: 1 of 2" in p for p in seen) == 1
    retried = next(p for p in seen if "Your last reply was rejected" in p)
    assert "- record 1:" in retried and "- record 2:" not in retried
    assert state(hub, source).state == "landed"
    assert len(timeline(hub, root(hub, "scope-a").uid, date.min, date.max)) == 2


@pytest.mark.parametrize("failure", ["exit", "timeout", "no_json", "unusable"])
def test_intake_call_failure_leaves_source_due_and_continues(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str], failure: str
) -> None:
    with settings_path.open("a", encoding="utf-8") as stream:
        stream.write("\n[queue]\nmax_attempts = 2\n")
    failed = captured(hub, "failure", "FAIL\nWe agreed to proceed with the plan.")
    landed = captured(hub, "success")
    fail = {
        "exit": "sys.exit(4)",
        "timeout": "time.sleep(3)",
        "no_json": "print('no reply'); sys.exit(0)",
        "unusable": "print('{}'); sys.exit(0)",
    }[failure]
    model(
        settings_path,
        f"if 'FAIL' in prompt:\n    {fail}\nreply = dict(outcome='records', records=[record()])",
        timeout=1,
    )
    assert call(settings_path, "intake", "--stats") == 0
    stats = json.loads(capsys.readouterr().out)
    assert stats["landed"] == 1 and state(hub, landed).state == "landed"
    if failure == "exit":
        # The command's own failure says nothing about the source.
        assert stats["call_failed"] == 1 and stats["first_failure"]
        assert state(hub, failed).state == "due" and state(hub, failed).attempts == 0
        assert call(settings_path, "intake") == 0
        assert "left due" in capsys.readouterr().out
    else:
        # A reply the model got wrong, or a call that runs out of time, counts against the source,
        # and a second one ends the retries.
        assert stats["call_failed"] == 0 and state(hub, failed).attempts == 1
        assert call(settings_path, "intake") == 0
        assert capsys.readouterr().out == "" and state(hub, failed).state == "attention"


def test_intake_second_refusal_needs_attention(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    with settings_path.open("a", encoding="utf-8") as stream:
        stream.write("\n[queue]\nmax_attempts = 2\n")
    source = captured(hub, "refusal")
    model(settings_path, "reply = dict(outcome='records', records=[record(kind='invented')])")
    assert call(settings_path, "intake", "--stats") == 0
    stats = json.loads(capsys.readouterr().out)
    assert stats["calls"] == 2 and stats["refused"] == 2 and stats["attention"] == 1
    assert state(hub, source).state == "attention" and state(hub, source).attempts == 2
    assert timeline(hub, root(hub, "scope-a").uid, date.min, date.max) == []


def test_taken_topic_retry_names_its_holder(hub: Settings, settings_path: Path) -> None:
    filed(hub, "Release work")
    holder = commit_subjects(hub, [("Planting", "project", "scope-a", ())])[0]
    assert grow(hub, Growth(((root(hub, "scope-a").uid, "Release work"),), into=holder.uid)).code == "grown"
    source = captured(hub, "taken")
    log = model(
        settings_path,
        "changes = dict(subject=uid('Planting'), topic=None) if 'Your last reply was rejected' in prompt else {}\n"
        "reply = dict(outcome='records', records=[record(**changes)])",
    )
    assert call(settings_path, "intake") == 0
    retried = prompts(log)[1]
    assert f"{handles(retried)['Planting']} ({holder.title}, scope {holder.scope})" in retried
    assert state(hub, source).state == "landed"


def test_reopen_taken_topic_and_retry_with_unshown_holder(
    hub: Settings, settings_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (original,) = filed(hub, "Release work")
    (holder,) = commit_subjects(hub, [("Planting", "project", "scope-a", ())])
    assert grow(hub, Growth(((original.subject, original.topic),), into=holder.uid)).code == "grown"
    source = captured(hub, "taken", family="mail")
    proposed = replace(original, source_id=source.source_id, version=source.version)
    with closing(queue.open_db(hub)) as db:
        for _ in range(hub.queue.max_attempts):
            assert publish(hub, db, source, [proposed]).code == "refused"
    parked = state(hub, source)
    assert (parked.state, parked.reason, parked.attempts) == ("attention", "topic_taken", hub.queue.max_attempts)
    assert (
        call(
            settings_path,
            "reopen",
            "--source-id",
            source.source_id,
            "--version",
            source.version,
            "--reason",
            parked.reason,
        )
        == 0
    )
    assert state(hub, source) == source

    monkeypatch.setattr("hubcore.subject_map.activity.quiet", lambda *args: frozenset({holder.uid}))
    log = model(
        settings_path,
        "holder = re.search(r'this topic now belongs to the subject (\\S+)', prompt)\n"
        "changes = dict(subject=holder[1], topic=None) if holder else {}\n"
        "reply = dict(outcome='records', records=[record(**changes)])",
    )
    assert call(settings_path, "intake") == 0
    first, retry = prompts(log)
    assert holder.title not in handles(first) and holder.uid not in first
    assert f"{holder.uid} ({holder.title}, scope {holder.scope})" in retry
    assert state(hub, source).state == "landed"
    assert any(record.source_id == source.source_id for record in timeline(hub, holder.uid, date.min, date.max))


def test_intake_names_the_person_in_the_source_on_namesake_retry(hub: Settings, settings_path: Path) -> None:
    key = "email:casey.park@example.test"
    person = add_subject(hub, "Casey Park", "person", "shared", (key,))
    outside = add_subject(hub, "Casey Wu", "person", "shared", ("email:casey.wu@example.test",))
    text = "Casey joined the new choir."
    source = captured(hub, "namesake", text, keys=(key,))
    log = model(
        settings_path,
        f"subject = {person!r} if 'Your last reply was rejected' in prompt else {outside!r}\n"
        f"reply = dict(outcome='records', records=[record(subject=subject, topic=None, statement={text!r}, "
        f"quote={text!r})])",
    )
    assert call(settings_path, "intake") == 0
    _, retried = prompts(log)
    reason = retried.split("Your last reply was rejected")[1]
    assert f"{handles(retried)['Casey Park']} (Casey Park)" in reason
    assert "refile under their subject id" in reason
    assert "write that person's full name in the statement" in reason
    assert "file the record under the root with a topic" in reason
    assert state(hub, source).state == "landed"


def test_maps_obey_scope_quiet_and_topic_windows(hub: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "hubcore.layout.time.time_ns", lambda: int(datetime(2026, 1, 1, tzinfo=UTC).timestamp()) * 10**9
    )
    quiet, own, other, shared = commit_subjects(
        hub,
        [
            ("Quiet", "project", "scope-a", ()),
            ("Own", "person", "scope-a", ()),
            ("Other", "project", "scope-b", ()),
            ("Common", "person", "shared", ()),
        ],
    )
    filed(hub, "Old topic")
    records = filed(hub, "Recent topic")
    source = captured(hub, "recent")
    recent = replace(records[0], day=date(2026, 3, 1), source_id=source.source_id, version=source.version)
    with closing(queue.open_db(hub)) as db:
        assert publish(hub, db, source, [recent]).code == "landed"
    offered = librarian.subject_map(hub, "scope-a")
    assert own.uid in offered and shared.uid in offered
    assert quiet.uid not in offered and other.uid not in offered
    assert root(hub, "shared").uid not in offered and root(hub, "scope-b").uid not in offered
    assert "    open topic: Recent topic" in offered and "open topic: Old topic" not in offered
    full = librarian.subject_map(hub)
    assert all(s.uid in full for s in subjects(hub).values())


@pytest.mark.parametrize("people_in_map", [None, "all", "keyed"])
def test_intake_offers_people_using_the_queued_source_keys(
    hub: Settings, settings_path: Path, people_in_map: str | None
) -> None:
    for title, kind, scope, keys in (
        ("Ada Jones", "person", "shared", ("email:ada@example.test",)),
        ("Cal Doe", "person", "shared", ("phone:+12025550111",)),
        ("Vee Doe", "person", "shared", ()),
        ("Travel", "project", "scope-a", ()),
    ):
        add_subject(hub, title, kind, scope, keys)
    log = model(settings_path, "reply = dict(outcome='skip', records=[], skip_reason='nothing due')")
    if people_in_map is not None:
        with settings_path.open("a") as stream:
            stream.write(f'people_in_map = "{people_in_map}"\n')
    for name, key in (("First source", "email:ada@example.test"), ("Second source", "phone:+12025550111")):
        path = hub.root / hub.layout.sources / f"{name}.txt"
        path.write_text(name)
        commit_path(hub, path)
        assert (
            call(
                settings_path,
                "enqueue",
                "--family",
                "test",
                "--source-id",
                name.replace(" ", "-"),
                "--path",
                str(path.relative_to(hub.root)),
                "--key",
                f"{key}=scope-a",
            )
            == 0
        )
    captured(hub, "unkeyed", "Unkeyed source")
    assert call(settings_path, "intake") == 0
    offered = {prompt.rstrip().splitlines()[-1]: prompt for prompt in prompts(log)}
    assert set(offered) == {"First source", "Second source", "Unkeyed source"}
    for name, prompt in offered.items():
        shown = handles(prompt)
        assert {"Travel", "scope-a", "Vee Doe"} <= shown.keys()
        assert ("Ada Jones" in shown) == (people_in_map != "keyed" or name == "First source")
        assert ("Cal Doe" in shown) == (people_in_map != "keyed" or name == "Second source")


def test_intake_matches_filed_people_across_source_headers(hub: Settings, settings_path: Path) -> None:
    phone = "phone:+12025550111"
    ada = add_subject(hub, "Ada Jones", "person", "shared", (phone, "email:ADA@example.test"))
    unrelated = add_subject(hub, "Cal Doe", "person", "shared", ("email:cal@example.test",))
    other_scope = add_subject(hub, "Pat Doe", "person", "scope-b", ("email:pat@example.test",))
    log = model(
        settings_path,
        "quote = prompt.rstrip().splitlines()[-1]\n"
        "reply = dict(outcome='records', records=["
        "record(subject=uid('Ada Jones'), kind='learned', topic='', statement=quote, quote=quote)])",
    )
    with settings_path.open("a") as stream:
        stream.write('people_in_map = "keyed"\n')
    quotes = {"texts": "Ada Jones tends the ferns on Mondays."}
    captured(hub, "texts", quotes["texts"], family="texts", keys=(phone,))
    for name, family, quote, header in (
        (
            "new-mail",
            "mail",
            "Ada Jones prefers to get seed lists by email.",
            "participants:\n- name: Ada\n  email: ada@example.test\n  trusted: true\n"
            "- name: Cal Doe\n  email: cal@example.test\n  trusted: false",
        ),
        (
            "old-mail",
            "mail",
            "Ada Jones works in the greenhouse.",
            "participants:\n- 'Jones, Ada <ada@example.test>'",
        ),
        (
            "meeting",
            "meeting",
            "Ada Jones is responsible for labeling our seedlings.",
            "type: meeting\nmeeting_id: example\nsource: wispr\nattendees:\n"
            "- label: Ada\n  emails:\n  - ada@example.test\n- label: Pat\n  emails:\n  - pat@example.test",
        ),
        (
            "calendar",
            "calendar",
            "Ada Jones is attending the seed exchange.",
            "type: calendar-event\norganizer:\n  email: pat@example.test\nattendees:\n- email: ada@example.test",
        ),
        (
            "files",
            "files",
            "Ada Jones reviewed the planting schedule.",
            "type: contact-list\npeople:\n- name: Ada\n  email: ada@example.test\n- name: Pat\n"
            "  email: pat@example.test",
        ),
        (
            "no-names",
            "meeting",
            "Ada Jones is taking over the seed inventory.",
            "type: note\nmeeting_id: example\nattendees:\n  - ada@example.test\n  - pat@example.test",
        ),
    ):
        quotes[name] = quote
        captured(
            hub,
            name,
            f"---\n{header}\n---\n\n{quote}",
            family=family,
            keys=("domain:test",),
        )
    assert call(settings_path, "intake") == 0
    offered = {prompt.rstrip().splitlines()[-1]: prompt for prompt in prompts(log)}
    assert set(offered) == set(quotes.values())
    for quote, prompt in offered.items():
        shown = handles(prompt)
        assert f"- {shown['Ada Jones']} | person | shared | Ada Jones |" in prompt
        assert unrelated not in prompt and other_scope not in prompt and "Cal Doe" not in shown
        if quote != quotes["texts"]:
            assert f"people in this conversation: {shown['Ada Jones']} (Ada Jones)" in prompt
    assert {record.source_id: record.statement for record in timeline(hub, ada, date.min, date.max)} == quotes


def test_intake_limit_publishes_oldest_first(hub: Settings, settings_path: Path) -> None:
    first = captured(hub, "first")
    second = captured(hub, "second")
    model(settings_path, "reply = dict(outcome='records', records=[record()])")
    assert call(settings_path, "intake", "--limit", "1") == 0
    assert state(hub, first).state == "landed" and state(hub, second).state == "due"


def test_nightly_grows_then_shared_joins_the_new_subject(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    evidence = filed(hub, "Catalog work", count=3)
    stray = filed(hub, "Catalog followup", scope="shared")
    log = model(
        settings_path,
        """
if 'Root: scope-a (scope scope-a)' in prompt:
    decisions = [dict(topic=n, outcome='subject', title='Catalog', about='Seed catalog printing.',
                      kind='project', scope='scope-a') for n, title in decide]
else:
    decisions = [dict(topic=n, outcome='join', subject_id=uid('Catalog')) for n, title in decide]
reply = dict(decisions=decisions, reviews=[])
""",
    )
    assert call(settings_path, "nightly", "--stats") == 0
    stats = json.loads(capsys.readouterr().out)
    assert stats == {"calls": 2, "failed_calls": 0, "subject:grown": 1, "join:grown": 1}
    catalog = next(s for s in subjects(hub).values() if s.title == "Catalog")
    assert set(timeline(hub, catalog.uid, date.min, date.max)) == set(evidence + stray)
    assert open_topics(hub) == []
    assert "Root: scope-a (scope scope-a)" in prompts(log)[0]
    assert "Root: The organization (scope shared)" in prompts(log)[1]
    assert "Catalog" in handles(prompts(log)[1]) and catalog.uid not in prompts(log)[1]
    assert call(settings_path, "nightly") == 0 and capsys.readouterr().out == ""


def test_nightly_joins_one_record_and_retries_without_taken_same_work(hub: Settings, settings_path: Path) -> None:
    target = commit_subjects(hub, [("Planting", "project", "scope-a", ())])[0]
    records = filed(hub, "One task") + filed(hub, "Another task")
    model(
        settings_path,
        """
first, second = decide
reply = dict(decisions=[dict(topic=first[0], outcome='join', subject_id=uid('Planting')),
                        dict(topic=second[0], outcome='join', subject_id=uid('Planting'), same_work=[first[0]])],
             reviews=[])
""",
    )
    assert call(settings_path, "nightly") == 0
    assert set(timeline(hub, target.uid, date.min, date.max)) == set(records)
    assert open_topics(hub) == []


def test_nightly_combines_same_work_evidence(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    evidence = filed(hub, "First task", count=2) + filed(hub, "Second task")
    model(
        settings_path,
        """
first, second = decide
reply = dict(decisions=[dict(topic=first[0], outcome='subject', title='Planting', about='The entire planting plan.',
                            kind='project', scope='scope-a', same_work=[second[0]])], reviews=[])
""",
    )
    assert call(settings_path, "nightly", "--stats") == 0
    assert json.loads(capsys.readouterr().out) == {"calls": 1, "failed_calls": 0, "subject:grown": 1}
    with closing(queue.open_db(hub)) as db:
        assert queue.get_marker(db, librarian.NIGHTLY_MARKER) is not None
    target = next(s for s in subjects(hub).values() if s.title == "Planting")
    assert set(timeline(hub, target.uid, date.min, date.max)) == set(evidence)


def test_nightly_folds_flagged_subject_without_due_topics(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    source_page, target = commit_subjects(
        hub, [("A phase", "project", "scope-a", ()), ("Planting", "project", "scope-a", ())]
    )
    record = filed(hub, "Phase task")[0]
    assert grow(hub, Growth(((record.subject, record.topic),), into=source_page.uid)).code == "grown"
    flags = settings_path.parent / "flags.json"
    flags.write_text(json.dumps({source_page.uid: {"proposal": target.uid, "reason": "One seed catalog."}}))
    log = model(
        settings_path,
        "reply = dict(decisions=[], reviews=[dict(subject='S1', outcome='fold', subject_id=uid('Planting'))])",
    )
    assert call(settings_path, "nightly", "--flags", str(flags), "--stats") == 0
    assert json.loads(capsys.readouterr().out) == {"calls": 1, "failed_calls": 0, "fold:folded": 1}
    assert subjects(hub)[source_page.uid].into == target.uid
    assert timeline(hub, target.uid, date.min, date.max) == [record]
    (prompt,) = prompts(log)
    assert f"Proposes {target.uid}. One seed catalog." in prompt and record.statement in prompt


@pytest.mark.parametrize("failure", ["exit", "incomplete"])
def test_nightly_marker_moves_only_after_clean_calls_and_selects_new_landings(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str], failure: str
) -> None:
    filed(hub, "Old work")
    signal = settings_path.parent / "fail"
    signal.write_text("fail")
    bad = "sys.exit(1)" if failure == "exit" else "print(json.dumps(dict(decisions=[], reviews=[]))); sys.exit(0)"
    log = model(
        settings_path,
        f"if Path({str(signal)!r}).exists():\n    {bad}\n"
        "reply = dict(decisions=[dict(topic=n, outcome='wait') for n, title in decide], reviews=[])",
    )
    with closing(queue.open_db(hub)) as db:
        before = datetime.now(UTC) - timedelta(days=1)
        queue.set_marker(db, librarian.NIGHTLY_MARKER, queue.utc_iso(before))
    assert call(settings_path, "nightly", "--stats") == 0
    assert json.loads(capsys.readouterr().out)["failed_calls"] == 1
    with closing(queue.open_db(hub)) as db:
        assert queue.get_marker(db, librarian.NIGHTLY_MARKER) == queue.utc_iso(before)
    signal.unlink()
    started = datetime.now(UTC)
    assert call(settings_path, "nightly", "--stats") == 0
    assert json.loads(capsys.readouterr().out)["wait:wait"] == 1
    with closing(queue.open_db(hub)) as db:
        marker = queue.get_marker(db, librarian.NIGHTLY_MARKER)
        assert marker is not None and started <= datetime.fromisoformat(marker) <= datetime.now(UTC)
    assert call(settings_path, "nightly", "--stats") == 0
    assert json.loads(capsys.readouterr().out)["calls"] == 0
    filed(hub, "New work")
    assert call(settings_path, "nightly", "--stats") == 0
    assert json.loads(capsys.readouterr().out)["calls"] == 1
    last = prompts(log)[-1]
    assert any("New work" in line and "DECIDE" in line for line in last.splitlines())
    assert any("Old work" in line and "DECIDE" not in line for line in last.splitlines())


def test_nightly_counts_core_refusals_and_advances_marker(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    filed(hub, "Early work")
    model(
        settings_path,
        "decisions = [dict(topic=n, outcome='subject', title='Planting', about='Planting work.', "
        "scope='scope-a') for n, title in decide]\nreply = dict(decisions=decisions, reviews=[])",
    )
    assert call(settings_path, "nightly", "--stats") == 0
    assert json.loads(capsys.readouterr().out)["subject:too_early"] == 1
    with closing(queue.open_db(hub)) as db:
        assert queue.get_marker(db, librarian.NIGHTLY_MARKER) is not None


def test_nightly_keeps_an_omitted_topic_due_after_a_partial_reply(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    filed(hub, "One topic")
    filed(hub, "Other topic")
    before = queue.utc_iso(datetime.now(UTC) - timedelta(days=1))
    with closing(queue.open_db(hub)) as db:
        queue.set_marker(db, librarian.NIGHTLY_MARKER, before)
    signal = settings_path.with_name("partial")
    signal.touch()
    log = model(
        settings_path,
        f"picked = decide[:1] if Path({str(signal)!r}).exists() else decide\n"
        "reply = dict(decisions=[dict(topic=n, outcome='wait', same_work=[decide[-1][0]]) "
        "for n, title in picked], reviews=[])",
    )

    assert call(settings_path, "nightly", "--stats") == 0
    report = json.loads(capsys.readouterr().out)
    assert report["wait:wait"] == report["failed_calls"] == 1
    with closing(queue.open_db(hub)) as db:
        assert queue.get_marker(db, librarian.NIGHTLY_MARKER) == before

    signal.unlink()
    assert call(settings_path, "nightly", "--stats") == 0
    assert json.loads(capsys.readouterr().out)["wait:wait"] == 2
    first, second = prompts(log)
    omitted = [line for line in first.splitlines() if line.endswith("| DECIDE")][1]
    assert omitted in second.splitlines()
    assert call(settings_path, "nightly", "--stats") == 0
    assert json.loads(capsys.readouterr().out)["calls"] == 0


@pytest.mark.parametrize("command", ["intake", "nightly"])
def test_librarian_requires_a_command(settings_path: Path, capsys: pytest.CaptureFixture[str], command: str) -> None:
    assert call(settings_path, command) == 2
    assert "librarian.command" in capsys.readouterr().out


def test_queue_migrates_context_and_stores_markers(hub: Settings) -> None:
    source = captured(hub, "existing")
    with closing(queue.open_db(hub)) as db:
        db.execute("ALTER TABLE source_versions DROP COLUMN context")
        db.execute("ALTER TABLE source_versions DROP COLUMN keys")
        db.commit()
    with closing(queue.open_db(hub, readonly=True)) as db:
        found = queue.get(db, source.source_id, source.version)
        assert found is not None and found.keys == ()
    with closing(queue.open_db(hub)) as db:
        found = queue.get(db, source.source_id, source.version)
        assert found is not None and found.context == "" and found.keys == ()
        assert queue.get_marker(db, "example") is None
        queue.set_marker(db, "example", "first")
        queue.set_marker(db, "example", "second")
    with closing(queue.open_db(hub)) as db:
        assert queue.get_marker(db, "example") == "second"


def test_parts_preserve_body_and_cut_at_boundaries() -> None:
    body = "## First\n" + "a" * 45 + "\n\n" + "b" * 45 + "\n### Second\n" + "c" * 100
    cut = librarian.parts("---\nkey: value\n---\n" + body, 70)
    assert "".join(cut) == body and all(len(part) <= 70 for part in cut)
    assert cut[0].endswith("a" * 45)
    assert librarian.parts("---\nunclosed", 70) == ["---\nunclosed"]
    assert librarian.parts("---\n---\nBody", 70) == ["Body"]
    assert librarian.parts("---\r\nkey: value\r\n---\r\nBody", 70) == ["Body"]


def test_intake_keeps_good_parts_pending_if_another_call_fails(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    source = captured(
        hub,
        "partial",
        "## First\nWe agreed to proceed with the plan.\n## Second\nWe agreed to proceed with the plan.\n",
    )
    model(
        settings_path,
        "if 'part: 2 of 2' in prompt:\n    sys.exit(1)\nreply = dict(outcome='records', records=[record()])",
        part_chars=60,
    )
    assert call(settings_path, "intake", "--stats") == 0
    stats = json.loads(capsys.readouterr().out)
    assert stats["call_failed"] == 1 and stats["landed"] == 0
    assert state(hub, source).state == "due" and state(hub, source).attempts == 0
    assert timeline(hub, root(hub, "scope-a").uid, date.min, date.max) == []


def test_intake_mixed_skip_and_records_publish_together(hub: Settings, settings_path: Path) -> None:
    source = captured(
        hub, "mixed", "## First\nWe agreed to proceed with the plan.\n## Second\nWe agreed to proceed with the plan.\n"
    )
    model(
        settings_path,
        "reply = (dict(outcome='skip', skip_reason='No new facts.', records=[]) if 'part: 1 of 2' in prompt "
        "else dict(outcome='records', records=[record()]))",
        part_chars=60,
    )
    assert call(settings_path, "intake") == 0
    assert state(hub, source).state == "landed"
    assert len(timeline(hub, root(hub, "scope-a").uid, date.min, date.max)) == 1


def test_failed_retry_uses_only_the_publish_attempt(hub: Settings, settings_path: Path) -> None:
    source = captured(hub, "retry-failure")
    model(
        settings_path,
        "if 'Your last reply was rejected' in prompt:\n    sys.exit(1)\n"
        "reply = dict(outcome='records', records=[record(kind='wrong')])",
        model_family="primary-family",
    )
    fallback = settings_path.parent / "fallback.py"
    called = settings_path.parent / "fallback-called"
    fallback.write_text(f"from pathlib import Path\nPath({str(called)!r}).touch()\n")
    with settings_path.open("a") as stream:
        stream.write(
            '\nfallback = "backup"\n[[librarian.writers]]\nname = "backup"\nmodel_family = "backup-family"\n'
            f"command = {json.dumps([sys.executable, str(fallback)])}\n"
        )
    assert call(settings_path, "intake") == 0
    assert state(hub, source).state == "retrying" and state(hub, source).attempts == 1
    assert not called.exists()


def test_intake_runs_commands_in_parallel(hub: Settings, settings_path: Path) -> None:
    first, second = captured(hub, "one"), captured(hub, "two")
    ready = settings_path.parent / "ready"
    ready.mkdir()
    model(
        settings_path,
        f"ready = Path({str(ready)!r})\n"
        "(ready / str(__import__('os').getpid())).touch()\n"
        "deadline = time.monotonic() + 4\n"
        "while len(list(ready.iterdir())) < 2 and time.monotonic() < deadline:\n    time.sleep(0.01)\n"
        "if len(list(ready.iterdir())) < 2:\n    sys.exit(1)\n"
        "reply = dict(outcome='records', records=[record()])",
    )
    assert call(settings_path, "intake") == 0
    assert state(hub, first).state == "landed" and state(hub, second).state == "landed"


def test_intake_publishes_in_order_while_later_fallbacks_start_in_parallel(hub: Settings, settings_path: Path) -> None:
    release = settings_path.parent / "release-writer"
    fallback_started = settings_path.parent / "fallback-started"
    first = captured(hub, "first", "We agreed to proceed with the plan. An early answer.")
    slow = captured(hub, "slow", "We agreed to proceed with the plan. Hold this answer.")
    last = captured(hub, "last", "We agreed to proceed with the plan. Use the backup.")
    model(
        settings_path,
        f"release = Path({str(release)!r})\n"
        "if 'Hold this answer.' in prompt:\n    while not release.exists():\n        time.sleep(0.01)\n"
        "if 'Use the backup.' in prompt:\n    sys.exit('writer unavailable for this source')\n"
        "reply = dict(outcome='records', records=[record()])",
        model_family="primary-family",
    )
    fallback = settings_path.parent / "fallback.py"
    fallback.write_text(
        f"from pathlib import Path\nPath({str(fallback_started)!r}).touch()\n"
        'print(\'{"outcome": "skip", "records": [], "skip_reason": "Reviewed by backup"}\')\n'
    )
    with settings_path.open("a") as stream:
        stream.write(
            '\nfallback = "backup"\n[[librarian.writers]]\nname = "backup"\nmodel_family = "backup-family"\n'
            f"command = {json.dumps([sys.executable, str(fallback)])}\n"
        )

    with ThreadPoolExecutor(max_workers=1) as pool:
        running = pool.submit(call, settings_path, "intake")
        try:
            deadline = time.monotonic() + 4
            while time.monotonic() < deadline and not running.done():
                if fallback_started.exists() and state(hub, first).state == "landed":
                    break
                time.sleep(0.02)
            assert state(hub, first).state == "landed"
            assert fallback_started.exists()
            assert state(hub, slow).state == state(hub, last).state == "due"
        finally:
            release.touch()
        assert running.result() == 0
    assert state(hub, slow).state == "landed"
    assert state(hub, last).reason == "Reviewed by backup"


def test_nightly_batches_decisions_and_shows_review_once(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    source = captured(hub, "many-topics")
    records = [
        Record(
            root(hub, "scope-a").uid,
            date(2026, 1, 2),
            "status",
            f"Work {i} started.",
            "We agreed to proceed with the plan",
            source.source_id,
            source.version,
            topic=f"Work {i}",
        )
        for i in range(26)
    ]
    with closing(queue.open_db(hub)) as db:
        assert publish(hub, db, source, records).code == "landed"
    flagged = commit_subjects(hub, [("Planting", "project", "scope-a", ())])[0]
    flags = settings_path.parent / "flags.json"
    flags.write_text(json.dumps({flagged.uid: {"reason": "Is it one whole piece of work?"}}))
    log = model(
        settings_path,
        "reply = dict(decisions=[dict(topic=n, outcome='wait') for n, title in decide],\n"
        "             reviews=[dict(subject=n, outcome='keep') for n in "
        "re.findall(r'^(S\\d+) \\| .* \\| REVIEW$', prompt, re.M)])",
    )
    assert call(settings_path, "nightly", "--flags", str(flags), "--stats") == 0
    assert json.loads(capsys.readouterr().out) == {"calls": 2, "failed_calls": 0, "wait:wait": 26, "keep:keep": 1}
    seen = prompts(log)
    assert sorted(sum(line.endswith("| DECIDE") for line in p.splitlines()) for p in seen) == [1, 25]
    assert sum("Subjects marked REVIEW" in p for p in seen) == 1
    assert all("Other open topics under this root" in p for p in seen)


def test_nightly_first_run_uses_active_window_but_new_landings_can_revive_old_topics(
    hub: Settings, settings_path: Path
) -> None:
    old = filed(hub, "Old work")[0]
    source = captured(hub, "latest")
    latest = replace(old, day=date(2026, 4, 1), topic="Recent work", source_id=source.source_id, version=source.version)
    with closing(queue.open_db(hub)) as db:
        assert publish(hub, db, source, [latest]).code == "landed"
    log = model(
        settings_path, "reply = dict(decisions=[dict(topic=n, outcome='wait') for n, title in decide], reviews=[])"
    )
    assert call(settings_path, "nightly") == 0
    first = prompts(log)[0]
    assert any("Recent work" in line and "DECIDE" in line for line in first.splitlines())
    assert not any(line.startswith("T") and " | Old work | " in line for line in first.splitlines())
    source = captured(hub, "late-arrival")
    late = replace(old, source_id=source.source_id, version=source.version)
    with closing(queue.open_db(hub)) as db:
        assert publish(hub, db, source, [late]).code == "landed"
    assert call(settings_path, "nightly") == 0
    last = prompts(log)[-1]
    assert any("Old work" in line and "DECIDE" in line for line in last.splitlines())
    assert any("Recent work" in line and "DECIDE" not in line for line in last.splitlines())


def test_nightly_marker_uses_start_time_and_preserves_landings_during_a_call(
    hub: Settings, settings_path: Path
) -> None:
    first = filed(hub, "Before run")[0]
    late = captured(hub, "during-run")
    late_record = replace(first, topic="During run", source_id=late.source_id, version=late.version)
    log = model(
        settings_path,
        f"db_path = Path({str(hub.state / 'queue.sqlite')!r})\n"
        "import sqlite3\nfrom datetime import UTC, datetime\n"
        "with sqlite3.connect(db_path) as db:\n"
        "    db.execute(\"UPDATE source_versions SET state = 'landed', settled_at = ? "
        "WHERE source_id = 'during-run'\", (datetime.now(UTC).isoformat(),))\n"
        "reply = dict(decisions=[dict(topic=n, outcome='wait') for n, title in decide], reviews=[])",
    )
    assert call(settings_path, "nightly") == 0
    # Materialize the record that landed during the call after its topic snapshot was built.
    from hubcore.records import record_path, render

    path = record_path(hub, late_record)
    path.write_text(path.read_text() + render(late_record) + "\n")
    assert call(settings_path, "nightly") == 0
    assert any("During run" in line and "DECIDE" in line for line in prompts(log)[-1].splitlines())


def test_custom_writer_and_nightly_templates(hub: Settings, settings_path: Path) -> None:
    source = captured(hub, "custom")
    log = model(settings_path, "reply = dict(outcome='skip', skip_reason='Custom prompt received.', records=[])")
    writer, night = settings_path.parent / "writer.md", settings_path.parent / "nightly.md"
    writer.write_text("Custom writer for {owner} and {agent}\n{subjects}\n{header}\n{text}")
    night.write_text("Custom nightly for {owner} and {agent}\n{subjects}\n{header}\n{text}")
    with settings_path.open("a") as stream:
        stream.write(f"writer_prompt = {json.dumps(str(writer))}\nnightly_prompt = {json.dumps(str(night))}\n")
    assert call(settings_path, "intake") == 0 and state(hub, source).state == "skipped"
    assert prompts(log)[0].startswith(f"Custom writer for {hub.owner.name} and {hub.owner.agent}")
    filed(hub, "Night work")
    script = settings_path.parent / "model.py"
    script.write_text(
        script.read_text().replace(
            "reply = dict(outcome='skip', skip_reason='Custom prompt received.', records=[])",
            "reply = dict(decisions=[dict(topic=n, outcome='wait') for n, title in decide], reviews=[])",
        )
    )
    assert call(settings_path, "nightly") == 0
    assert prompts(log)[-1].startswith(f"Custom nightly for {hub.owner.name} and {hub.owner.agent}")


def test_the_writer_reads_the_hubs_own_brief(hub: Settings, settings_path: Path) -> None:
    captured(hub, "worded")
    brief = settings_path.parent / "brief.toml"
    brief.write_text('party = "gardener"\n[writer]\nrecords = "Record what grew, for {owner}."\n')
    settings_path.write_text(settings_path.read_text().replace("[hub]\n", f"[hub]\nbrief = {json.dumps(str(brief))}\n"))
    log = model(settings_path, "reply = dict(outcome='skip', skip_reason='Nothing lasting.', records=[])")
    assert call(settings_path, "intake") == 0
    assert f"Record what grew, for {hub.owner.name}." in prompts(log)[0]
    assert "Something done for a gardener" in prompts(log)[0]


@pytest.mark.parametrize("hidden", ["", "no {{subjects}} here", "a cut map {subjects:.0}"])
@pytest.mark.parametrize("full_id", [False, True])
def test_a_template_without_the_map_gives_no_handles(
    hub: Settings, settings_path: Path, full_id: bool, hidden: str
) -> None:
    source = captured(hub, "hidden")
    subject = root(hub, "scope-a").uid if full_id else "M1"
    row = dict(subject=subject, topic="Release work", date="2026-01-02", kind="decision", statement="Proceed.")
    row["quote"] = "We agreed to proceed with the plan"
    model(settings_path, f"reply = dict(outcome='records', records=[{row!r}])")
    writer = settings_path.parent / "writer.md"
    writer.write_text(f"Custom writer for {{owner}}; {hidden}\n{{header}}\n\nSource\n{{text}}")
    with settings_path.open("a") as stream:
        stream.write(f"writer_prompt = {json.dumps(str(writer))}\n")
    assert call(settings_path, "intake") == 0
    assert (state(hub, source).state == "landed") if full_id else (state(hub, source).reason == "unknown_subject")


def test_a_batch_queues_new_versions_once_and_settles_each_from_its_keys(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    for name in ("one", "two"):
        (hub.root / hub.layout.sources / f"{name}.txt").write_text(
            f"We agreed to proceed with {name}.", encoding="utf-8"
        )
    rows = [
        {
            "family": "meeting",
            "source_id": "m:one",
            "path": f"{hub.layout.sources}/one.txt",
            "context": "kind: meeting",
        },
        {
            "family": "meeting",
            "source_id": "m:two",
            "path": f"{hub.layout.sources}/two.txt",
            "keys": ["domain:x=scope-a"],
        },
    ]
    batch = settings_path.parent / "batch.jsonl"
    batch.write_text("\n".join(json.dumps(row) for row in rows), encoding="utf-8")
    assert call(settings_path, "enqueue", "--batch", str(batch)) == 0
    assert json.loads(capsys.readouterr().out) == {"added": 2, "offered": 2, "refused": []}
    assert call(settings_path, "enqueue", "--batch", str(batch)) == 0
    assert json.loads(capsys.readouterr().out) == {"added": 0, "offered": 2, "refused": []}
    # A bad row is reported by its line and the rows around it are still queued.
    (hub.root / hub.layout.sources / "three.txt").write_text("We agreed to proceed with three.", encoding="utf-8")
    third = {"family": "meeting", "source_id": "m:three", "path": f"{hub.layout.sources}/three.txt"}
    missing = {"family": "meeting", "source_id": "m:none", "path": f"{hub.layout.sources}/absent.txt"}
    batch.write_text("\n" + "\n".join(json.dumps(row) for row in (missing, third)), encoding="utf-8")
    assert call(settings_path, "enqueue", "--batch", str(batch)) == 1
    report = json.loads(capsys.readouterr().out)
    assert report["added"] == 1 and [row["line"] for row in report["refused"]] == [2]
    with closing(queue.open_db(hub)) as db:
        found = {s.source_id: s for s in queue.due(db, -1)}
    assert found["m:one"].scope == "shared" and found["m:one"].context == "kind: meeting"
    assert found["m:two"].scope == "scope-a"


def test_a_changed_or_missing_source_file_gets_an_outcome_without_a_call(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    with settings_path.open("a", encoding="utf-8") as stream:
        stream.write("\n[queue]\nmax_attempts = 2\n")
    changed, missing = captured(hub, "changed"), captured(hub, "missing")
    log = model(settings_path, "reply = dict(outcome='records', records=[record()])")
    (hub.root / changed.path).write_text("Other words entirely.", encoding="utf-8")
    (hub.root / missing.path).unlink()
    assert call(settings_path, "intake", "--stats") == 0
    assert json.loads(capsys.readouterr().out)["calls"] == 0 and not log.exists()
    assert state(hub, changed).state == "skipped" and "changed" in state(hub, changed).reason
    assert state(hub, missing).attempts == 1
    assert call(settings_path, "intake") == 0
    assert state(hub, missing).state == "attention"


def test_a_retry_that_drops_its_part_does_not_land_the_rest(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    with settings_path.open("a", encoding="utf-8") as stream:
        stream.write("\n[queue]\nmax_attempts = 2\n")
    source = captured(hub, "dropped")
    model(
        settings_path,
        "reply = (dict(outcome='skip', skip_reason='Nothing.', records=[]) if 'rejected' in prompt "
        "else dict(outcome='records', records=[record(), record(kind='invented')]))",
    )
    assert call(settings_path, "intake", "--stats") == 0
    stats = json.loads(capsys.readouterr().out)
    assert stats["landed"] == 0 and stats["skipped"] == 0
    assert state(hub, source).state == "attention"
    assert timeline(hub, root(hub, "scope-a").uid, date.min, date.max) == []


def test_a_second_pass_finds_the_lock_held_and_does_nothing(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    source = captured(hub, "waiting")
    log = model(settings_path, "reply = dict(outcome='records', records=[record()])")
    with (hub.state / "librarian.lock").open("a+b") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        assert call(settings_path, "intake") == 0 and call(settings_path, "nightly") == 0
    assert capsys.readouterr().out == "" and not log.exists() and state(hub, source).state == "due"


def test_a_pass_runs_under_a_holder_that_passes_its_lock_and_leaves_the_lock_held(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    source = captured(hub, "waiting")
    model(settings_path, "reply = dict(outcome='records', records=[record()])")
    with (hub.state / "librarian.lock").open("a+b") as lock, open(hub.state / "librarian.lock", "a+b") as other:
        fcntl.flock(lock, fcntl.LOCK_EX)
        monkeypatch.setenv(librarian.LOCK_FD_ENV, str(other.fileno()))
        assert call(settings_path, "intake") == 0 and state(hub, source).state == "due"
        monkeypatch.setenv(librarian.LOCK_FD_ENV, str(lock.fileno()))
        assert call(settings_path, "intake") == 0 and state(hub, source).state == "landed"
        with open(hub.state / "librarian.lock", "a+b") as third, pytest.raises(BlockingIOError):
            fcntl.flock(third, fcntl.LOCK_EX | fcntl.LOCK_NB)


def test_nightly_decides_a_flagged_topic_again_with_the_second_readers_note(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (target,) = commit_subjects(hub, [("Planting", "project", "scope-a", ())])
    record = filed(hub, "Stray task")[0]
    with closing(queue.open_db(hub)) as db:
        queue.set_marker(db, librarian.NIGHTLY_MARKER, queue.utc_iso(datetime.now(UTC) + timedelta(minutes=1)))
    log = model(
        settings_path,
        "reply = dict(decisions=[dict(topic=n, outcome='join', subject_id=uid('Planting')) for n, title in decide], "
        "reviews=[])",
    )
    assert call(settings_path, "nightly", "--stats") == 0
    assert json.loads(capsys.readouterr().out)["calls"] == 0
    flags = settings_path.parent / "flags.json"
    flags.write_text(json.dumps({f"{record.subject}:stray task": {"reason": "It is the planting's work."}}))
    assert call(settings_path, "nightly", "--flags", str(flags), "--stats") == 0
    assert json.loads(capsys.readouterr().out) == {"calls": 1, "failed_calls": 0, "join:grown": 1}
    assert timeline(hub, target.uid, date.min, date.max) == [record]
    assert "second reader: It is the planting's work." in prompts(log)[-1]


def rewritten(hub: Settings, name: str, text: str) -> queue.Source:
    """A source captured, or captured again with new text, and committed the way an adapter stores it."""
    source = captured(hub, name, text) if not (hub.root / hub.layout.sources / f"{name}.txt").exists() else None
    path = hub.root / hub.layout.sources / f"{name}.txt"
    if source is None:
        path.write_text(text, encoding="utf-8")
        source = queue.Source(
            name, queue.file_version(path), "text", str(path.relative_to(hub.root)), "scope-a", datetime.now(UTC)
        )
        with closing(queue.open_db(hub)) as db:
            assert queue.enqueue(db, source)
    commit_path(hub, hub.root / source.path)
    return source


def test_a_later_version_is_read_for_what_it_adds(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    log = model(
        settings_path,
        "quote = 'We will ship the release on Friday' if 'ship the release' in prompt else "
        "'We agreed to proceed with the plan'\n"
        "reply = dict(outcome='records', records=[record(quote=quote, statement='Said: ' + quote)])",
    )
    first = "---\ncaptured: 1\n---\nAlice: We agreed to proceed with the plan.\n"
    rewritten(hub, "thread", first)
    assert call(settings_path, "intake") == 0
    second = rewritten(
        hub,
        "thread",
        first.replace("captured: 1", "captured: 2")
        + f"\n---\n\n{versions.CLOSE}\nBob: We will ship the release on Friday.\n",
    )
    assert call(settings_path, "intake") == 0
    sent = prompts(log)[-1]
    assert sent.index("Alice:") < sent.index(versions.OPEN) < sent.index("Bob:") < sent.index(versions.CLOSE)
    # A line of the source that copies a mark does not end the new part early.
    assert sent.count(versions.CLOSE) == 1
    assert state(hub, second).state == "landed"
    # A capture that changes only the header or the spacing adds nothing and costs no call.
    third = rewritten(
        hub, "thread", (hub.root / second.path).read_text().replace("captured: 2", "captured: 3") + "  \n"
    )
    capsys.readouterr()
    assert call(settings_path, "intake", "--stats") == 0
    assert json.loads(capsys.readouterr().out)["calls"] == 0
    assert state(hub, third).state == "skipped" and state(hub, third).reason == queue.NOTHING_NEW


def test_a_later_version_files_no_old_words_twice(hub: Settings, settings_path: Path) -> None:
    def statements() -> list[str]:
        return sorted(line.split("] ")[1].split(" Quote:")[0] for _, line, _ in cited_lines(hub))

    model(
        settings_path,
        "quote = 'We agreed to proceed with the plan'\n"
        "new = dict(quote='We will ship the release on Friday', statement='The release ships on Friday.')\n"
        "old = dict(quote=quote, statement='They ' + ('settled on' if 'Bob:' in prompt else 'chose') + ' the plan.')\n"
        "records = [record(**old)] + ([record(**new)] if 'Bob:' in prompt else [])\n"
        "records += [record(quote=quote, statement='Cara took the plan on.', kind='commitment')] "
        "if 'Dan:' in prompt else []\n"
        "reply = dict(outcome='records', records=records)",
    )
    first = "Alice: We agreed to proceed with the plan.\n"
    second = first + "\nBob: We will ship the release on Friday.\n"
    for text in (first, second):
        rewritten(hub, "thread", text)
        assert call(settings_path, "intake") == 0
    assert statements() == ["The release ships on Friday.", "They chose the plan."]
    # Old words can carry something new when a later reply changes what they amount to.
    rewritten(hub, "thread", second + "\nDan: Yes, please.\n")
    assert call(settings_path, "intake") == 0
    assert statements() == ["Cara took the plan on.", "The release ships on Friday.", "They chose the plan."]
    # A version whose records all repeat filed ones is settled as holding nothing new.
    last = rewritten(hub, "thread", second + "\nDan: Yes, please.\n\nEve: Thanks.\n")
    assert call(settings_path, "intake") == 0
    assert (state(hub, last).state, state(hub, last).reason) == ("skipped", queue.NOTHING_NEW)


def test_a_version_replaced_before_it_was_read_is_not_compared_with(hub: Settings, settings_path: Path) -> None:
    log = model(settings_path, "reply = dict(outcome='skip', skip_reason='nothing', records=[])")
    rewritten(hub, "thread", "Alice: We agreed to proceed with the plan.\n")
    assert call(settings_path, "intake") == 0
    unread = rewritten(hub, "thread", "Alice: We agreed to proceed with the plan.\n\nBob: I will write the test.\n")
    latest = rewritten(hub, "thread", (hub.root / unread.path).read_text() + "\nCara: I will review it.\n")
    assert call(settings_path, "intake") == 0
    assert state(hub, unread).reason == queue.UNREAD
    # When the file holds the unread version's bytes again, that version is due once more.
    (hub.root / unread.path).write_text("Alice: We agreed to proceed with the plan.\n\nBob: I will write the test.\n")
    with closing(queue.open_db(hub)) as db:
        assert queue.enqueue(db, replace(unread, seen_at=datetime.now(UTC)))
    assert state(hub, unread).state == "due"
    sent = prompts(log)[-1]
    assert (
        sent.index(versions.OPEN) < sent.index("Bob:") < sent.index("Cara:") and state(hub, latest).state == "skipped"
    )


def test_marks_survive_any_cut_and_only_parts_with_new_text_are_kept() -> None:
    earlier = "---\ncaptured: 1\n---\n" + "old line\n" * 6
    latest = "old line\n" * 6 + "a new line that is long enough to be cut in two\n" + "another new line\n"
    flags = versions.new_lines(earlier, latest)
    assert flags is not None and flags == [False] * 6 + [True, True]
    for size in range(5, 60):
        pieces = [latest[i : i + size] for i in range(0, len(latest), size)]
        marked = versions.mark_parts(pieces, flags)
        text = "".join(marked)
        # Every part kept opens and closes its own marks, and the new text is all there.
        assert all(part.count(versions.OPEN) == part.count(versions.CLOSE) >= 1 for part in marked)
        plain = text.replace(versions.OPEN + "\n", "").replace(versions.CLOSE + "\n", "").replace("\n", "")
        assert "a new line that is long enough to be cut in twoanother new line" in plain


def test_a_rewrite_with_the_same_fingerprint_is_not_a_new_version(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    model(settings_path, "reply = dict(outcome='records', records=[record()])")
    path = hub.root / hub.layout.sources / "thread.txt"
    batch = settings_path.parent / "batch.jsonl"

    def offer(text: str, fingerprint: str) -> int:
        path.write_text(text, encoding="utf-8")
        row = {"family": "chat", "source_id": "c:1", "path": f"{hub.layout.sources}/thread.txt"}
        batch.write_text(json.dumps({**row, "fingerprint": fingerprint}), encoding="utf-8")
        capsys.readouterr()
        assert call(settings_path, "enqueue", "--batch", str(batch)) == 0
        return json.loads(capsys.readouterr().out)["added"]

    assert offer("Pat: We agreed to proceed with the plan.", "one message") == 1
    # Until the first version is read, a rewrite replaces it, whatever its fingerprint.
    assert offer("Patricia: We agreed to proceed with the plan.", "one message") == 1
    assert call(settings_path, "intake") == 0
    # Once read, a rewrite that holds the same thing is not queued, and one that holds more is.
    assert offer("P. Lee: We agreed to proceed with the plan.", "one message") == 0
    assert offer("P. Lee: We agreed to proceed with the plan.\nSam: Fine.", "two messages") == 1


def test_intake_sends_each_source_to_the_writer_its_id_names(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    default_log = model(settings_path, "reply = dict(outcome='records', records=[record()])")
    script = settings_path.parent / "model.py"
    chat_script = settings_path.parent / "chat-model.py"
    chat_log = settings_path.parent / "chat-prompts.jsonl"
    chat_script.write_text(script.read_text().replace(str(default_log), str(chat_log)), encoding="utf-8")
    with settings_path.open("a") as stream:
        stream.write(
            f'\n[[librarian.writers]]\nprefixes = ["files:", "slack:"]\n'
            f"command = {json.dumps([sys.executable, str(chat_script)])}\nworkers = 1\n"
        )
    for name in ("slack:C1-1", "files:d1", "meeting:m1", "other:x"):
        captured(hub, name, text=f"We agreed to proceed with the plan. Source {name}.")
    assert call(settings_path, "intake", "--stats") == 0
    assert json.loads(capsys.readouterr().out)["landed"] == 4
    chat = "\n".join(prompts(chat_log))
    default = "\n".join(prompts(default_log))
    assert "Source slack:C1-1" in chat and "Source files:d1" in chat
    assert "Source meeting:m1" in default and "Source other:x" in default
    assert "Source meeting" not in chat and "Source slack" not in default


@pytest.mark.parametrize("stats", [False, True])
def test_intake_routes_around_a_blocked_writer_and_retries_with_the_writer_that_answered(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str], stats: bool
) -> None:
    fallback_log = model(
        settings_path,
        "retry = 'Your last reply was rejected' in prompt\n"
        "reply = dict(outcome='records', records=[record(kind='decision' if retry else 'wrong')])",
        model_family="backup-family",
    )
    blocked = settings_path.parent / "blocked.py"
    primary_log = settings_path.parent / "blocked-prompts.jsonl"
    blocked.write_text(
        f"import json, sys\nfrom pathlib import Path\nwith Path({str(primary_log)!r}).open('a') as log:\n"
        "    log.write(json.dumps(sys.stdin.read()) + '\\n')\n"
        "sys.exit('writer unavailable')\n",
        encoding="utf-8",
    )
    with settings_path.open("a") as stream:
        stream.write(
            f'\n[[librarian.writers]]\nname = "primary"\nprefixes = ["chat:"]\n'
            f"command = {json.dumps([sys.executable, str(blocked)])}\n"
            'model_family = "primary-family"\nfallback = "default"\n'
        )
    first = captured(hub, "chat:first", "We agreed to proceed with the plan. First chat.")
    later = captured(hub, "chat:later", "We agreed to proceed with the plan. Later chat.")

    assert call(settings_path, "intake", *(["--stats"] if stats else [])) == 0
    output = capsys.readouterr().out
    if stats:
        assert json.loads(output)["blocked_writers"] == [{"writer": "primary", "fallback": "default", "sources": 2}]
    else:
        assert output == ""
    sent = prompts(primary_log)
    assert any("First chat." in prompt for prompt in sent) and any("Later chat." in prompt for prompt in sent)
    assert set(sent) <= set(prompts(fallback_log))
    assert any("Later chat." in prompt and "Your last reply was rejected" in prompt for prompt in prompts(fallback_log))
    assert state(hub, first).state == state(hub, later).state == "landed"
    citations = {f"{source.source_id}@{source.version}" for source in (first, later)}
    assert published_writers(hub, citations) == dict.fromkeys(citations, frozenset({"backup-family"}))


@pytest.mark.parametrize("primary_reply,reason", [("time.sleep(5)", "call_timeout"), ("print('invalid')", "bad_reply")])
def test_intake_does_not_fall_back_for_a_timeout_or_bad_reply(
    hub: Settings, settings_path: Path, primary_reply: str, reason: str
) -> None:
    log = model(settings_path, f"{primary_reply}\nsys.exit(0)", timeout=1, model_family="primary-family")
    fallback = settings_path.parent / "unused.py"
    used = settings_path.parent / "unexpected-fallback"
    fallback.write_text(f"from pathlib import Path\nPath({str(used)!r}).touch()\n", encoding="utf-8")
    with settings_path.open("a") as stream:
        stream.write(
            '\nfallback = "backup"\n[[librarian.writers]]\nname = "backup"\n'
            f'command = {json.dumps([sys.executable, str(fallback)])}\nmodel_family = "backup-family"\n'
        )
    source = captured(hub, "ordinary")
    assert call(settings_path, "intake") == 0
    queued = state(hub, source)
    assert queued.state == "retrying" and queued.reason == reason and queued.attempts == 1
    assert log.is_file() and not used.exists()


@pytest.mark.parametrize("stats", [False, True])
def test_a_source_failing_both_commands_does_not_block_other_sources(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str], stats: bool
) -> None:
    model(
        settings_path,
        "if 'Poisoned source.' in prompt:\n    sys.exit('first failure')\n"
        "if 'Try the backup.' in prompt:\n    sys.exit('needs the backup')\n"
        "reply = dict(outcome='records', records=[record()])",
        model_family="primary-family",
    )
    backup = settings_path.parent / "backup.py"
    backup.write_text(
        "import sys\nif 'Poisoned source.' in sys.stdin.read():\n    sys.exit('backup failure')\n"
        'print(\'{"outcome": "skip", "records": [], "skip_reason": "Reviewed by backup"}\')\n'
    )
    with settings_path.open("a") as stream:
        stream.write(
            '\nfallback = "backup"\n[[librarian.writers]]\nname = "backup"\n'
            f"command = {json.dumps([sys.executable, str(backup)])}\n"
            'model_family = "backup-family"\nfallback = "default"\n'
        )
    source = captured(hub, "poison", "We agreed to proceed with the plan. Poisoned source.")
    primary = captured(hub, "primary")
    backup_source = captured(hub, "backup", "We agreed to proceed with the plan. Try the backup.")
    assert call(settings_path, "intake", *(["--stats"] if stats else [])) == 0
    output = capsys.readouterr().out
    if stats:
        counts = json.loads(output)
        assert counts["blocked_writers"] == [{"writer": "default", "fallback": "backup", "sources": 1}]
        assert (counts["call_failed"], counts["first_failure"]) == (1, "first failure")
    else:
        assert output == "intake: 1 sources left due: first failure\n"
    queued = state(hub, source)
    assert queued.state == "due" and queued.attempts == 0
    assert state(hub, primary).state == "landed"
    assert state(hub, backup_source).reason == "Reviewed by backup"
    next_source = captured(hub, "next-pass")
    assert call(settings_path, "intake") == 0
    assert state(hub, next_source).state == "landed" and state(hub, source).state == "due"


@pytest.mark.parametrize("stats", [False, True])
def test_intake_does_not_count_a_fallback_that_timed_out(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str], stats: bool
) -> None:
    model(settings_path, "sys.exit('writer unavailable')", timeout=1, model_family="primary-family")
    backup = settings_path.parent / "backup.py"
    backup.write_text("import time\ntime.sleep(5)\n")
    with settings_path.open("a") as stream:
        stream.write(
            '\nfallback = "backup"\n[[librarian.writers]]\nname = "backup"\nmodel_family = "backup-family"\n'
            f"command = {json.dumps([sys.executable, str(backup)])}\n"
        )
    source = captured(hub, "ordinary")
    assert call(settings_path, "intake", *(["--stats"] if stats else [])) == 0
    output = capsys.readouterr().out
    if stats:
        assert json.loads(output)["blocked_writers"] == [{"writer": "default", "fallback": "backup", "sources": 0}]
    else:
        assert output == ""
    queued = state(hub, source)
    assert (queued.state, queued.reason, queued.attempts) == ("retrying", "call_timeout", 1)


def test_intake_settles_matching_prefixes_without_a_model(hub: Settings, settings_path: Path) -> None:
    log = model(settings_path, "reply = dict(outcome='skip', records=[], skip_reason='Model skip')")
    with settings_path.open("a") as stream:
        stream.write('\nsettle_by_code = ["calendar:"]\n')
    calendar = captured(hub, "calendar:one", "Calendar entry.", family="calendar")
    other = captured(hub, "note:one", "A separate note.")
    assert call(settings_path, "intake") == 0
    settled = state(hub, calendar)
    assert settled.state == "skipped" and settled.reason == queue.SETTLED_BY_CODE and settled.attempts == 0
    assert not queue.history_due(settled)
    assert state(hub, other).reason == "Model skip"
    assert all("Calendar entry." not in prompt for prompt in prompts(log))


@pytest.mark.parametrize("fallback_fails", [False, True])
@pytest.mark.parametrize("stats", [False, True])
def test_nightly_uses_the_defaults_fallback(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str], fallback_fails: bool, stats: bool
) -> None:
    filed(hub, "Catalog work", count=3)
    if fallback_fails:
        filed(hub, "Other work", scope="scope-b")
        filed(hub, "Shared work", scope="shared")
    script = settings_path.parent / "model.py"
    model(
        settings_path,
        ("sys.exit('fallback unavailable')\n" if fallback_fails else "")
        + "reply = dict(reviews=[], decisions=[dict(topic=n, outcome='subject', title='Catalog', "
        "about='Seed catalog printing.', kind='project', scope='scope-a') for n, title in decide])",
    )
    command = json.dumps([sys.executable, str(script)])
    missing = json.dumps([str(settings_path.parent / "absent-nightly")])
    settings_path.write_text(
        settings_path.read_text().replace(f"command = {command}", f"command = {missing}")
        + '\nmodel_family = "primary-family"\nfallback = "alternate"\n'
        + f'[[librarian.writers]]\nname = "alternate"\ncommand = {command}\nmodel_family = "backup-family"\n',
        encoding="utf-8",
    )
    assert call(settings_path, "nightly", *(["--stats"] if stats else [])) == 0
    output = capsys.readouterr().out
    if stats:
        counts = json.loads(output)
        assert counts["blocked_writers"] == [
            {"writer": "default", "fallback": "alternate", "sources": 0 if fallback_fails else 1}
        ]
        assert counts["failed_calls"] == (3 if fallback_fails else 0)
        if fallback_fails:
            assert counts["calls"] == 3 and "absent-nightly" in counts["first_failure"]
    elif fallback_fails:
        assert output.startswith("nightly: 3 of 3 calls failed: ") and "absent-nightly" in output
    else:
        assert output == ""
    if fallback_fails:
        assert {topic.title for topic in open_topics(hub)} == {"Catalog work", "Other work", "Shared work"}
    else:
        assert any(subject.title == "Catalog" for subject in subjects(hub).values())


def test_only_a_prompt_for_records_names_their_shape(
    hub: Settings, settings_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(librarian.SCHEMA_ENV, "left over from an outer run")
    captured(hub, "one", "We agreed to proceed with the plan.")
    seen = settings_path.parent / "schemas"
    model(
        settings_path,
        f"import os\nwith Path({str(seen)!r}).open('a') as log:\n"
        f"    log.write(os.environ[{librarian.SCHEMA_ENV!r}] + '\\n')\n"
        "reply = dict(decisions=[]) if decide else dict(outcome='records', records=[record()])",
    )
    assert call(settings_path, "intake") == 0
    assert call(settings_path, "nightly") == 0
    intake, *nightly = seen.read_text().splitlines()
    shape = json.loads(intake)["properties"]["records"]["items"]
    assert set(shape["required"]) == {"subject", "topic", "date", "kind", "statement", "quote", "sensitive"}
    assert nightly and not any(nightly)
