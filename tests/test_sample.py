from __future__ import annotations

import json
import random
import sys
from collections import Counter
from contextlib import closing
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from functools import partial
from pathlib import Path

import pytest
from test_hub import run_git, snapshot, state_snapshot
from test_librarian import call, captured, handles, model, prompts, root, state
from test_librarian import filed as file_records

from hubcore import queue, sample
from hubcore.layout import subjects
from hubcore.publish import publish
from hubcore.records import Record, read_records, record_id
from hubcore.scope import commit_subjects
from hubcore.settings import Settings

filed = partial(file_records, writer_family="writer")


def judge(path: Path, name: str, body: str, *, log_prompts: bool = True) -> Path:
    """A judge command that logs each prompt and replies from `body`, which sets `reply` from `prompt`."""
    script = path.parent / f"{name}.py"
    log = path.parent / f"{name}.jsonl"
    logging = f"with Path({str(log)!r}).open('a') as log:\n    log.write(json.dumps(prompt) + '\\n')\n"
    script.write_text(
        "import json, re, sys\nfrom pathlib import Path\nprompt = sys.stdin.read()\n"
        + (logging if log_prompts else "")
        + "rows = re.findall(r'^- (\\S+) \\| ([^|]+) \\| ([^|]+) \\| ([^|\\n]+)', prompt, re.M)\n"
        "def uid(title):\n    return next(r[0] for r in rows if r[3].strip() == title)\n"
        "reply = dict(supported='yes', overstated=False, scope='right', place='right', subject='whole', of='',"
        " worth='yes', reason='The source gives a different account.')\n" + body + "\nprint(json.dumps(reply))\n",
        encoding="utf-8",
    )
    return log


def configure(
    path: Path, default: str, judges: dict[str, str] | None = None, bars: str = "", model_family: str = "reviewer"
) -> None:
    command = json.dumps([sys.executable, str(path.parent / f"{default}.py")])
    label = f"model_family = {json.dumps(model_family)}\n" if model_family else ""
    lines = [f"\n[sample]\n{label}command = {command}\n{bars}"]
    for family, name in (judges or {}).items():
        command = json.dumps([sys.executable, str(path.parent / f"{name}.py")])
        lines.append(f"[[sample.judges]]\nmodel_family = {json.dumps(family)}\ncommand = {command}\n")
    with path.open("a") as stream:
        stream.write("".join(lines))


def test_weekly_sample_balances_families_and_uses_leftover_slots(hub: Settings, settings_path: Path) -> None:
    filed(hub, "Chat work", family="chat", count=10)
    filed(hub, "Session work", family="session", count=3)
    filed(hub, "Meeting work", family="meeting")
    judge(settings_path, "judge", "")
    configure(settings_path, "judge", bars="size = 7\n")
    assert call(settings_path, "sample") == 0
    taken = sample.load(hub)
    assert taken is not None
    assert Counter(v.family for v in taken.verdicts) == {"chat": 3, "session": 3, "meeting": 1}


