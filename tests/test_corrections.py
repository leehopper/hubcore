from __future__ import annotations

import json
import shutil
import sys
from contextlib import closing
from dataclasses import replace
from datetime import date, datetime
from pathlib import Path

import pytest
from test_hub import run_git
from test_librarian import call, captured, filed, model, prompts, root, state

from hubcore import queue
from hubcore.layout import header_fields
from hubcore.publish import publish
from hubcore.reader import timeline
from hubcore.records import Record, record_id, record_path
from hubcore.scope import commit_subjects
from hubcore.settings import Settings, load

WORDS = "The release moved to Friday."
UNCHANGED = "The test team will meet on Tuesday."


def records(hub: Settings) -> list[Record]:
    return timeline(hub, root(hub, "scope-a").uid, date.min, date.max)


def source_args(record: Record) -> tuple[str, ...]:
    return ("--source-id", record.source_id, "--version", record.version)


def apply(settings_path: Path, record: Record, words: str = WORDS) -> int:
    return call(settings_path, "correct", *source_args(record), "--reason", f"Corrects {record_id(record)}: {words}")


def corrected_source(
    hub: Settings, *, keys: tuple[str, ...] = (), sensitive: bool = False
) -> tuple[queue.Source, Record, Record]:
    source = captured(hub, "release-thread", f"We agreed to proceed with the plan.\n{UNCHANGED}\n", keys=keys)
    subject = root(hub, "scope-a").uid
    original = Record(
        subject,
        date(2026, 1, 2),
        "decision",
        "The release is set for Thursday.",
        "We agreed to proceed with the plan",
        source.source_id,
        source.version,
        sensitive,
        "Release work",
    )
    other = replace(original, kind="status", statement=UNCHANGED, quote=UNCHANGED, sensitive=False)
    with closing(queue.open_db(hub)) as db:
        assert publish(hub, db, source, [original, other]).code == "landed"
    return source, original, other


def reader(
    settings_path: Path,
    original: Record,
    *,
    correction: str = WORDS,
    reread: str | None = None,
    replacement: str | None = None,
) -> Path:
    target = record_id(original)
    if reread is None:
        reread = (
            f"reply = dict(outcome='skip', records=[], skip_reason='Withdraw {target} because the owner corrected it.')"
        )
    if replacement is not None:
        reread = (
            "reply = dict(outcome='records', records=["
            f"record(replaces={target!r}, statement={replacement!r}, quote={original.quote!r})])"
        )
    return model(
        settings_path,
        f"""
if 'Records being corrected (context for placement only)' in prompt:
    reply = dict(outcome='records', records=[record(statement={correction!r}, quote={correction!r})])
elif 'Corrected records' in prompt:
    {reread}
else:
    reply = dict(outcome='records', records=[])
""",
    )


