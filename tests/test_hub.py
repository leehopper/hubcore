from __future__ import annotations

import base64
import fcntl
import json
import subprocess
from collections.abc import Iterable
from contextlib import closing
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest

from hubcore import health, queue, versions
from hubcore.activity import latest_day, quiet, refresh_map
from hubcore.cli import main
from hubcore.layout import new_subject_id, scopes, subjects
from hubcore.publish import HistoryBatch, PublishResult, Refusal, normalize_quote, publish
from hubcore.reader import timeline
from hubcore.records import Record, record_id, record_path, render
from hubcore.scope import Key, Settled, add_subject_aliases, commit_subjects, settle
from hubcore.settings import Settings, load
from hubcore.topics import ACTIVE, REUSE, Growth, fold, grow, open_topics
from hubhost import extractor, mail

# SQLite may initialize journal sidecars while reading a WAL database.
SQLITE_SIDECAR_SUFFIXES = ("-wal", "-shm")


def run_git(settings: Settings, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(settings.root), *args], check=True, text=True, capture_output=True
    ).stdout.strip()


def commit_path(settings: Settings, path: Path) -> None:
    """Commit one path's change, as an instance's capture step commits what it writes."""
    relative = str(path.relative_to(settings.root))
    identity = ["-c", "user.name=test", "-c", "user.email=test@example.invalid"]
    run_git(settings, "add", "--", relative)
    run_git(settings, *identity, "commit", "-q", "--allow-empty", "-m", "capture", "--", relative)


def call(settings_path: Path, *args: str) -> int:
    return main(["--settings", str(settings_path), *args])


def add_subject(
    settings: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str], scope: str = "shared"
) -> str:
    assert call(settings_path, "subject", "add", "--title", "A subject", "--type", "project", "--scope", scope) == 0
    uid = capsys.readouterr().out.strip()
    assert subjects(settings)[uid].title == "A subject"
    return uid


def captured(
    settings: Settings, text: str, *, scope: str = "scope-a", now: datetime | None = None, keys: tuple[str, ...] = ()
) -> queue.Source:
    path = settings.root / settings.layout.sources / "capture.txt"
    path.write_text(text, encoding="utf-8")
    commit_path(settings, path)
    source = queue.Source(
        "capture",
        queue.file_version(path),
        "text",
        str(path.relative_to(settings.root)),
        scope,
        now or datetime.now(UTC),
        keys=keys,
    )
    with closing(queue.open_db(settings)) as db:
        assert queue.enqueue(db, source)
    return source


def record(uid: str, source: queue.Source, quote: str = "We agreed to proceed", statement: str = "Proceed.") -> Record:
    return Record(uid, date(2026, 1, 2), "decision", statement, quote, source.source_id, source.version)


def root_of(settings: Settings, scope: str) -> str:
    (uid,) = (s.uid for s in subjects(settings).values() if s.type == "root" and s.scope == scope)
    return uid


def snapshot(settings: Settings) -> dict[str, bytes]:
    return {
        str(path.relative_to(settings.root)): path.read_bytes()
        for path in settings.root.rglob("*")
        if path.is_file() and ".git" not in path.relative_to(settings.root).parts
    }


def state_snapshot(paths: Iterable[Path]) -> dict[str, bytes]:
    return {path.name: path.read_bytes() for path in paths if not path.name.endswith(SQLITE_SIDECAR_SUFFIXES)}