def test_weekly_draw_adds_one_candidate_per_recent_writer_skip_to_the_record_pool(
    hub: Settings, settings_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = captured(hub, "many-records")
    records = [
        Record(
            root(hub, "scope-a").uid,
            date(2026, 1, 2),
            "decision",
            f"Proceed with step {i}.",
            "We agreed to proceed with the plan",
            source.source_id,
            source.version,
            topic="Work",
        )
        for i in range(4)
    ]
    recent = captured(hub, "recent-skip", "Thanks!")
    old = captured(hub, "old-skip", "Thanks again!")
    automatic = captured(hub, "automatic-skip", "An automated notice.")
    redacted = captured(hub, "redacted-skip", "Original evidence.")
    now = datetime.now(UTC)
    with closing(queue.open_db(hub)) as db:
        assert publish(hub, db, source, records).code == "landed"
        assert publish(hub, db, recent, [], skip_reason="A greeting.").code == "skipped"
        queue.settle(db, old.source_id, old.version, "skipped", "A greeting.", now=now - timedelta(days=8))
        queue.settle(db, automatic.source_id, automatic.version, "skipped", queue.AUTOMATED_NOTICE, now=now)
        assert publish(hub, db, redacted, [], skip_reason="No lasting fact.").code == "skipped"
    (hub.root / redacted.path).write_text("---\nredacted: true\n---\n[withheld]\n")
    log = judge(settings_path, "judge", "")
    configure(settings_path, "judge", bars="size = 4\n")
    rng = random.Random(0)
    monkeypatch.setattr(sample.random, "Random", lambda _seed: rng)

    assert call(settings_path, "sample") == 0
    taken = sample.load(hub)
    assert taken is not None
    assert [v.source_id for v in taken.verdicts] == [source.source_id] * 3 + [recent.source_id]
    assert sample.counts(taken)["skips_judged"] == 1
    assert all("Original evidence." not in prompt for prompt in prompts(log))


@pytest.mark.parametrize("file_on_reread", [True, False])
def test_weekly_judge_reopens_a_wrong_skip_and_leaves_a_right_skip_settled(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str], file_on_reread: bool
) -> None:
    wrong = captured(hub, "wrong-skip")
    right = captured(hub, "right-skip", "Thanks!")
    writer_log = model(
        settings_path,
        "reply = dict(outcome='skip', records=[], skip_reason='Nothing lasting.')",
        model_family="writer",
    )
    assert call(settings_path, "intake") == 0
    assert state(hub, wrong).state == state(hub, right).state == "skipped"
    log = judge(
        settings_path,
        "judge",
        "assert 'Did the source warrant at least one record' in prompt\n"
        "assert 'Skip reason: Nothing lasting.' in prompt\n"
        "reply = dict(supported='no', reason='The team agreed to proceed.') if 'wrong-skip' in prompt "
        "else dict(supported='yes', reason='')",
    )
    configure(settings_path, "judge")

    assert call(settings_path, "sample", "--dry-run") == 0
    assert json.loads(capsys.readouterr().out)["would_reopen"] == {
        f"{wrong.source_id}@{wrong.version}": ["sample skip: The team agreed to proceed."]
    }
    assert state(hub, wrong).state == "skipped"
    assert call(settings_path, "sample") == 0
    taken = sample.load(hub)
    assert taken is not None
    assert sample.counts(taken)["wrong_skips"] == 1
    assert taken.flags == {}
    assert all(not verdict.record and verdict.judge_family == "reviewer" for verdict in taken.verdicts)
    assert any("We agreed to proceed with the plan." in prompt for prompt in prompts(log))
    assert state(hub, right).state == "skipped"
    assert state(hub, wrong).doubts == ("sample skip: The team agreed to proceed.",)
    assert state(hub, wrong).state == "due"
    assert queue.source_at_path(hub, wrong.path, wrong.version) is None

    script = writer_log.with_name("model.py")
    response = (
        "reply = dict(outcome='records', records=[record()])"
        if file_on_reread
        else "reply = dict(outcome='skip', records=[], skip_reason='No lasting fact on reread.')"
    )
    script.write_text(
        script.read_text().replace(
            "reply = dict(outcome='skip', records=[], skip_reason='Nothing lasting.')",
            "assert 'sample skip: The team agreed to proceed.' in prompt\n" + response,
        )
    )
    assert call(settings_path, "intake") == 0
    assert state(hub, wrong).state == ("landed" if file_on_reread else "skipped")
    assert (queue.source_at_path(hub, wrong.path, wrong.version) is not None) == file_on_reread
    assert state(hub, right).state == "skipped"