def test_correction_and_reread_share_a_blocked_writers_fallback(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    source, original, other = corrected_source(hub)
    log = reader(settings_path, original)
    script = log.with_name("model.py")
    command = json.dumps([sys.executable, str(script)])
    missing = json.dumps([str(settings_path.parent / "absent-writer")])
    settings_path.write_text(
        settings_path.read_text().replace(f"command = {command}", f"command = {missing}")
        + '\nmodel_family = "primary-family"\nfallback = "alternate"\n'
        + f'[[librarian.writers]]\nname = "alternate"\ncommand = {command}\nmodel_family = "backup-family"\n',
        encoding="utf-8",
    )
    assert apply(settings_path, original) == 0
    assert json.loads(capsys.readouterr().out)["correction"]["source_id"]
    assert state(hub, source).state == "landed"
    assert {record.statement for record in records(hub)} == {WORDS, other.statement}


def test_correct_files_owner_words_and_replaces_only_the_target(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    source, original, other = corrected_source(hub, keys=("channel:release",), sensitive=True)
    (old_line,) = [
        line for line in record_path(hub, other).read_bytes().splitlines(keepends=True) if UNCHANGED.encode() in line
    ]
    log = reader(settings_path, original, replacement="We agreed to proceed with the release plan.")
    assert apply(settings_path, original) == 0
    output = json.loads(capsys.readouterr().out)
    (corrected,) = [record for record in records(hub) if record.source_id == output["correction"]["source_id"]]
    (replacement,) = [record for record in records(hub) if record.source_id == source.source_id and record != other]
    assert output["correction"]["records"] == [record_id(corrected)]
    assert output["replaced"] == {record_id(original): [record_id(replacement)]}
    assert output["withdrawn"] == []
    assert original not in records(hub)
    assert old_line in record_path(hub, other).read_bytes().splitlines(keepends=True)
    assert corrected.day == datetime.now(hub.timezone).date() and corrected.quote == WORDS and corrected.sensitive
    with closing(queue.open_db(hub)) as db:
        owner_source = queue.get(db, corrected.source_id, corrected.version)
    assert owner_source is not None and owner_source.scope == source.scope and owner_source.keys == source.keys
    (path,) = (hub.root / "raw/corrections").glob("*.md")
    assert path == hub.root / owner_source.path
    content = path.read_text()
    assert content.split("---\n", 2)[2].strip() == WORDS
    header = header_fields(content)
    assert (header["corrects"], header["version"], header["records"], header["day"]) == (
        source.source_id,
        source.version,
        record_id(original),
        corrected.day.isoformat(),
    )
    assert original.statement not in content
    assert any(original.statement in prompt and WORDS in prompt for prompt in prompts(log))
    assert call(settings_path, "recheck", "--dry-run") == 0
    assert json.loads(capsys.readouterr().out)["would_reopen"] == {}


def test_correct_retries_a_withdrawal_without_a_record_id(hub: Settings, settings_path: Path) -> None:
    _, original, kept = corrected_source(hub)
    statement = "The release plan was agreed."
    reader(
        settings_path,
        original,
        reread=(
            "reply = dict(outcome='skip', records=[], skip_reason='Nothing new in this passage.') "
            "if 'Your last reply was rejected' not in prompt else "
            f"dict(outcome='records', records=[record(replaces={record_id(original)!r}, statement={statement!r})])"
        ),
    )

    assert apply(settings_path, original) == 0
    assert original not in records(hub)
    assert kept in records(hub) and replace(original, statement=statement) in records(hub)


def test_correct_files_an_explicit_replacement_matching_another_subjects_record(
    hub: Settings, settings_path: Path
) -> None:
    launch, testing = commit_subjects(
        hub, [("Release track", "project", "scope-a", ()), ("Testing track", "project", "scope-a", ())]
    )
    first = "Release validation is still planned."
    both = "Both tracks will validate the release."
    source = captured(hub, "validation", f"{first}\n{both}\n")
    original = Record(
        launch.uid, date(2026, 1, 2), "decision", "Validation is canceled.", first, source.source_id, source.version
    )
    kept = replace(original, subject=testing.uid, statement="Validation is planned.", quote=both)
    with closing(queue.open_db(hub)) as db:
        assert publish(hub, db, source, [original, kept]).code == "landed"
    words = "Both tracks are still validating the release."
    reader(
        settings_path,
        original,
        correction=words,
        reread=(
            "reply = dict(outcome='records', records=[record(subject=uid('Release track'), topic='', "
            f"replaces={record_id(original)!r}, statement={kept.statement!r}, quote={both!r})])"
        ),
    )

    assert apply(settings_path, original, words) == 0
    assert timeline(hub, launch.uid, date.min, date.max) == [replace(kept, subject=launch.uid)]
    assert timeline(hub, testing.uid, date.min, date.max) == [kept]


@pytest.mark.parametrize("recover", [False, True])
def test_reopened_source_gets_the_correction_even_after_queue_loss(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str], recover: bool
) -> None:
    source, original, other = corrected_source(hub, keys=("channel:release",))
    log = reader(settings_path, original)
    assert apply(settings_path, original) == 0
    output = json.loads(capsys.readouterr().out)
    if recover:
        (hub.state / "queue.sqlite").unlink()
        assert call(settings_path, "requeue") == 0
        (record,) = [record for record in records(hub) if record.source_id == output["correction"]["source_id"]]
        with closing(queue.open_db(hub)) as db:
            restored = queue.get(db, record.source_id, record.version)
        assert restored is not None and restored.scope == source.scope and restored.keys == source.keys
    doubt = f"sample {record_id(other)}: Check the date against the captured evidence."
    assert call(settings_path, "reopen", *source_args(other), "--reason", doubt) == 0
    script = log.with_name("model.py")
    script.write_text(
        script.read_text().replace(
            "reply = dict(outcome='records', records=[])",
            f"reply = dict(outcome='records', records=[record(kind='status', replaces={record_id(other)!r}, "
            f"statement={UNCHANGED!r}, quote={UNCHANGED!r})])",
        )
    )
    assert call(settings_path, "intake") == 0
    assert WORDS in prompts(log)[-1]
    assert any(record == other for record in records(hub))


def test_requeue_can_reopen_an_original_whose_last_record_was_withdrawn(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (original,) = filed(hub, "Release work")
    log = reader(settings_path, original)
    assert apply(settings_path, original) == 0
    assert json.loads(capsys.readouterr().out)["withdrawn"] == [record_id(original)]
    (hub.state / "queue.sqlite").unlink()
    assert call(settings_path, "requeue") == 0
    assert call(settings_path, "reopen", *source_args(original), "--reason", "quote_missing") == 0
    assert call(settings_path, "intake") == 0
    assert original.quote in prompts(log)[-1] and WORDS in prompts(log)[-1]


@pytest.mark.parametrize("recapture", [False, True])
def test_reading_new_source_bytes_can_file_the_same_statement(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str], recapture: bool
) -> None:
    source, original, other = corrected_source(hub)
    log = reader(settings_path, original)
    assert apply(settings_path, original) == 0
    capsys.readouterr()
    text = "The test team will meet on Wednesday."
    new = captured(hub, source.source_id, text)
    if recapture:
        with closing(queue.open_db(hub)) as db:
            assert queue.enqueue(db, replace(new, recapture=True))
    operation = f", replaces={record_id(other)!r}" if recapture else ""
    script = log.with_name("model.py")
    script.write_text(
        script.read_text().replace(
            "reply = dict(outcome='records', records=[])",
            "reply = dict(outcome='records', records=["
            f"record(statement={original.statement!r}, quote={text!r}{operation})])",
        )
    )
    assert call(settings_path, "intake") == 0
    reread = prompts(log)[-1]
    assert text in reread and WORDS in reread
    (latest,) = [record for record in records(hub) if record.version == new.version]
    assert latest.statement == original.statement and record_id(latest) != record_id(original)


@pytest.mark.parametrize("changed_kind", [False, True])
def test_reread_refuses_the_corrected_id_and_leaves_the_original_for_repair(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str], changed_kind: bool
) -> None:
    source, original, _ = corrected_source(hub)
    confirm = (
        f"reply = dict(outcome='records', records=[record(statement={original.statement!r}, "
        f"replaces={record_id(original)!r}, kind={'status' if changed_kind else original.kind!r})])"
    )
    failed_read = (
        f"sys.path.insert(0, {str(Path(queue.__file__).resolve().parents[1])!r}); "
        "from hubcore import queue; from hubcore.settings import load; "
        f"db = queue.open_db(load(Path({str(settings_path)!r})), readonly=True); "
        f"assert queue.get(db, {source.source_id!r}, {source.version!r}).state == 'due'; "
        "raise SystemExit('original read failed')"
    )
    log = reader(settings_path, original, reread=confirm if changed_kind else failed_read)
    assert apply(settings_path, original) == 1
    (filed_correction,) = [record for record in records(hub) if record.source_id != source.source_id]
    reason = "owner_correction_unchanged" if changed_kind else "call_failed: original read failed"
    assert capsys.readouterr().out == (
        f"{reason} (correction {filed_correction.source_id} filed, {source.source_id} still due)\n"
    )
    assert original in records(hub)
    pending = state(hub, source)
    assert pending.state == ("retrying" if changed_kind else "due")
    script = log.with_name("model.py")
    if not changed_kind:
        script.write_text(script.read_text().replace(failed_read, confirm))
        assert call(settings_path, "intake", "--stats") == 0
        assert json.loads(capsys.readouterr().out)["refused"]
        pending = state(hub, source)
        assert pending.state == "retrying" and pending.reason == "owner_correction_unchanged"
        assert call(settings_path, "intake") == 0
        assert capsys.readouterr().out == ""
        assert state(hub, source).state == "attention"
        assert call(settings_path, "health") == 0
        assert "source versions need attention" in capsys.readouterr().out
    assert any("Your last reply was rejected" in prompt and WORDS in prompt for prompt in prompts(log))
    assert original in records(hub)
    script.write_text(
        script.read_text().replace(
            confirm,
            "reply = dict(outcome='skip', records=[], "
            f"skip_reason='Withdraw {record_id(original)}. The owner corrected it.')",
        )
    )
    assert apply(settings_path, original) == 0
    output = json.loads(capsys.readouterr().out)
    assert output["correction"]["source_id"] == filed_correction.source_id
    assert state(hub, source).state == "landed"
    assert original not in records(hub) and filed_correction in records(hub)