def test_init_is_healthy_and_repeatable(settings_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert call(settings_path, "init") == 0
    settings = load(settings_path)
    before = snapshot(settings)
    head = run_git(settings, "rev-parse", "HEAD")
    assert call(settings_path, "health") == 0
    assert capsys.readouterr().out == ""
    assert call(settings_path, "init") == 0
    assert snapshot(settings) == before
    assert run_git(settings, "rev-parse", "HEAD") == head
    assert (settings.root / "originals").is_dir()
    assert run_git(settings, "check-ignore", "originals/file") == "originals/file"
    assert (settings.state / "queue.sqlite").is_file()


def test_health_reports_the_imported_core_checkout(
    hub: Settings,
    settings_path: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    core = replace(hub, root=tmp_path / "core")
    core.root.mkdir()
    run_git(core, "init", "-q")
    module = core.root / "src" / "hubcore" / "health.py"
    module.parent.mkdir(parents=True)
    module.touch()
    monkeypatch.setattr(health, "__file__", str(module))
    monkeypatch.chdir(hub.root)

    assert health.revision() == "unknown"

    commit_path(core, module)
    revision = run_git(core, "rev-parse", "--short", "HEAD")
    assert health.revision() == f"{revision}"

    module.with_name("new.py").touch()
    assert health.revision() == f"{revision} dirty"


def test_health_reports_the_installed_core_version(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    installed = hub.root / "originals" / "site-packages"
    module = installed / "hubcore" / "health.py"
    module.parent.mkdir(parents=True)
    module.touch()
    metadata = installed / "hubcore-1.2.3.dist-info"
    metadata.mkdir()
    (metadata / "METADATA").write_text("Name: hubcore\nVersion: 1.2.3\n", encoding="utf-8")
    monkeypatch.syspath_prepend(str(installed))
    monkeypatch.setattr(health, "__file__", str(module))

    assert health.revision() == "1.2.3"


def test_health_reports_the_installed_core_commit(hub: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    installed = hub.root / "originals" / "site-packages"
    module = installed / "hubcore" / "health.py"
    module.parent.mkdir(parents=True)
    module.touch()
    metadata = installed / "hubcore-1.2.3.dist-info"
    metadata.mkdir()
    (metadata / "METADATA").write_text("Name: hubcore\nVersion: 1.2.3\n", encoding="utf-8")
    (metadata / "direct_url.json").write_text(
        json.dumps(
            {
                "url": "https://example.invalid/hubcore.git",
                "vcs_info": {"vcs": "git", "commit_id": "1234567890abcdef1234567890abcdef12345678"},
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.syspath_prepend(str(installed))
    monkeypatch.setattr(health, "__file__", str(module))

    assert health.revision() == "1234567"


@pytest.mark.parametrize("outcome", ["landed", "skipped"])
def test_reopen_resets_a_settled_unfiled_version_to_a_first_read(hub: Settings, outcome: str) -> None:
    source = captured(hub, "We agreed to proceed with the plan.")
    now = datetime.now(UTC)
    with closing(queue.open_db(hub)) as db:
        queue.settle(db, source.source_id, source.version, "retrying", "bad_reply", now=now)
        queue.settle(db, source.source_id, source.version, outcome, "finished", now=now)
        assert queue.reopen(hub, source.source_id, source.version, ["person_not_named", "quote_missing"])
        (due,) = queue.due(db, -1)
        assert due == source
        with pytest.raises(ValueError, match="name the record id"):
            queue.reopen(hub, source.source_id, source.version, ["Different doubt"])
        queue.settle(db, source.source_id, source.version, "retrying", "bad_reply", now=now)
        (retrying,) = queue.due(db, -1)
        assert retrying.doubts == due.doubts and retrying.attempts == 1
        later = replace(source, version="0" * 16, seen_at=now + timedelta(seconds=1))
        assert versions.read_before(hub, db, later) is None
        queue.settle(db, source.source_id, source.version, "skipped", "nothing to keep", now=now)
        settled = queue.get(db, source.source_id, source.version)
        assert settled is not None and settled.doubts == ()


def test_reopen_attention_resets_attempts_and_keeps_existing_doubts(hub: Settings, settings_path: Path) -> None:
    (subject,) = commit_subjects(hub, [("Release", "project", "scope-a", ())])
    source = captured(hub, "We agreed to proceed with the plan.")
    key = (source.source_id, source.version)
    now = datetime.now(UTC)
    with closing(queue.open_db(hub)) as db:
        assert publish(hub, db, source, [record(subject.uid, source)]).code == "landed"
        assert queue.reopen(hub, *key, ["quote_missing"])
        queue.settle(db, *key, "retrying", "call_timeout", now=now)
        queue.settle(db, *key, "attention", "call_timeout", now=now)
        assert not queue.due(db, -1)
        assert (
            call(
                settings_path,
                "reopen",
                "--source-id",
                key[0],
                "--version",
                key[1],
                "--reason",
                "quote_missing",
                "--reason",
                "person_not_named",
            )
            == 0
        )
        (due,) = queue.due(db, -1)
        assert due.state == "due" and due.reason == ""
        assert due.attempts == 0 and due.settled_at is None
        assert due.doubts == ("quote_missing", "person_not_named")
        assert queue.counts(db)["attention"] == 0 and due.reread_was_read


def test_reopen_requires_each_reason_to_name_a_check_or_a_record_of_that_version(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    uid = add_subject(hub, settings_path, capsys)
    first = captured(hub, "We agreed to proceed with the plan.")
    old = record(uid, first)
    with closing(queue.open_db(hub)) as db:
        assert publish(hub, db, first, [old]).code == "landed"
    second = captured(hub, "We agreed to proceed next week.")
    current = record(uid, second, statement="Proceed next week.")
    key = (second.source_id, second.version)
    with closing(queue.open_db(hub)) as db:
        assert publish(hub, db, second, [current]).code == "landed"
        before = queue.get(db, *key)
        with pytest.raises(ValueError, match="name the record id"):
            queue.reopen(hub, *key, ["quote_missing", "Check the speaker."])
        assert (
            call(
                settings_path,
                "reopen",
                "--source-id",
                key[0],
                "--version",
                key[1],
                "--reason",
                f"Check the speaker in {record_id(old)}.",
            )
            == 2
        )
        assert "name the record id" in capsys.readouterr().out
        assert queue.get(db, *key) == before
        reason = f"Check the speaker in {record_id(current)}."
        assert queue.reopen(hub, *key, [reason, "unparseable_record"])
        (due,) = queue.due(db, -1)
        assert due.doubts == (reason, "unparseable_record")


def test_command_line_publishes_and_is_idempotent(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    uid = add_subject(hub, settings_path, capsys)
    path = hub.root / hub.layout.sources / "capture.txt"
    path.write_text("We agreed to proceed with the plan.", encoding="utf-8")
    commit_path(hub, path)
    version = queue.file_version(path)
    enqueue = (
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
    assert call(settings_path, *enqueue) == 0
    assert call(settings_path, *enqueue) == 0
    payload = settings_path.parent / "records.json"
    payload.write_text(
        json.dumps(
            [
                {
                    "subject": uid,
                    "day": "2026-01-02",
                    "kind": "decision",
                    "statement": "Proceed.",
                    "quote": "We agreed to proceed",
                }
            ]
        ),
        encoding="utf-8",
    )
    command = ("publish", "--source-id", "capture", "--version", version, "--records", str(payload))
    assert call(settings_path, *command) == 0
    target = hub.root / hub.layout.records / uid / "2026" / "01-02.md"
    content = target.read_text(encoding="utf-8")
    assert "[decision] Proceed." in content
    assert f"(capture@{version})" in content
    assert run_git(hub, "branch", "--show-current") == hub.branch
    assert run_git(hub, "log", "-1", "--format=%s") == f"records: capture@{version} (1)"
    assert run_git(hub, "log", "-1", "--format=%an <%ae>") == "example <example@hub.invalid>"
    head = run_git(hub, "rev-parse", "HEAD")
    assert call(settings_path, *command) == 0
    assert target.read_text(encoding="utf-8") == content
    assert run_git(hub, "rev-parse", "HEAD") == head
    with closing(queue.open_db(hub)) as db:
        source = queue.get(db, "capture", version)
        assert source is not None and source.state == "landed"
        assert queue.due(db, 10) == []
    assert call(settings_path, "health") == 0
    assert capsys.readouterr().out.partition("\n")[2] == ""
    assert call(settings_path, "status") == 0
    assert json.loads(capsys.readouterr().out)["landed"] == 1


@pytest.mark.parametrize("code", ["quote_missing", "unknown_subject", "scope_mismatch"])
def test_refusals_are_atomic_and_eventually_need_attention(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str], code: str
) -> None:
    uid = add_subject(hub, settings_path, capsys, "scope-b" if code == "scope_mismatch" else "shared")
    shared = add_subject(hub, settings_path, capsys)
    source = captured(hub, "We agreed to proceed with the plan.")
    valid = record(shared, source, statement="A valid record.")
    invalid = record(
        new_subject_id() if code == "unknown_subject" else uid,
        source,
        quote="This was never said" if code == "quote_missing" else "We agreed to proceed",
    )
    before, head = snapshot(hub), run_git(hub, "rev-parse", "HEAD")
    with closing(queue.open_db(hub)) as db:
        result = publish(hub, db, source, [valid, invalid])
        assert result.code == "refused"
        assert [(refusal.position, refusal.code) for refusal in result.refusals] == [(2, code)]
        pending = queue.get(db, source.source_id, source.version)
        assert pending is not None and pending.state == "retrying"
        assert pending.attempts == 1
        assert queue.due(db, 10) == [pending]
        for _ in range(hub.queue.max_attempts - 1):
            assert publish(hub, db, source, [valid, invalid]).code == "refused"
        settled = queue.get(db, source.source_id, source.version)
        assert settled is not None and settled.state == "attention"
        assert code in settled.reason
    assert snapshot(hub) == before
    assert run_git(hub, "rev-parse", "HEAD") == head
    assert call(settings_path, "health") == 0
    assert capsys.readouterr().out.partition("\n")[2] == "hub example: 1 source versions need attention (capture)\n"


def test_quote_normalization_preserves_continuous_spans(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    uid = add_subject(hub, settings_path, capsys)
    source = captured(
        hub,
        "> WE **agreed** to\n> proceed with \u201cthe plan\u201d\u00a0\u2014 today.\nA gap.\nOther passage ends here.",
    )
    valid = record(uid, source, 'we agreed to proceed with "the plan" - today.')
    joined = record(uid, source, "we agreed to proceed Other passage ends here", "A different statement.")
    with closing(queue.open_db(hub)) as db:
        result = publish(hub, db, source, [joined])
        assert [refusal.code for refusal in result.refusals] == ["quote_missing"]
        assert publish(hub, db, source, [valid]).code == "landed"
    assert record_path(hub, valid).read_text(encoding="utf-8") == render(valid) + "\n"


def test_publish_saves_missing_quote_previews_until_success(hub: Settings) -> None:
    (subject,) = commit_subjects(hub, [("A subject", "project", "shared", ())])
    source = captured(hub, "We agreed to proceed with the plan.")
    invalid = record(subject.uid, source, "  This was\r\n\tnever said " + "x" * 120)
    another = record(subject.uid, source, "Another missing quote")
    query = "SELECT reason, refused_quotes FROM source_versions WHERE source_id = ? AND version = ?"
    key = (source.source_id, source.version)
    with closing(queue.open_db(hub)) as db, closing(queue.open_db(hub, readonly=True)) as reader:
        result = publish(hub, db, source, [invalid, another])
        assert result.code == "refused"
        assert [(refusal.position, refusal.code) for refusal in result.refusals] == [
            (1, "quote_missing"),
            (2, "quote_missing"),
        ]
        reason, previews = reader.execute(query, key).fetchone()
        assert reason == "quote_missing"
        assert json.loads(previews) == ["This was never said " + "x" * 99 + "…", another.quote]

        assert publish(hub, db, source, [record(subject.uid, source)]).code == "landed"
        assert tuple(reader.execute(query, key).fetchone()) == ("", "[]")


def test_timeout_settlement_preserves_missing_quote_preview(hub: Settings) -> None:
    (subject,) = commit_subjects(hub, [("A subject", "project", "shared", ())])
    source = captured(hub, "We agreed to proceed with the plan.")
    invalid = record(subject.uid, source, "This was never said")
    key = (source.source_id, source.version)
    with closing(queue.open_db(hub)) as db:
        result = publish(hub, db, source, [invalid])
        assert result.code == "refused"
        assert [refusal.code for refusal in result.refusals] == ["quote_missing"]
        queue.settle(db, *key, "retrying", "call_timeout", now=datetime.now(UTC))

    with closing(queue.open_db(hub, readonly=True)) as db:
        state, reason, previews = db.execute(
            "SELECT state, reason, refused_quotes FROM source_versions WHERE source_id = ? AND version = ?", key
        ).fetchone()
    assert (state, reason) == ("retrying", "call_timeout")
    assert json.loads(previews) == [invalid.quote]


def test_publish_preserves_missing_quote_preview_after_timeout_refusal(hub: Settings) -> None:
    (subject,) = commit_subjects(hub, [("A subject", "project", "shared", ())])
    source = captured(hub, "We agreed to proceed with the plan.")
    invalid = record(subject.uid, source, "This was never said")
    timeout = Refusal(1, "call_timeout")
    with closing(queue.open_db(hub)) as db, closing(queue.open_db(hub, readonly=True)) as reader:
        result = publish(hub, db, source, [invalid])
        assert result.code == "refused"
        assert [refusal.code for refusal in result.refusals] == ["quote_missing"]

        result = publish(hub, db, source, [], invalid=(timeout,))
        assert result.code == "refused"
        assert result.refusals == (timeout,)
        reason, previews = reader.execute(
            "SELECT reason, refused_quotes FROM source_versions WHERE source_id = ? AND version = ?",
            (source.source_id, source.version),
        ).fetchone()
        assert reason == "call_timeout"
        assert json.loads(previews) == [invalid.quote]


def test_history_publish_saves_previews_only_for_the_refused_source_version(hub: Settings) -> None:
    (subject,) = commit_subjects(hub, [("A subject", "project", "shared", ())])
    with closing(queue.open_db(hub)) as db:
        first = replace(captured(hub, "We agreed to proceed with the plan."), history_day=date(2026, 1, 1))
        queue.enqueue(db, first)
        second = replace(captured(hub, "We approved the final draft."), history_day=date(2026, 1, 2))
        queue.enqueue(db, second)
        invalid = record(subject.uid, second, "We postponed the final draft")
        history = HistoryBatch((first, second), frozenset(), "stretch")
        result = publish(hub, db, first, [record(subject.uid, first), invalid], history=history)
        assert result.code == "refused"
        assert [(refusal.position, refusal.code) for refusal in result.refusals] == [(2, "quote_missing")]
        rows = db.execute("SELECT version, reason, refused_quotes FROM source_versions")
        assert {version: (reason, json.loads(previews)) for version, reason, previews in rows} == {
            first.version: ("quote_missing", []),
            second.version: ("quote_missing", [invalid.quote]),
        }


@pytest.mark.parametrize(
    ("source_text", "quote"),
    [
        (
            "Please match the labels for these young ferns to the greenhouse\n> list or the seed map",
            "Please match the labels for these young ferns to the greenhouse > list or the seed map",
        ),
        ("*Spring Count:* 40 seeds\n>\n> The next planting", "*Spring Count:* 40 seeds > > The next planting"),
    ],
)
def test_publish_accepts_inline_mail_quote_markers(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str], source_text: str, quote: str
) -> None:
    uid = add_subject(hub, settings_path, capsys)
    source = captured(hub, source_text)
    with closing(queue.open_db(hub)) as db:
        result = publish(hub, db, source, [record(uid, source, f"{quote} for next month")])
        assert [refusal.code for refusal in result.refusals] == ["quote_missing"]
        assert publish(hub, db, source, [record(uid, source, quote)]).code == "landed"


def test_publish_across_nested_mail_tables(hub: Settings) -> None:
    (subject,) = commit_subjects(hub, [("Fern orders", "project", "shared", ())])
    html = b"<table><tr><td>Total amount due:</td><td><table><tr><td>$73.26</td></tr></table></td></tr></table>"
    payload = {"mimeType": "text/html", "body": {"data": base64.urlsafe_b64encode(html).decode()}}
    body = mail.body_text(payload, tools=extractor.ExtractionTools())
    assert "|" in body and "---" in body
    source = captured(hub, body)
    with closing(queue.open_db(hub)) as db:
        for quote in (
            "Total amount due: $73.27",
            "Total due: $73.26",
            "$73.26 Total amount due:",
            "due: | $73.26",
            "| --- |",
        ):
            result = publish(hub, db, source, [record(subject.uid, source, quote)])
            assert [refusal.code for refusal in result.refusals] == ["quote_missing"]
        valid = record(subject.uid, source, "Total amount due: | $73.26")
        assert publish(hub, db, source, [valid]).code == "landed"


def test_quote_normalization_keeps_attached_greater_than_signs() -> None:
    assert normalize_quote("a|b -- c :--- | :----: ---: d\n\n---\n\n| e |") == "a|b -- c d e"
    assert normalize_quote("| --- |") == ""
    assert normalize_quote("x >word\n>> a>b -> word> >") == "x >word a>b -> word>"
    assert normalize_quote(">Hi Marian,\n>>Thanks") == "hi marian, thanks"


def test_publish_requires_a_person_in_the_statement(hub: Settings) -> None:
    (person,) = commit_subjects(hub, [("Jo Park (Élodie Park)", "person", "shared", ())])
    original = person.path.read_text(encoding="utf-8").removesuffix("---\n")
    person.path.write_text(original + 'aliases:\n  - "Pippa-Rae"\n---\n', encoding="utf-8")
    commit_path(hub, person.path)
    source = captured(hub, "We agreed to proceed with Jo Park, Pippa-Rae and Casey Nguyen.")
    wrong = record(person.uid, source, quote="Pippa-Rae and Casey Nguyen", statement="Casey Nguyen told Jo to proceed.")
    named = replace(wrong, statement="Jo Park agreed to proceed.")
    parenthetical = replace(wrong, statement="ÉLODIE agreed to proceed.")
    aliased = replace(wrong, statement="PIPPA agreed to proceed.")
    with closing(queue.open_db(hub)) as db:
        result = publish(hub, db, source, [wrong])
        assert result.code == "refused"
        assert [refusal.code for refusal in result.refusals] == ["person_not_named"]
        assert publish(hub, db, source, [named, parenthetical, aliased]).code == "landed"
    assert record_path(hub, named).read_text(encoding="utf-8").splitlines() == [
        render(named),
        render(parenthetical),
        render(aliased),
    ]


def test_publish_refuses_a_keyed_person_outside_the_source_with_a_namesake_inside(hub: Settings) -> None:
    person, namesake, other, unkeyed = commit_subjects(
        hub,
        [
            ("Casey Park", "person", "shared", ("tel:+15550101001",)),
            ("Catherine Wu", "person", "shared", ("tel:+15550101002",)),
            ("Jordan Park", "person", "shared", ("tel:+15550101003",)),
            ("Casey Kim", "person", "shared", ()),
        ],
    )
    add_subject_aliases(hub, namesake.uid, ["Casey"])
    quote = "Casey joined another choir."
    source = captured(hub, quote, keys=namesake.keys)
    with closing(queue.open_db(hub)) as db:
        result = publish(hub, db, source, [record(person.uid, source, quote, quote)])
        assert result.code == "refused"
        assert [refusal.code for refusal in result.refusals] == ["person_namesake_in_source"]
        assert publish(hub, db, source, [record(unkeyed.uid, source, quote, quote)]).code == "landed"

    for text, keys in (
        ("Casey starts choir in August.", person.keys + namesake.keys),
        ("Casey now takes the bus.", ()),
        ("Casey sings in the new choir.", other.keys),
        ("Casey Park joined the new choir.", namesake.keys),
    ):
        source = captured(hub, text, keys=keys)
        with closing(queue.open_db(hub)) as db:
            assert publish(hub, db, source, [record(person.uid, source, text, text)]).code == "landed"


def test_publish_accepts_a_two_letter_surname_that_distinguishes_the_person(hub: Settings) -> None:
    person, namesake = commit_subjects(
        hub,
        [
            ("Casey Wu", "person", "shared", ("phone:+15550101001",)),
            ("Casey Park", "person", "shared", ("phone:+15550101002",)),
        ],
    )
    text = "Casey Wu joined the new choir."
    source = captured(hub, text, keys=namesake.keys)
    with closing(queue.open_db(hub)) as db:
        assert publish(hub, db, source, [record(person.uid, source, text, text)]).code == "landed"


@pytest.mark.parametrize(
    ("text", "expected"),
    [("Alice walked to the parking lot.", "refused"), ("The parking lot is open.", "landed")],
)
def test_publish_namesake_matches_only_whole_name_words(hub: Settings, text: str, expected: str) -> None:
    person, namesake = commit_subjects(
        hub,
        [
            ("Alice Park", "person", "shared", ("phone:+15550101001",)),
            ("Alice Wu", "person", "shared", ("phone:+15550101002",)),
        ],
    )
    source = captured(hub, text, keys=namesake.keys)
    with closing(queue.open_db(hub)) as db:
        result = publish(hub, db, source, [record(person.uid, source, text, text)])
    assert result.code == expected
    if expected == "refused":
        assert [refusal.code for refusal in result.refusals] == ["person_namesake_in_source"]


@pytest.mark.parametrize(
    "header",
    [b"", b'aliases: ["Pippa"]\r\n', b"aliases:\r\n  - Pippa # nickname\r\n", b"aliases: [Pippa, # comment\r\n]\r\n"],
)
def test_subject_aliases_adds_names_and_keeps_the_rest_of_the_page(
    hub: Settings, settings_path: Path, header: bytes
) -> None:
    (person,) = commit_subjects(hub, [("Jo Park", "person", "shared", ())])
    original = person.path.read_bytes().removesuffix(b"---\n").replace(b"\n", b"\r\n")
    closing_and_body = b"---\r\n\r\n# Person\r\nThis body has no final newline."
    person.path.write_bytes(original + header + closing_and_body)
    commit_path(hub, person.path)
    before = run_git(hub, "rev-parse", "HEAD")

    assert call(settings_path, "subject", "aliases", person.uid, "--alias", "Pippa", "--alias", "Pip Park") == 0
    assert subjects(hub)[person.uid].aliases == ("Pippa", "Pip Park")
    amended = person.path.read_bytes()
    assert amended.startswith(original) and amended.endswith(closing_and_body)
    if b"# nickname" in header:
        assert header in amended
    assert run_git(hub, "rev-parse", "HEAD^") == before
    assert run_git(hub, "log", "-1", "--format=%s").startswith("subject:")
    assert run_git(hub, "diff-tree", "--no-commit-id", "--name-only", "-r", "HEAD") == str(
        person.path.relative_to(hub.root)
    )
    head = run_git(hub, "rev-parse", "HEAD")
    assert call(settings_path, "subject", "aliases", person.uid, "--alias", "Pip Park") == 0
    assert run_git(hub, "rev-parse", "HEAD") == head


def test_overdue_health_reports_count_and_age(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    now = datetime.now(UTC)
    captured(hub, "An older source.", now=now - timedelta(hours=30))
    captured(hub, "A recent version.", now=now)
    with closing(queue.open_db(hub)) as db:
        problems = health.check(hub, db, now)
        assert [problem.code for problem in problems] == ["overdue"]
    assert call(settings_path, "health") == 0
    assert (
        capsys.readouterr().out.partition("\n")[2]
        == "hub example: 1 source versions unsettled for over 24 hours; oldest 30 hours\n"
    )


def test_a_family_quiet_past_its_gap_is_reported_by_its_threshold(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    with settings_path.open("a", encoding="utf-8") as stream:
        stream.write('[health]\ndue_hours = 1000\n[health.gaps]\ntext = "2d"\nmail = "36h"\n')
    captured(hub, "An old source.", now=datetime.now(UTC) - timedelta(days=3))
    assert call(settings_path, "health") == 0
    assert capsys.readouterr().out.partition("\n")[2] == (
        "hub example: mail: no new source in over 36 hours (gap 36h)\n"
        "hub example: text: no new source in over 2 days (gap 2d)\n"
    )
    captured(hub, "A new source.")
    assert call(settings_path, "health") == 0
    assert capsys.readouterr().out.partition("\n")[2] == "hub example: mail: no new source in over 36 hours (gap 36h)\n"


def test_uncommitted_hub_paths_are_reported_and_ignored_ones_are_not(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (hub.root / "originals" / "file").write_text("ignored", encoding="utf-8")
    for name in ("a", "b", "c", "d", "e", "f"):
        (hub.root / hub.layout.sources / f"{name}.txt").write_text(name, encoding="utf-8")
    run_git(hub, "add", "--", f"{hub.layout.sources}/a.txt")
    assert call(settings_path, "health") == 0
    assert capsys.readouterr().out.partition("\n")[2] == (
        "hub example: 6 paths in the hub are not committed "
        "(sources/a.txt, sources/b.txt, sources/c.txt, sources/d.txt, sources/e.txt)\n"
    )


def test_a_write_in_flight_under_the_publish_lock_is_not_reported(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(health, "LOCK_WAIT_SECONDS", 0.2)
    (hub.root / "stray.md").write_text("being written", encoding="utf-8")
    with (hub.state / "publish.lock").open("a+b") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        assert call(settings_path, "health") == 0
        assert capsys.readouterr().out.partition("\n")[2] == ""
    assert call(settings_path, "health") == 0
    assert (
        capsys.readouterr().out.partition("\n")[2] == "hub example: 1 paths in the hub are not committed (stray.md)\n"
    )


@pytest.mark.parametrize("existing", [False, True])
def test_failed_commit_restores_files_and_queue(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str], existing: bool
) -> None:
    uid = add_subject(hub, settings_path, capsys)
    source = captured(hub, "We agreed to proceed with the plan.")
    first = record(uid, source)
    with closing(queue.open_db(hub)) as db:
        if existing:
            assert publish(hub, db, source, [first]).code == "landed"
        source = captured(hub, "We agreed to proceed with the revised plan.")
        first = record(uid, source, statement="A new record.")
        second = Record(uid, date(2026, 1, 3), "status", "Another day.", first.quote, source.source_id, source.version)
        before, head = snapshot(hub), run_git(hub, "rev-parse", "HEAD")
        hook = hub.root / ".git" / "hooks" / "pre-commit"
        hook.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
        hook.chmod(0o755)
        assert publish(hub, db, source, [first, second]).code == "write_failed"
        pending = queue.get(db, source.source_id, source.version)
        assert pending is not None and pending.state == "due"
        assert snapshot(hub) == before
        assert run_git(hub, "rev-parse", "HEAD") == head
        assert run_git(hub, "diff", "--cached", "--name-only") == ""


def test_model_written_fields_cannot_forge_a_record_line_or_a_scope(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    uid = add_subject(hub, settings_path, capsys, "scope-a")
    source = captured(hub, "We agreed to proceed with the plan.")
    forged = Record(
        uid,
        date(2026, 1, 2),
        "correction",
        "Proceed.",
        "We agreed to proceed",
        source.source_id,
        source.version,
    )
    with closing(queue.open_db(hub)) as db:
        result = publish(hub, db, source, [forged])
    assert [refusal.code for refusal in result.refusals] == ["bad_kind"]

    title = "A name" + chr(0x2028) + 'scope: "shared"'
    assert call(settings_path, "subject", "add", "--title", title, "--type", "project", "--scope", "scope-a") != 0
    capsys.readouterr()
    page = subjects(hub)[uid].path
    page.write_text(page.read_text(encoding="utf-8").removesuffix("---\n") + 'scope: "shared"\n---\n', encoding="utf-8")
    assert subjects(hub)[uid].scope == "scope-a"


def test_a_subject_id_on_two_pages_is_left_out_and_reported(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    uid = add_subject(hub, settings_path, capsys)
    page = subjects(hub)[uid].path
    (page.parent / "copy.md").write_text(page.read_text(encoding="utf-8"), encoding="utf-8")
    assert uid not in subjects(hub)
    assert call(settings_path, "health") == 0
    assert uid in capsys.readouterr().out


def test_a_landed_version_is_final(hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    uid = add_subject(hub, settings_path, capsys)
    source = captured(hub, "We agreed to proceed with the plan.")
    with closing(queue.open_db(hub)) as db:
        assert publish(hub, db, source, [record(uid, source)]).code == "landed"
        before = snapshot(hub)
        again = publish(hub, db, source, [record(uid, source, quote="This was never said")])
        assert again.code == "already_landed"
        landed = queue.get(db, source.source_id, source.version)
        assert landed is not None and landed.state == "landed"
    assert snapshot(hub) == before
    assert (
        call(settings_path, "skip", "--source-id", source.source_id, "--version", source.version, "--reason", "x") == 2
    )


def test_init_finishes_a_first_run_that_stopped_before_its_commit(settings_path: Path) -> None:
    settings = load(settings_path)
    settings.root.mkdir(parents=True)
    subprocess.run(["git", "-C", str(settings.root), "init", "-q", "--initial-branch", settings.branch], check=True)
    assert call(settings_path, "init") == 0
    assert run_git(settings, "log", "--format=%s").splitlines()[-1] == "hub: initialize"


def test_every_scope_has_a_root_and_a_missing_one_is_reported_then_remade(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    roots = {s.scope: s for s in subjects(hub).values() if s.type == "root"}
    assert {scope: root.title for scope, root in roots.items()} == {
        "shared": "The organization",
        "scope-a": "scope-a",
        "scope-b": "scope-b",
    }
    assert call(settings_path, "subject", "add", "--title", "Another", "--type", "root", "--scope", "scope-a") == 2
    capsys.readouterr()
    roots["scope-b"].path.unlink()
    commit_path(hub, roots["scope-b"].path)
    assert call(settings_path, "health") == 0
    assert (
        capsys.readouterr().out.partition("\n")[2] == "hub example: 1 scopes have no root subject (scope-b); run init\n"
    )
    assert call(settings_path, "init") == 0
    assert root_of(hub, "scope-b") != roots["scope-b"].uid
    assert root_of(hub, "scope-a") == roots["scope-a"].uid
    assert call(settings_path, "health") == 0


def test_a_record_under_a_root_needs_a_topic_and_keeps_it(hub: Settings) -> None:
    source = captured(hub, "We agreed to proceed with the plan.")
    bare = record(root_of(hub, "scope-a"), source)
    titled = replace(bare, topic="Greenhouse  move")
    with closing(queue.open_db(hub)) as db:
        result = publish(hub, db, source, [bare])
        assert [refusal.code for refusal in result.refusals] == ["topic_missing"]
        assert publish(hub, db, source, [titled]).code == "landed"
    (found,) = timeline(hub, titled.subject, titled.day, titled.day)
    assert found.topic == "Greenhouse move"


def test_a_source_of_one_scope_cannot_file_under_the_shared_root(hub: Settings) -> None:
    source = captured(hub, "We agreed to proceed with the plan.")
    shared = replace(record(root_of(hub, "shared"), source), topic="Garden news")
    with closing(queue.open_db(hub)) as db:
        result = publish(hub, db, source, [shared])
        assert [refusal.code for refusal in result.refusals] == ["shared_root"]
        unsettled = captured(hub, "We agreed to proceed with the plan, again.", scope="shared")
        shared = replace(shared, source_id=unsettled.source_id, version=unsettled.version)
        assert publish(hub, db, unsettled, [shared]).code == "landed"


def test_a_source_is_settled_by_its_keys(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    person = add_subject(hub, settings_path, capsys, "scope-b")
    colleague = add_subject(hub, settings_path, capsys)
    assert settle(hub, [Key("chat:C1", "Scope A planting")]).scope == "scope-a"
    assert settle(hub, [Key(person), Key(colleague)]).scope == "scope-b"
    assert settle(hub, [Key("chat:C2"), Key(colleague)]).scope == "shared"
    assert settle(hub, [Key(person), Key("chat:C1", "scope-a")]).scope == "shared"
    assert settle(hub, [Key("chat:C3", "Shared gardens")]).scope == "shared-gardens"
    assert {"scope-a", "scope-b", "shared-gardens"} <= set(scopes(hub))


def test_a_key_naming_an_unknown_party_makes_a_scope_and_never_falls_to_shared(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    text = hub.root / hub.layout.sources / "capture.txt"
    text.write_text("We agreed to proceed with the plan.", encoding="utf-8")
    enqueue = ("enqueue", "--family", "text", "--source-id", "capture", "--path", "sources/capture.txt")
    assert call(settings_path, *enqueue, "--scope", "seed") == 2
    assert call(settings_path, *enqueue, "--key", "chat:C9=Seed fair") == 0
    capsys.readouterr()
    assert settle(hub, [Key("chat:C9")]) == Settled("seed-fair")
    assert "Seed fair" in (hub.root / "map.md").read_text(encoding="utf-8")
    assert call(settings_path, "health") == 0
    with closing(queue.open_db(hub)) as db:
        source = queue.get(db, "capture", queue.file_version(text))
        assert source is not None and source.scope == "seed-fair"
        shared = replace(record(root_of(hub, "shared"), source), topic="News")
        assert [refusal.code for refusal in publish(hub, db, source, [shared]).refusals] == ["shared_root"]
        own = replace(shared, subject=root_of(hub, "seed-fair"))
        assert publish(hub, db, source, [own]).code == "landed"


def test_a_key_given_to_an_area_places_its_sources(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    domain = "domain:rosa.example"
    attach = ("subject", "attach")
    assert call(settings_path, *attach, root_of(hub, "scope-b"), "--key", "domain:Rosa.example") == 0
    assert settle(hub, [Key(domain)]) == Settled("scope-b")
    assert call(settings_path, "subject", "retire", root_of(hub, "scope-b"), "--key", "domain:Rosa.example") == 0
    assert call(settings_path, *attach, root_of(hub, "scope-a"), "--key", domain) == 0
    assert settle(hub, [Key(domain)]) == Settled("scope-a")
    assert call(settings_path, *attach, root_of(hub, "scope-b"), "--key", domain) == 1
    assert "key_held_elsewhere" in capsys.readouterr().out
    assert call(settings_path, *attach, root_of(hub, "shared"), "--key", "domain:other.example") == 1


def test_an_accented_name_finds_the_area_written_without_the_accent(hub: Settings) -> None:
    assert settle(hub, [Key("chat:C1", "Café Rosa")]) == Settled("cafe-rosa", ("cafe-rosa",))
    assert settle(hub, [Key("chat:C2", "Cafe Rosa")]) == Settled("cafe-rosa")


def offered(
    hub: Settings, scope: str, topic: str, text: str, day: date = date(2026, 1, 2), under: str = ""
) -> tuple[Record, PublishResult]:
    """Publish one record from a source of this scope under a root: its own scope's unless `under` names another."""
    path = hub.root / hub.layout.sources / f"{abs(hash(text))}.txt"
    path.write_text(text, encoding="utf-8")
    commit_path(hub, path)
    source = queue.Source(
        path.stem, queue.file_version(path), "text", str(path.relative_to(hub.root)), scope, datetime.now(UTC)
    )
    made = replace(record(root_of(hub, under or scope), source, quote=text, statement=text), topic=topic, day=day)
    with closing(queue.open_db(hub)) as db:
        assert queue.enqueue(db, source)
        return made, publish(hub, db, source, [made])


def filed(hub: Settings, scope: str, topic: str, text: str, day: date = date(2026, 1, 2), under: str = "") -> Record:
    made, result = offered(hub, scope, topic, text, day, under)
    assert result.code == "landed"
    return made


def evidence(hub: Settings, scope: str, topic: str, under: str = "") -> list[Record]:
    return [
        filed(hub, scope, topic, f"We agreed to proceed with {topic}, source {i}.", date(2026, 1, 2 + i % 2), under)
        for i in range(3)
    ]


def test_a_recurring_topic_grows_into_a_subject_and_its_records_stay_put(hub: Settings) -> None:
    root = root_of(hub, "scope-a")
    records = evidence(hub, "scope-a", "Catalog update")
    other = filed(hub, "scope-a", "Greenhouse move", "We agreed to proceed with the move.")
    assert [(t.title, t.sources) for t in open_topics(hub)] == [("Catalog update", 3), ("Greenhouse move", 1)]
    before = snapshot(hub)
    grown = grow(hub, Growth(((root, "Catalog update"),), title="Catalog update", about="The new seed catalog."))
    assert grown.code == "grown" and grown.subject is not None
    assert {path: content for path, content in snapshot(hub).items() if "records/" in path} == {
        path: content for path, content in before.items() if "records/" in path
    }
    assert timeline(hub, grown.subject.uid, date.min, date.max) == sorted(records, key=lambda r: r.day)
    assert timeline(hub, root, date.min, date.max) == [other]
    assert [t.title for t in open_topics(hub)] == ["Greenhouse move"]
    assert "The new seed catalog." in (hub.root / "map.md").read_text()
    _, later = offered(hub, "scope-a", "catalog  update", "We agreed to proceed with labels too.")
    assert [r.code for r in later.refusals] == ["topic_taken"]
    joined = grow(hub, Growth(((root, "Greenhouse move"),), into=grown.subject.uid))
    assert joined.code == "grown" and timeline(hub, root, date.min, date.max) == []
    assert run_git(hub, "status", "--porcelain", "--untracked-files=no") == ""


def test_a_topic_is_decided_once_it_recurs_and_is_offered_only_while_recent(hub: Settings) -> None:
    filed(hub, "scope-a", "Garden tour", "We agreed to proceed with the tour.", date(2026, 1, 2))
    filed(hub, "scope-a", "Garden tour", "We agreed to proceed with the tour plan.", date(2026, 1, 2))
    filed(hub, "scope-a", "Greenhouse move", "We agreed to proceed with the move.", date(2026, 1, 20))
    (tour,) = (t for t in open_topics(hub) if t.title == "Garden tour")
    assert not tour.recurring
    filed(hub, "scope-a", "Garden tour", "We agreed to proceed with the tour route.", date(2026, 1, 3))
    (tour,) = (t for t in open_topics(hub) if t.title == "Garden tour")
    assert tour.recurring
    assert [t.title for t in open_topics(hub, window=REUSE)] == ["Greenhouse move"]
    assert {t.title for t in open_topics(hub, window=ACTIVE)} == {"Greenhouse move", "Garden tour"}
    assert (
        grow(hub, Growth(((tour.root, "Garden tour"),), title="Garden tour", about="The yearly tour.")).code == "grown"
    )


def test_growth_counts_evidence_across_topics_and_joins_need_none(hub: Settings) -> None:
    root = root_of(hub, "scope-a")
    filed(hub, "scope-a", "Garden tour", "We agreed to proceed with the tour.")
    growth = Growth(((root, "Garden tour"),), title="Garden tour", about="The tour.")
    before, head = snapshot(hub), run_git(hub, "rev-parse", "HEAD")
    assert grow(hub, growth).code == "too_early"
    assert grow(hub, replace(growth, party=True)).code == "scope_mismatch"
    assert snapshot(hub) == before and run_git(hub, "rev-parse", "HEAD") == head
    assert grow(hub, Growth(growth.topics, into=root)).code == "same_root"
    filed(hub, "scope-a", "Review", "We agreed to proceed with the review.", date(2026, 1, 3))
    filed(hub, "scope-a", "Review", "We agreed to proceed with the report.")
    assert all(not t.recurring for t in open_topics(hub))
    grown = grow(hub, replace(growth, topics=(*growth.topics, (root, "Review"))))
    assert grown.code == "grown" and grown.subject is not None
    filed(hub, "scope-a", "Follow-up", "We agreed to proceed with follow-up.")
    assert grow(hub, Growth(((root, "Follow-up"),), into=grown.subject.uid)).code == "grown"
    filed(hub, "shared", "Party", "We agreed to proceed with this party.")
    assert grow(hub, Growth(((root_of(hub, "shared"), "Party"),), title="Party", party=True)).code == "too_early"
    # A party the hub already has is a join: it needs no count, and never binds a root to its own topic.
    filed(hub, "shared", "Their planting", "We agreed to proceed with their planting.")
    planting = Growth(((root_of(hub, "shared"), "Their planting"),), title="scope-b", party=True)
    assert grow(hub, planting).code == "grown"
    filed(hub, "shared", "Their exhibit", "We agreed to proceed with their exhibit.", under="scope-b")
    own = Growth(((root_of(hub, "scope-b"), "Their exhibit"),), title="scope-b", party=True)
    assert grow(hub, own).code == "same_root"


def test_a_topic_filed_under_the_wrong_root_moves_only_where_its_sources_allow(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    theirs = add_subject(hub, settings_path, capsys, scope="scope-b")
    stray = filed(hub, "shared", "Plant model", "We agreed to proceed with the plant model.", under="scope-a")
    root = root_of(hub, "scope-a")
    assert grow(hub, Growth(((root, "Plant model"),), into=theirs)).code == "grown"
    assert stray in timeline(hub, theirs, date.min, date.max)
    for scope in ("scope-a", "shared"):
        _, later = offered(
            hub, scope, "plant model", f"We agreed to proceed with planting for {scope}.", under="scope-a"
        )
        assert [refusal.code for refusal in later.refusals] == ["topic_taken"]
    evidence(hub, "scope-a", "Plant map")
    plant_map = Growth(((root, "Plant map"),), title="Plant map", about="The plant map study.")
    assert grow(hub, replace(plant_map, scope="scope-b")).code == "scope_mismatch"
    assert grow(hub, replace(plant_map, into=theirs)).code == "scope_mismatch"
    grown = grow(hub, plant_map).subject
    assert grown is not None and grown.scope == "scope-a"
    stray = filed(hub, "shared", "Other work", "We agreed to proceed with other work.", under="scope-a")
    target = root_of(hub, "scope-b")
    assert grow(hub, Growth(((root, "Other work"),), into=target)).code == "grown"
    assert stray in timeline(hub, target, date.min, date.max)


def test_a_growth_that_cannot_be_written_changes_nothing(hub: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    shared = root_of(hub, "shared")
    for topic in ("Party seed fair", "Party greenhouse", "Labels"):
        evidence(hub, "shared", topic)
    assert grow(hub, Growth(((shared, "Party seed fair"),), title="Party", party=True)).code == "grown"
    before = snapshot(hub)
    assert grow(hub, Growth(((shared, "Labels"),), title="Labels", about="A | B")).code == "bad_title"

    def broken(settings: Settings) -> None:
        raise OSError("disk full")

    monkeypatch.setattr("hubcore.topics.write_map", broken)
    assert grow(hub, Growth(((shared, "Party greenhouse"),), title="Party", party=True)).code == "write_failed"
    assert grow(hub, Growth(((shared, "Labels"),), title="Labels", about="Our tools.")).code == "write_failed"
    assert snapshot(hub) == before
    assert run_git(hub, "diff", "--cached", "--name-only") == ""
    assert run_git(hub, "status", "--porcelain", "--untracked-files=no") == ""


def test_a_topic_never_crosses_into_another_scope_and_a_new_party_gets_its_own(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    evidence(hub, "scope-a", "Garden tour")
    talk = evidence(hub, "shared", "Party seed fair")
    theirs = add_subject(hub, settings_path, capsys, scope="scope-b")
    before = snapshot(hub)
    assert grow(hub, Growth(((root_of(hub, "scope-a"), "Garden tour"),), into=theirs)).code == "scope_mismatch"
    assert (
        grow(hub, Growth(((root_of(hub, "scope-a"), "Garden tour"),), title="Party", party=True)).code
        == "scope_mismatch"
    )
    assert grow(hub, Growth(((root_of(hub, "shared"), "No such"),), title="X", about="Y")).code == "unknown_topic"
    assert snapshot(hub) == before
    shared = filed(hub, "shared", "Garden tour follow-up", "We agreed to proceed with the tour follow-up.")
    before = snapshot(hub)
    tour = Growth(
        ((root_of(hub, "scope-a"), "Garden tour"), (root_of(hub, "shared"), "Garden tour follow-up")),
        title="Garden tour",
        about="A.",
    )
    assert grow(hub, replace(tour, scope="scope-b")).code == "scope_mismatch"
    assert snapshot(hub) == before
    mine = grow(hub, tour).subject
    assert mine is not None and mine.scope == "scope-a" and shared in timeline(hub, mine.uid, date.min, date.max)
    grown = grow(hub, Growth(((root_of(hub, "shared"), "Party seed fair"),), title="Party", party=True))
    assert grown.subject is not None and (grown.subject.type, grown.subject.scope) == ("root", "party")
    assert "party" in scopes(hub)
    assert timeline(hub, grown.subject.uid, date.min, date.max) == sorted(talk, key=lambda r: r.day)
    assert settle(hub, [Key("channel:9", "Party Gardens")]) == Settled("party")
    with closing(queue.open_db(hub)) as db:
        assert health.check(hub, db, datetime.now(UTC)) == []


def test_fold_keeps_pages_and_records_and_repoints_a_chain(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    first = add_subject(hub, settings_path, capsys, "scope-a")
    second = add_subject(hub, settings_path, capsys, "scope-a")
    target = add_subject(hub, settings_path, capsys)
    topic = filed(hub, "scope-a", "Folded work", "We agreed to proceed with folded work.")
    assert grow(hub, Growth(((topic.subject, topic.topic),), into=first)).code == "grown"
    source = captured(hub, "We agreed to proceed with the first subject.")
    own = record(first, source)
    with closing(queue.open_db(hub)) as db:
        assert publish(hub, db, source, [own]).code == "landed"
    page = subjects(hub)[first].path
    body = b"\r\nA body with status: active and into: unchanged.\r\n"
    page.write_bytes(page.read_bytes() + body)
    before_records = {p: c for p, c in snapshot(hub).items() if p.startswith("records/")}
    head = run_git(hub, "rev-parse", "HEAD")
    assert call(settings_path, "fold", "--subject", first, "--into", second) == 0
    assert capsys.readouterr().out == "folded\n"
    assert run_git(hub, "rev-list", "--count", f"{head}..HEAD") == "1"
    assert run_git(hub, "log", "-1", "--format=%s") == f"subject: {first} folded into {second}"
    assert page.read_bytes().endswith(body)
    assert subjects(hub)[first].status == "folded" and subjects(hub)[first].into == second
    assert set(timeline(hub, second, date.min, date.max)) == {topic, own}
    assert set(timeline(hub, first, date.min, date.max)) == {topic, own}
    assert first not in (hub.root / "map.md").read_text()
    source = captured(hub, "We agreed to proceed with a later record.")
    with closing(queue.open_db(hub)) as db:
        assert [r.code for r in publish(hub, db, source, [record(first, source)]).refusals] == ["unknown_subject"]
    assert fold(hub, second, target).code == "folded"
    assert subjects(hub)[first].into == target and subjects(hub)[second].into == target
    assert set(timeline(hub, target, date.min, date.max)) == {topic, own}
    assert {p: c for p, c in snapshot(hub).items() if p.startswith("records/")} == before_records
    assert call(settings_path, "fold", "--subject", first, "--into", target) == 1
    assert capsys.readouterr().out == "unknown_subject\n"


def test_fold_checks_all_source_scopes_and_falls_back_to_the_record_subject(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    subject = add_subject(hub, settings_path, capsys)
    wrong = add_subject(hub, settings_path, capsys, "scope-b")
    own = captured(hub, "We agreed to proceed with scoped work.")
    with closing(queue.open_db(hub)) as db:
        assert publish(hub, db, own, [record(subject, own)]).code == "landed"
    before, head = snapshot(hub), run_git(hub, "rev-parse", "HEAD")
    assert fold(hub, subject, wrong).code == "scope_mismatch"
    assert fold(hub, subject, root_of(hub, "shared")).code == "shared_root"
    assert snapshot(hub) == before and run_git(hub, "rev-parse", "HEAD") == head
    # The scope check includes records of previously folded subjects and of taken topics.
    parent = add_subject(hub, settings_path, capsys)
    assert fold(hub, subject, parent).code == "folded"
    assert fold(hub, parent, wrong).code == "scope_mismatch"
    topic_subject = add_subject(hub, settings_path, capsys)
    topic = filed(hub, "scope-a", "Scoped topic", "We agreed to proceed with scoped topics.")
    assert grow(hub, Growth(((topic.subject, topic.topic),), into=topic_subject)).code == "grown"
    with closing(queue.open_db(hub)) as db:
        db.execute("DELETE FROM source_versions WHERE source_id = ?", (topic.source_id,))
        db.commit()
    before = snapshot(hub)
    assert fold(hub, topic_subject, wrong).code == "scope_mismatch"
    assert snapshot(hub) == before
    # Under a shared subject a forgotten source could be any scope's, so it stays with shared subjects.
    common = add_subject(hub, settings_path, capsys, "shared")
    lost = captured(hub, "We agreed to proceed with common work.")
    with closing(queue.open_db(hub)) as db:
        assert publish(hub, db, lost, [record(common, lost)]).code == "landed"
        db.execute("DELETE FROM source_versions WHERE source_id = ?", (lost.source_id,))
        db.commit()
    assert fold(hub, common, wrong).code == "scope_mismatch"
    assert fold(hub, common, add_subject(hub, settings_path, capsys, "shared")).code == "folded"


@pytest.mark.parametrize("failure", ["write", "commit"])
def test_a_failed_fold_restores_every_page_map_and_index(
    hub: Settings,
    settings_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
) -> None:
    first = add_subject(hub, settings_path, capsys)
    second = add_subject(hub, settings_path, capsys)
    target = add_subject(hub, settings_path, capsys)
    assert fold(hub, first, second).code == "folded"
    before, head = snapshot(hub), run_git(hub, "rev-parse", "HEAD")
    if failure == "write":

        def broken(settings: Settings) -> None:
            raise OSError("disk full")

        monkeypatch.setattr("hubcore.topics.write_map", broken)
    else:
        hook = hub.root / ".git" / "hooks" / "pre-commit"
        hook.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
        hook.chmod(0o755)
    assert fold(hub, second, target).code == "write_failed"
    assert snapshot(hub) == before and run_git(hub, "rev-parse", "HEAD") == head
    assert run_git(hub, "diff", "--cached", "--name-only") == ""


def test_fold_refuses_invalid_subjects_targets_and_wrong_branch(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    uid = add_subject(hub, settings_path, capsys)
    other = add_subject(hub, settings_path, capsys)
    person = commit_subjects(hub, [("A person", "person", "shared", ())])[0].uid
    for subject in (new_subject_id(), root_of(hub, "shared"), person):
        assert fold(hub, subject, uid).code == "unknown_subject"
    for target in (new_subject_id(), uid, person):
        assert fold(hub, uid, target).code == "unknown_target"
    assert fold(hub, other, uid).code == "folded"
    assert fold(hub, uid, other).code == "unknown_target"
    before = snapshot(hub)
    assert fold(replace(hub, branch="elsewhere"), uid, root_of(hub, "shared")).code == "wrong_branch"
    assert snapshot(hub) == before


@pytest.mark.parametrize("revive", ["record", "topic"])
def test_quiet_subjects_leave_the_map_and_return_after_activity(
    hub: Settings,
    settings_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    revive: str,
) -> None:
    made = datetime(2026, 1, 1, tzinfo=UTC)
    monkeypatch.setattr("hubcore.layout.time.time_ns", lambda: int(made.timestamp()) * 1_000_000_000)
    uid = add_subject(hub, settings_path, capsys)
    hub = replace(hub, brief=replace(hub.brief, kinds=("project", "trip")))
    trip, person = commit_subjects(hub, [("A trip", "trip", "shared", ()), ("A person", "person", "shared", ())])
    assert latest_day(hub) is None and quiet(hub) == frozenset()
    filed(hub, "scope-a", "News", "We agreed to proceed with winter news.", date(2026, 2, 15))
    assert quiet(hub) == frozenset()
    filed(hub, "scope-a", "News", "We agreed to proceed with later news.", date(2026, 2, 16))
    # A hub with less history than the window cannot tell quiet from not yet seen.
    assert quiet(hub) == frozenset()
    filed(hub, "scope-a", "Start", "We agreed to proceed with the start.", date(2026, 1, 1))
    assert latest_day(hub) == date(2026, 2, 16)
    assert quiet(hub) == frozenset({uid, trip.uid})
    head = run_git(hub, "rev-parse", "HEAD")
    assert refresh_map(hub)
    assert run_git(hub, "rev-list", "--count", f"{head}..HEAD") == "1"
    assert run_git(hub, "log", "-1", "--format=%s") == "map: refresh"
    text = (hub.root / "map.md").read_text()
    assert uid not in text and trip.uid not in text
    assert person.uid in text and all(s.uid in text for s in subjects(hub).values() if s.type == "root")
    assert subjects(hub)[uid].status == "active"
    head = run_git(hub, "rev-parse", "HEAD")
    assert not refresh_map(hub)
    assert call(settings_path, "map") == 0 and capsys.readouterr().out == ""
    assert run_git(hub, "rev-parse", "HEAD") == head
    if revive == "record":
        source = captured(hub, "We agreed to proceed with new activity.")
        with closing(queue.open_db(hub)) as db:
            assert publish(hub, db, source, [replace(record(uid, source), day=date(2026, 2, 16))]).code == "landed"
        assert refresh_map(hub)
    else:
        assert grow(hub, Growth(((root_of(hub, "scope-a"), "News"),), into=uid)).code == "grown"
    assert uid not in quiet(hub) and uid in (hub.root / "map.md").read_text()


def test_quiet_uses_creation_and_folded_activity(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    made = datetime(2026, 1, 1, tzinfo=UTC)
    monkeypatch.setattr("hubcore.layout.time.time_ns", lambda: int(made.timestamp()) * 1_000_000_000)
    target = add_subject(hub, settings_path, capsys)
    donor = add_subject(hub, settings_path, capsys)
    filed(hub, "scope-a", "Start", "We agreed to proceed with the start.", date(2026, 1, 1))
    topic = filed(hub, "scope-a", "Recent topic", "We agreed to proceed with recent work.", date(2026, 2, 16))
    assert target in quiet(hub)
    assert grow(hub, Growth(((topic.subject, topic.topic),), into=donor)).code == "grown"
    assert fold(hub, donor, target).code == "folded"
    assert target not in quiet(hub) and target in (hub.root / "map.md").read_text()
    made = datetime(2026, 3, 1, tzinfo=UTC)
    fresh = add_subject(hub, settings_path, capsys)
    filed(hub, "scope-a", "Later", "We agreed to proceed with later work.", date(2026, 3, 20))
    assert fresh not in quiet(hub) and target not in quiet(hub)
    # A newly made folded subject's creation day counts even when it has no records.
    empty = add_subject(hub, settings_path, capsys)
    filed(hub, "scope-a", "Later", "We agreed to proceed with May work.", date(2026, 4, 10))
    assert target in quiet(hub)
    assert fold(hub, empty, target).code == "folded"
    assert target not in quiet(hub)


def test_failed_map_refresh_preserves_staged_map(hub: Settings, settings_path: Path) -> None:
    path = hub.root / "map.md"
    path.write_text("A staged edit.\n")
    run_git(hub, "add", "--", "map.md")
    staged = run_git(hub, "show", ":map.md")
    path.write_text("A stale map.\n")
    head = run_git(hub, "rev-parse", "HEAD")
    hook = hub.root / ".git/hooks/pre-commit"
    hook.write_text("#!/bin/sh\nexit 1\n")
    hook.chmod(0o755)

    assert call(settings_path, "map") == 1
    assert path.read_text() == "A stale map.\n"
    assert run_git(hub, "rev-parse", "HEAD") == head
    assert run_git(hub, "show", ":map.md") == staged


def test_map_refuses_to_write_on_another_branch(hub: Settings, settings_path: Path) -> None:
    run_git(hub, "switch", "-c", "elsewhere")
    path = hub.root / "map.md"
    path.write_text("A stale map.\n")
    head = run_git(hub, "rev-parse", "HEAD")

    assert call(settings_path, "map") == 2
    assert path.read_text() == "A stale map.\n"
    assert run_git(hub, "rev-parse", "HEAD") == head
    assert run_git(hub, "diff", "--cached", "--name-only") == ""


def test_seen_lists_every_source_id_the_queue_holds_in_any_state(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    now = datetime.now(UTC)
    path = hub.root / hub.layout.sources / "talk.txt"
    path.write_text("A talk.", encoding="utf-8")
    relative = str(path.relative_to(hub.root))
    with closing(queue.open_db(hub)) as db:
        for source_id, state in (("slack:A-1", "due"), ("slack:B_2", "landed"), ("meeting:c", "due")):
            queue.enqueue(db, queue.Source(source_id, queue.file_version(path), "x", relative, "shared", now))
            if state == "landed":
                queue.settle(db, source_id, queue.file_version(path), "landed", "", now=now)
    capsys.readouterr()
    assert call(settings_path, "seen", "--prefix", "slack:") == 0
    assert json.loads(capsys.readouterr().out) == ["slack:A-1", "slack:B_2"]
    assert call(settings_path, "seen") == 0
    assert json.loads(capsys.readouterr().out) == ["meeting:c", "slack:A-1", "slack:B_2"]


def test_a_person_with_a_key_becomes_one_subject_and_is_listed_with_its_keys(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    person = ("subject", "add", "--title", "Ada Park", "--type", "person", "--scope", "shared")
    assert call(settings_path, *person, "--key", "email:ada@example.test") == 0
    uid = capsys.readouterr().out.strip()
    again = (*person[:3], "Ada M. Park", *person[4:])
    assert call(settings_path, *again, "--key", "slack:U1", "--key", "email:ada@example.test") == 0
    assert capsys.readouterr().out.strip() == uid
    # Listing reads pages only, so a hub whose queue is not made yet still lists its subjects.
    (hub.state / "queue.sqlite").unlink()
    assert call(settings_path, "subjects", "--type", "person") == 0
    listed = json.loads(capsys.readouterr().out)["subjects"]
    assert [(s["uid"], s["title"], s["keys"]) for s in listed] == [(uid, "Ada Park", ["email:ada@example.test"])]
    assert listed[0]["path"].endswith(f"{uid}.md")