def test_weekly_sample_leaves_a_skip_settled_if_its_file_changes_during_judgment(
    hub: Settings, settings_path: Path
) -> None:
    source = captured(hub, "changed-skip")
    with closing(queue.open_db(hub)) as db:
        assert publish(hub, db, source, [], skip_reason="No lasting fact.").code == "skipped"
    judge(
        settings_path,
        "judge",
        f"Path({str(hub.root / source.path)!r}).write_text('Replacement evidence.')\n"
        "reply = dict(supported='no', reason='The original contains a decision.')",
    )
    configure(settings_path, "judge")
    assert call(settings_path, "sample") == 0
    taken = sample.load(hub)
    assert taken is not None and sample.counts(taken)["wrong_skips"] == 1
    assert state(hub, source).state == "skipped"


def test_sample_sends_the_configured_brief_to_the_judge(hub: Settings, settings_path: Path) -> None:
    (record,) = filed(hub, "Travel plans")
    brief = settings_path.with_name("choir-judge.md")
    brief.write_text(
        "Judge a choir filing for {owner} and {agent}.\n\n{subjects}\n\nSource\n{text}\n", encoding="utf-8"
    )
    log = judge(settings_path, "judge", "")
    configure(settings_path, "judge", bars=f"prompt = {json.dumps(str(brief))}\n")
    assert call(settings_path, "sample") == 0
    (prompt,) = prompts(log)
    assert prompt.startswith(f"Judge a choir filing for {hub.owner.name} and {hub.owner.agent}.")
    assert hub.roots["scope-a"] in handles(prompt) and root(hub, "scope-a").uid not in prompt
    assert record.statement in prompt


def test_sample_sends_the_configured_skip_brief_to_the_judge(hub: Settings, settings_path: Path) -> None:
    source = captured(hub, "routine", "Thanks!")
    with closing(queue.open_db(hub)) as db:
        assert publish(hub, db, source, [], skip_reason="An acknowledgement.").code == "skipped"
    brief = settings_path.with_name("choir-skip-judge.md")
    brief.write_text("Review a skipped choir source for {owner}.\n\nSource\n{header}\n{text}\n", encoding="utf-8")
    log = judge(settings_path, "judge", "")
    configure(settings_path, "judge", bars=f"skip_prompt = {json.dumps(str(brief))}\n")

    assert call(settings_path, "sample", "--dry-run") == 0
    (prompt,) = prompts(log)
    assert prompt.startswith(f"Review a skipped choir source for {hub.owner.name}.")
    assert "Skip reason: An acknowledgement." in prompt
    assert "Thanks!" in prompt