def test_omitting_a_named_record_without_explaining_gets_a_retry(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    source, original, _ = corrected_source(hub)
    log = reader(settings_path, original, reread="reply = dict(outcome='records', records=[])")
    assert apply(settings_path, original) == 1
    assert capsys.readouterr().out.startswith("owner_correction_unchanged ")
    assert state(hub, source).reason == "owner_correction_unchanged"
    assert "Your last reply was rejected" in prompts(log)[-1]


@pytest.mark.parametrize("reason", ["quote_missing", "scope_mismatch", "secret_refused", "write_failed"])
def test_refused_correction_leaves_git_queue_and_records_unchanged(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str], reason: str
) -> None:
    source, original, _ = corrected_source(hub)
    words = WORDS
    quote, subject = WORDS, original.subject
    if reason == "quote_missing":
        quote = original.quote
    if reason == "scope_mismatch":
        subject = root(hub, "scope-b").uid
    if reason == "secret_refused":
        if shutil.which("gitleaks") is None:
            pytest.skip("requires the capture secret scanner")
        (hub.root / ".gitleaks.toml").write_text(
            "[[rules]]\nid = \"test-refusal\"\nregex = 'fixture-sensitive-words'\n"
        )
        words = "This includes fixture-sensitive-words."
    if reason == "write_failed":
        hook = hub.root / ".git/hooks/pre-commit"
        hook.write_text("#!/bin/sh\nexit 1\n")
        hook.chmod(0o755)
    model(settings_path, f"reply = dict(outcome='records', records=[record(subject={subject!r}, quote={quote!r})])")
    before = (
        (hub.state / "queue.sqlite").read_bytes(),
        record_path(hub, original).read_bytes(),
        run_git(hub, "rev-parse", "HEAD"),
    )
    assert apply(settings_path, original, words) == 1
    assert capsys.readouterr().out == f"{reason}\n"
    assert (
        (hub.state / "queue.sqlite").read_bytes(),
        record_path(hub, original).read_bytes(),
        run_git(hub, "rev-parse", "HEAD"),
    ) == before
    assert not (hub.root / "raw/corrections").exists()
    assert state(hub, source).state == "landed"


def test_owner_can_correct_a_correction_record(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _, original, _ = corrected_source(hub)
    log = reader(settings_path, original)
    assert apply(settings_path, original) == 0
    first = json.loads(capsys.readouterr().out)["correction"]
    (first_record,) = [record for record in records(hub) if record.source_id == first["source_id"]]
    old_path = hub.root / "raw/corrections" / f"{first_record.version}.md"
    immutable = old_path.read_bytes()
    words = "The release moved to Monday."
    script = log.with_name("model.py")
    script.write_text(script.read_text().replace(WORDS, words).replace(record_id(original), record_id(first_record)))
    assert apply(settings_path, first_record, words) == 0
    second = json.loads(capsys.readouterr().out)
    assert second["withdrawn"] == [record_id(first_record)]
    (new,) = [record for record in records(hub) if record.source_id == second["correction"]["source_id"]]
    assert first_record not in records(hub) and new.quote == words
    assert old_path.read_bytes() == immutable
    path = old_path.with_name(f"{new.version}.md")
    assert header_fields(path.read_text())["corrects"] == first_record.source_id


def test_bad_target_is_refused_before_filing(hub: Settings, settings_path: Path) -> None:
    (original,) = filed(hub, "Release work")
    assert (
        call(
            settings_path,
            "correct",
            *source_args(original),
            "--reason",
            f"Corrects {record_id(original)}, r-000000000000: {WORDS}",
        )
        == 2
    )
    assert not (hub.root / "raw/corrections").exists()


def test_correct_uses_shared_scope_for_recovered_shared_root(
    settings_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    settings_path.write_text(settings_path.read_text().replace('names = ["scope-a", "scope-b"]', "names = []"))
    assert call(settings_path, "init") == 0
    hub = load(settings_path)
    (original,) = filed(hub, "Release work", scope="shared")
    (hub.state / "queue.sqlite").unlink()
    assert call(settings_path, "requeue") == 0
    model(
        settings_path,
        f"""
if 'Records being corrected (context for placement only)' in prompt:
    row = dict(subject=uid('The organization'), date='2026-01-02', kind='decision',
               topic='Release work', statement={WORDS!r}, quote={WORDS!r})
    reply = dict(outcome='records', records=[row])
else:
    reply = dict(outcome='skip', records=[], skip_reason='Withdraw {record_id(original)} after the correction.')
""",
    )
    capsys.readouterr()
    assert apply(settings_path, original) == 0
    output = json.loads(capsys.readouterr().out)
    (owner_record,) = timeline(hub, original.subject, date.min, date.max)
    assert owner_record.source_id == output["correction"]["source_id"]
    with closing(queue.open_db(hub)) as db:
        source = queue.get(db, owner_record.source_id, owner_record.version)
    assert source is not None and source.scope == "shared"


def test_reread_of_owner_source_keeps_its_day_and_sensitivity(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _, original, _ = corrected_source(hub, sensitive=True)
    log = reader(settings_path, original)
    assert apply(settings_path, original) == 0
    owner_id = json.loads(capsys.readouterr().out)["correction"]["source_id"]
    (owner_record,) = [record for record in records(hub) if record.source_id == owner_id]
    statement = "The owner moved the release to Friday."
    script = log.with_name("model.py")
    script.write_text(
        script.read_text().replace(
            "reply = dict(outcome='records', records=[])",
            f"reply = dict(outcome='records', records=[record(statement={statement!r}, quote={WORDS!r}, "
            f"date='2020-01-02', sensitive=False, replaces={record_id(owner_record)!r})])",
        )
    )
    assert (
        call(
            settings_path,
            "reopen",
            *source_args(owner_record),
            "--reason",
            f"sample {record_id(owner_record)}: Clarify who moved the date.",
        )
        == 0
    )
    assert call(settings_path, "intake") == 0
    (updated,) = [record for record in records(hub) if record.source_id == owner_id]
    assert updated.statement == statement and updated.day == owner_record.day and updated.sensitive


def test_short_correction_is_an_argument_error(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (original,) = filed(hub, "Release work")
    assert apply(settings_path, original, "Friday, actually") == 2
    assert capsys.readouterr().out == "correct: give the correction as a full sentence of the owner's words\n"
    assert not (hub.root / "raw/corrections").exists()