def test_selection_sweeps_matching_history_and_keeps_weekly_state(
    hub: Settings, settings_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    (project,) = commit_subjects(hub, [("Planting", "project", "scope-a", ())])

    def land(name: str, family: str, day: int, subject: str = project.uid) -> Record:
        source = captured(hub, name.replace(" ", "-"), family=family)
        record = Record(
            subject, date(2026, 1, day), "decision", name, "We agreed to proceed", source.source_id, source.version
        )
        with closing(queue.open_db(hub)) as db:
            assert publish(hub, db, source, [record], writer_family="writer").code == "landed"
        return record

    with monkeypatch.context() as dates:
        old = (datetime.now().astimezone() - timedelta(days=20)).isoformat()
        dates.setenv("GIT_COMMITTER_DATE", old)
        first = land("First match", "session", 2)
        second = land("Second match", "session", 2)
        land("Wrong family", "chat", 2)
        filed(hub, "Wrong subject type", family="session")
        land("Too early", "session", 1)
        land("Too late", "session", 3)
    captured(hub, first.source_id, "The newer version changed the evidence.", family="session")
    recent = land("Recent filing", "session", 4)
    log = judge(settings_path, "judge", "")
    configure(settings_path, "judge", bars="size = 1\n")
    assert call(settings_path, "sample") == 0
    assert recent.statement in prompts(log)[0]
    weekly = (hub.state / sample.STATE).read_bytes()
    log.unlink()

    assert (
        call(
            settings_path,
            "sample",
            "--family",
            "session",
            "--subject-type",
            "project",
            "--since",
            "2026-01-02",
            "--until",
            "2026-01-02",
            "--stats",
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)["judged"] == 2
    assert {line for prompt in prompts(log) for line in prompt.splitlines() if line.startswith("Statement: ")} == {
        f"Statement: {first.statement}",
        f"Statement: {second.statement}",
    }
    assert (hub.state / sample.STATE).read_bytes() == weekly
    log.unlink()
    assert (
        call(
            settings_path,
            "sample",
            "--record",
            record_id(first),
            "--record",
            record_id(second),
            "--version",
            f"{first.source_id}@{first.version}",
            "--subject",
            project.uid,
        )
        == 0
    )
    (prompt,) = prompts(log)
    assert first.statement in prompt and second.statement not in prompt
    assert "We agreed to proceed with the plan." in prompt
    assert "The newer version changed the evidence." not in prompt


@pytest.mark.parametrize(
    "judgment",
    [
        "reply['supported'] = 'no'",
        "reply['overstated'] = True",
        "reply['scope'] = 'wrong'",
        "reply['place'] = uid('Planting')",
        "reply['should_be_sensitive'] = True",
    ],
)
def test_a_failing_verdict_reopens_the_cited_version_and_a_passing_one_does_not(
    hub: Settings, settings_path: Path, judgment: str
) -> None:
    commit_subjects(hub, [("Planting", "project", "scope-a", ())])
    (failed,) = filed(hub, "Disputed work")
    (passed,) = filed(hub, "Accepted work")
    judge(
        settings_path,
        "judge",
        f"if 'Disputed work' in prompt:\n    {judgment}\n"
        "    reply['reason'] = 'Check the first line.\\nIt changes the meaning.'",
    )
    configure(settings_path, "judge")
    assert call(settings_path, "sample") == 0
    with closing(queue.open_db(hub, readonly=True)) as db:
        opened = queue.get(db, failed.source_id, failed.version)
        kept = queue.get(db, passed.source_id, passed.version)
    assert opened is not None and opened.state == "due"
    assert opened.doubts == (f"sample {record_id(failed)}: Check the first line. It changes the meaning.",)
    assert kept is not None and kept.state == "landed" and kept.doubts == ()


def test_sample_merges_doubts_and_the_reread_keeps_other_records(hub: Settings, settings_path: Path) -> None:
    source = captured(hub, "release", "We agreed to proceed. Testing starts next week. The budget is approved.")
    subject = root(hub, "scope-a").uid
    first = Record(
        subject,
        date(2026, 1, 2),
        "decision",
        "Proceed.",
        "We agreed to proceed",
        source.source_id,
        source.version,
        topic="Release work",
    )
    second = replace(first, statement="Testing starts next week.", quote="Testing starts next week")
    kept = replace(first, statement="The budget is approved.", quote="The budget is approved", sensitive=True)
    with closing(queue.open_db(hub)) as db:
        assert publish(hub, db, source, [first, second, kept], writer_family="writer").code == "landed"
    prior = f"{record_id(first)} has a separate doubt"
    assert queue.reopen(hub, source.source_id, source.version, [prior])
    reason = f"The timing is uncertain. See {record_id(kept)} for context."
    judge(
        settings_path,
        "judge",
        "if 'Statement: Testing starts next week.' in prompt:\n"
        f"    reply.update(overstated=True, reason={reason!r})\n"
        "if 'Statement: The budget is approved.' in prompt:\n"
        "    assert 'Sensitive: yes' in prompt\n"
        "    reply['should_be_sensitive'] = True",
    )
    configure(settings_path, "judge")
    assert call(settings_path, "sample") == 0
    pending = state(hub, source)
    assert pending.state == "due" and pending.doubts == (prior, f"sample {record_id(second)}: {reason}")
    log = model(
        settings_path,
        "reply = dict(outcome='skip', records=[], skip_reason="
        f"'Withdraw {record_id(first)} and {record_id(second)} because the source is ambiguous.')",
    )
    assert call(settings_path, "intake") == 0
    (prompt,) = prompts(log)
    assert all(doubt in prompt for doubt in pending.doubts)
    assert read_records(hub, subject) == [kept]


@pytest.mark.parametrize("selectors", [(), ("--family", "session")])
def test_sample_dry_run_prints_doubts_without_writing(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str], selectors: tuple[str, ...]
) -> None:
    (record,) = filed(hub, "Disputed work", family="session")
    # A token shaped like a map handle in prose stays as written.
    reason = "The source only describes a plan for the G2 greenhouse."
    judge(settings_path, "judge", f"reply.update(overstated=True, reason={reason!r})", log_prompts=False)
    configure(settings_path, "judge")
    with closing(queue.open_db(hub)) as db, db:
        # A write-capable open would migrate this older database, even before applying doubts.
        db.execute("ALTER TABLE source_versions DROP COLUMN doubts")
    head, files = run_git(hub, "rev-parse", "HEAD"), snapshot(hub)
    state_before = state_snapshot(hub.state.iterdir())
    assert call(settings_path, "sample", *selectors, "--dry-run") == 0
    output = json.loads(capsys.readouterr().out)
    assert output["would_reopen"] == {f"{record.source_id}@{record.version}": [f"sample {record_id(record)}: {reason}"]}
    assert output["overstated"] == 1
    assert state_snapshot(hub.state.iterdir()) == state_before
    assert run_git(hub, "rev-parse", "HEAD") == head and snapshot(hub) == files


def test_sample_uses_the_writer_that_read_each_version_even_when_live_routes_change(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    first = captured(hub, "same-chat", "We agreed to proceed with the plan. First brief.", family="chat")
    model(
        settings_path,
        "reply = dict(outcome='records', records=[record(statement='First brief.')])",
        model_family="first",
    )
    assert call(settings_path, "intake") == 0
    second = captured(hub, first.source_id, "We agreed to proceed with the plan. Second brief.", family="chat")
    with settings_path.open("a") as stream:
        command = json.dumps([sys.executable, str(settings_path.parent / "model.py")])
        stream.write(f'\n[[librarian.writers]]\nprefixes = ["same-"]\ncommand = {command}\nmodel_family = "second"\n')
    script = settings_path.parent / "model.py"
    script.write_text(script.read_text().replace("First brief.", "Second brief."), encoding="utf-8")
    assert call(settings_path, "intake") == 0
    first_log = judge(settings_path, "first_judge", "reply['supported'] = 'no'")
    second_log = judge(settings_path, "second_judge", "")
    configure(settings_path, "second_judge", {"first": "first_judge"}, "unsupported = 0\n", model_family="second")
    with settings_path.open("a") as stream:
        stream.write('prefixes = ["same-"]\n')
    assert call(settings_path, "sample", "--stats") == 0
    counts = json.loads(capsys.readouterr().out)
    assert counts["judges"].keys() == {"first", "second"}
    assert not counts["writer_inferred"]
    assert "Statement: Second brief." in prompts(first_log)[0]
    assert "Statement: First brief." in prompts(second_log)[0]
    assert state(hub, first).state == "landed" and state(hub, second).state == "due"
    assert call(settings_path, "health") == 0
    _, finding = capsys.readouterr().out.splitlines()
    assert "records in the weekly sample are unsupported" in finding


def test_each_record_of_a_version_two_families_wrote_goes_to_the_other_familys_judge(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    source = captured(hub, "shared", "The plan is agreed. The date is set. The room is booked.")
    (example,) = file_records(hub, "Other work", writer_family="first")
    kept, doubted, added = (
        replace(example, statement=statement, quote=quote, source_id=source.source_id, version=source.version)
        for statement, quote in (
            ("Kept from the first reading.", "The plan is agreed"),
            ("Doubted.", "The date is set"),
            ("Added by the second reading.", "The room is booked"),
        )
    )
    with closing(queue.open_db(hub)) as db:
        assert publish(hub, db, source, [kept, doubted], writer_family="first").code == "landed"
        queue.reopen(hub, source.source_id, source.version, [f"sample {record_id(doubted)}: Not in the source."])
        again = queue.get(db, source.source_id, source.version)
        assert again is not None
        result = publish(hub, db, again, [kept, added], replaces={1: record_id(doubted)}, writer_family="second")
        assert result.code == "landed", result
    first_log = judge(settings_path, "first_judge", "")
    second_log = judge(settings_path, "second_judge", "")
    configure(settings_path, "second_judge", {"first": "first_judge"}, model_family="second")
    assert call(settings_path, "sample", "--stats") == 0
    counts = json.loads(capsys.readouterr().out)
    assert counts["judges"] == {"first": 1, "second": 2} and counts["failed"] == {}
    (to_first,) = prompts(first_log)
    assert added.statement in to_first
    assert any(kept.statement in prompt for prompt in prompts(second_log))


def test_sample_with_legacy_settings_uses_prefix_and_default_routes_for_inferred_writers(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (default,) = file_records(hub, "Default work")
    source = captured(hub, "prefix:routed")
    routed = replace(default, statement="Routed work", source_id=source.source_id, version=source.version)
    other = replace(routed, statement="More routed work")
    with closing(queue.open_db(hub)) as db:
        assert publish(hub, db, source, [routed, other]).code == "landed"
    default_log = judge(settings_path, "default", "")
    routed_log = judge(settings_path, "routed", "")
    configure(settings_path, "default", model_family="")
    with settings_path.open("a") as stream:
        for name in ("routed", "default"):
            command = json.dumps([sys.executable, str(settings_path.parent / f"{name}.py")])
            stream.write(f'[[sample.judges]]\nprefixes = ["prefix:"]\ncommand = {command}\nworkers = 2\n')
    assert call(settings_path, "sample") == 0
    assert capsys.readouterr().out == ""
    assert default.statement in prompts(default_log)[0]
    assert all(any(record.statement in prompt for prompt in prompts(routed_log)) for record in (routed, other))
    assert call(settings_path, "sample", "--stats") == 0
    counts = json.loads(capsys.readouterr().out)
    assert counts["writer_inferred"] == len({(record.source_id, record.version) for record in (default, routed, other)})
    assert counts["judged"] == counts["sampled"] and counts["failed"] == {}
    assert call(settings_path, "sample", "--dry-run") == 0
    assert "writer_inferred" not in json.loads(capsys.readouterr().out)


def test_sample_with_only_a_same_family_judge_leaves_the_filing_alone(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (record,) = filed(hub, "Disputed work")
    log = judge(settings_path, "judge", "reply['supported'] = 'no'")
    configure(settings_path, "judge", model_family="writer")
    assert call(settings_path, "sample", "--stats") == 0
    counts = json.loads(capsys.readouterr().out)
    assert counts["judges"] == {} and counts["failed"].keys() == {"no_judge"}
    assert not log.exists()
    with closing(queue.open_db(hub, readonly=True)) as db:
        source = queue.get(db, record.source_id, record.version)
    assert source is not None and source.state == "landed"


@pytest.mark.parametrize("odd", ["reply = dict(supported='maybe')", "reply['place'] = ['a', 'list']"])
def test_a_bad_reply_fails_only_its_record(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str], odd: str
) -> None:
    filed(hub, "Good work")
    filed(hub, "Odd work")
    judge(settings_path, "judge", f"if 'Odd work' in prompt:\n    {odd}")
    configure(settings_path, "judge")
    assert call(settings_path, "sample") == 0
    assert capsys.readouterr().out.strip() == "sample: 1 of 2 records not judged: bad_reply"
    assert call(settings_path, "health") == 0
    assert capsys.readouterr().out.partition("\n")[2] == ""


def test_a_topic_judged_another_subjects_work_is_asked_again_once_by_the_nightly_call(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    commit_subjects(hub, [("Planting", "project", "scope-a", ())])
    record = filed(hub, "Stray task")[0]
    judge(settings_path, "judge", "reply['place'] = uid('Planting')")
    configure(settings_path, "judge")
    assert call(settings_path, "sample", "--stats") == 0
    assert json.loads(capsys.readouterr().out)["misplaced"] == 1
    taken = sample.load(hub)
    key = f"{record.subject}:stray task"
    assert taken is not None and taken.flags.keys() == {key}
    flag = taken.flags[key]
    assert flag.judge_family == "reviewer" and flag.reason.startswith("proposes join into")
    log = model(
        settings_path,
        "reply = dict(decisions=[dict(topic=decide[0][0], outcome='wait')], reviews=[])",
        model_family="writer",
    )
    assert call(settings_path, "nightly") == 0
    first = prompts(log)[0]
    assert f"second reader: {flag.reason}" in first and record.statement in first
    assert call(settings_path, "nightly") == 0
    assert len(prompts(log)) == 1


def test_a_flag_the_night_did_not_decide_is_asked_again_and_a_decided_one_is_not(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    commit_subjects(hub, [("Planting", "project", "scope-a", ())])
    filed(hub, "First stray")
    filed(hub, "Second stray")
    judge(settings_path, "judge", "reply['place'] = uid('Planting')")
    configure(settings_path, "judge")
    assert call(settings_path, "sample") == 0
    log = model(
        settings_path,
        "reply = dict(decisions=[dict(topic=decide[0][0], outcome='wait')], reviews=[])",
        model_family="writer",
    )
    assert call(settings_path, "nightly") == 0
    asked = [line.split(" | ")[1] for line in prompts(log)[0].splitlines() if line.endswith("| DECIDE")]
    assert call(settings_path, "nightly") == 0
    again = [line.split(" | ")[1] for line in prompts(log)[1].splitlines() if line.endswith("| DECIDE")]
    assert sorted(asked) == ["First stray", "Second stray"] and again == [asked[1]]
    assert prompts(log)[1].count("second reader:") == 1


def test_nightly_confirms_weekly_subject_and_topic_flags_with_the_other_family(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    phase, delivery = commit_subjects(
        hub, [("Mulching", "project", "scope-a", ()), ("Planting", "project", "scope-a", ())]
    )
    source = captured(hub, "mulching")
    record = Record(
        phase.uid,
        date(2026, 1, 2),
        "decision",
        "Begin mulching.",
        "We agreed to proceed",
        source.source_id,
        source.version,
    )
    with closing(queue.open_db(hub)) as db:
        assert publish(hub, db, source, [record], writer_family="claude").code == "landed"
    (topic,) = filed(hub, "Stray task", writer_family="gpt")
    gpt_night = model(
        settings_path,
        "reply = dict(decisions=[dict(topic=n, outcome='join', subject_id=uid('Planting')) for n, _ in decide], "
        "reviews=[])",
        model_family="gpt",
    )
    meetings = judge(settings_path, "meetings", "raise SystemExit('meeting writer cannot review flags')")
    with settings_path.open("a") as stream:
        command = json.dumps([sys.executable, str(meetings.with_suffix(".py"))])
        stream.write(
            f'\n[[librarian.writers]]\nprefixes = ["meeting:"]\nmodel_family = "claude"\ncommand = {command}\n'
        )
    judge(settings_path, "gpt_judge", "reply.update(subject='part', of=uid('Planting'))")
    claude = judge(
        settings_path,
        "claude",
        "if 'Subjects marked REVIEW' in prompt:\n"
        "    reply = dict(decisions=[], reviews=[dict(subject='S1', outcome='fold', subject_id=uid('Planting'))])\n"
        "else:\n"
        "    reply['place'] = uid('Planting')",
    )
    configure(settings_path, "claude", {"gpt": "gpt_judge"}, model_family="claude")

    assert call(settings_path, "sample") == 0
    assert call(settings_path, "nightly", "--stats") == 0
    assert json.loads(capsys.readouterr().out) == {"calls": 2, "failed_calls": 0, "fold:folded": 1, "join:grown": 1}
    assert not meetings.exists()
    (gpt_prompt,) = prompts(gpt_night)
    _, claude_prompt = prompts(claude)
    assert "proposes join into" in gpt_prompt and topic.statement in gpt_prompt
    assert "proposes fold into" in claude_prompt and record.statement in claude_prompt
    assert "proposes fold into" not in gpt_prompt and "proposes join into" not in claude_prompt
    assert subjects(hub)[phase.uid].into == delivery.uid
    assert (taken := sample.load(hub)) is not None and not taken.flags


def test_nightly_leaves_a_known_flag_pending_when_the_other_family_cannot_answer(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    commit_subjects(hub, [("Planting", "project", "scope-a", ())])
    filed(hub, "Stray task", writer_family="claude")
    gpt_night = model(
        settings_path,
        "reply = dict(decisions=[dict(topic=n, outcome='wait') for n, _ in decide], reviews=[])",
        model_family="gpt",
    )
    settings = settings_path.read_text()
    alternate = settings_path.with_name("alternate.py")
    alternate.write_text("raise SystemExit('alternate unavailable')\n")
    judge(settings_path, "gpt_judge", "reply['place'] = uid('Planting')")
    configure(settings_path, "gpt_judge", model_family="gpt")
    assert call(settings_path, "sample") == 0

    for use_alternate in (False, True):
        if use_alternate:
            configured = settings_path.read_text()
            command = json.dumps([sys.executable, str(alternate)])
            settings_path.write_text(
                settings + '\n[[librarian.writers]]\nname = "alternate"\nmodel_family = "claude"\n'
                f'command = {command}\nfallback = "default"\n' + configured[len(settings) :]
            )
        assert call(settings_path, "nightly", "--stats") == 0
        stats = json.loads(capsys.readouterr().out)
        assert stats["calls"] == stats["failed_calls"] == 1
        assert ("alternate unavailable" if use_alternate else "gpt") in stats["first_failure"]
        assert not gpt_night.exists()
        assert (taken := sample.load(hub)) is not None and len(taken.flags) == 1


def test_an_overdue_sample_is_reported_once_and_its_old_counts_are_not(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    filed(hub, "Some work")
    judge(settings_path, "judge", "reply['supported'] = 'no'")
    configure(settings_path, "judge", bars="unsupported = 0\n")
    assert call(settings_path, "sample") == 0
    state = hub.state / "sample.json"
    value = json.loads(state.read_text())
    state.write_text(json.dumps({**value, "taken_at": "2026-01-01T00:00:00+00:00"}))
    assert call(settings_path, "health") == 0
    _, finding = capsys.readouterr().out.splitlines()
    assert "no weekly sample since 2026-01-01" in finding


def test_an_over_bar_sample_is_reported_on_one_health_run_and_a_new_sample_reports_again(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    filed(hub, "Some work")
    judge(settings_path, "judge", "reply['supported'] = 'no'")
    configure(settings_path, "judge", bars="unsupported = 0\n")
    assert call(settings_path, "sample") == 0
    state = hub.state / "sample.json"
    value = json.loads(state.read_text())
    # Health still reports a saved sample from before family-aware routing.
    for row in value["verdicts"]:
        row.pop("judge_family")
        row.pop("writer_inferred")
    two_days = (datetime.fromisoformat(value["taken_at"]) - timedelta(days=2)).isoformat()
    state.write_text(json.dumps({**value, "taken_at": two_days}))
    assert call(settings_path, "health") == 0
    assert "records in the weekly sample are unsupported" in capsys.readouterr().out
    assert call(settings_path, "health") == 0
    assert capsys.readouterr().out.partition("\n")[2] == ""
    assert call(settings_path, "sample") == 0
    assert call(settings_path, "health") == 0
    assert "records in the weekly sample are unsupported" in capsys.readouterr().out
