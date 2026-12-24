from __future__ import annotations

import json
import os
import shutil
import time
from contextlib import closing
from dataclasses import replace
from datetime import date, datetime
from functools import partial
from pathlib import Path

import pytest
from test_hub import state_snapshot

from hubcore import queue, versions
from hubcore.layout import header_fields
from hubcore.publish import git
from hubcore.scope import Key, settle
from hubcore.settings import Settings, load
from hubhost import rundowns
from hubhost.claude_reports import ClaudeTurnInput, file_claude_report
from hubhost.rundowns import Report, ReportTurn, stage_report

DAY = "2026-11-20"
FIRST = "Neighborhood Arts"
SECOND = "Library Network"


def configure(settings: Path, folders: dict[str, str], *, configured_root: str | None = None) -> Path:
    root = settings.parent / "projects"
    root.mkdir(exist_ok=True)
    with settings.open("a", encoding="utf-8") as stream:
        stream.write(f"\n[rundowns]\nroot = {json.dumps(configured_root or str(root))}\n[rundowns.folders]\n")
        for name, scope in folders.items():
            stream.write(f"{json.dumps(name)} = {json.dumps(scope)}\n")
    return root


def sample(root: Path, folder: str, day: str = DAY, *, old: bool = True, body: bytes = b"# Mural notes\n") -> Path:
    path = root / folder / "rundowns" / f"{day}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(body)
    if old:
        stamp = time.time() - 660
        os.utime(path, (stamp, stamp))
    return path


def run(settings: Path, *args: str) -> int:
    return rundowns.main(["file", "--settings", str(settings), *args])


def due(hub: Settings) -> list[queue.Source]:
    with closing(queue.open_db(hub, readonly=True)) as db:
        return queue.due(db, 10)


def report(**fields: str) -> Report:
    return replace(
        Report(
            "Code thread",
            FIRST,
            "Garden budget",
            date.fromisoformat(DAY),
            "shared",
            "Claude summarized the budget.",
            (ReportTurn(datetime.fromisoformat(f"{DAY}T10:30:00-05:00"), "I'll send the budget.\nThen I'll file it."),),
        ),
        **fields,
    )


def age(path: Path) -> None:
    stamp = time.time() - 660
    os.utime(path, (stamp, stamp))


def test_reports_in_one_project_file_separately_after_quiet_period_and_dry_run_writes_nothing(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = configure(settings_path, {})
    settings_path.write_text(settings_path.read_text().replace('"scope-a", "scope-b"', '"scope-a", "scope-b", "owner"'))
    settings = load(settings_path)
    first = report(conversation_id="thread-1")
    second = report(conversation_id="thread-2", scope="owner")
    expected = {}
    for row in (first, second):
        staged = stage_report(settings, row)
        assert staged.status == "written" and staged.path is not None
        prefix = f"rundowns:report:{staged.path.parent.name}:{DAY}"
        relative = staged.path.relative_to(root)
        assert relative.parts[0] == "reports" and relative.name == f"{DAY}.md"
        expected[prefix] = (row.scope, relative)
    assert run(settings_path) == 0
    assert due(hub) == []
    assert capsys.readouterr().out == ""

    for _, relative in expected.values():
        age(root / relative)
    head = git(hub, "rev-parse", "HEAD")
    state = state_snapshot(hub.state.iterdir())
    staging = state_snapshot((root / relative for _, relative in expected.values()))
    assert run(settings_path, "--dry-run") == 0
    preview = capsys.readouterr().out
    for source_id, (scope, _) in expected.items():
        assert f"would file {source_id} under scope {scope}" in preview
    assert git(hub, "rev-parse", "HEAD") == head
    assert git(hub, "status", "--porcelain") == ""
    assert state_snapshot(hub.state.iterdir()) == state
    assert state_snapshot((root / relative for _, relative in expected.values())) == staging
    assert due(hub) == []

    assert run(settings_path) == 0
    assert capsys.readouterr().out == ""
    assert {source.source_id for source in due(hub)} == expected.keys()
    for source in due(hub):
        scope, relative = expected[source.source_id]
        assert source.scope == scope
        assert source.path == (Path(hub.layout.sources) / "rundowns" / relative).as_posix()
        filed = git(hub, "show", f"HEAD:{source.path}")
        assert header_fields(filed)["scope"] == scope
        assert (
            "Claude wrote this secondhand summary" in filed and "the owner's section are the owner's own words" in filed
        )
        assert "## Claude summary" in filed


def test_restaging_merges_turns_and_supersedes_the_unread_report(hub: Settings, settings_path: Path) -> None:
    configure(settings_path, {})
    settings = load(settings_path)
    original = report()
    staged = stage_report(settings, original)
    assert staged.status == "written" and staged.path is not None
    path = staged.path
    age(path)
    unchanged = (path.read_bytes(), path.stat().st_mtime_ns)
    assert stage_report(settings, original).status == "unchanged"
    assert (path.read_bytes(), path.stat().st_mtime_ns) == unchanged
    assert run(settings_path) == 0
    (first,) = due(hub)

    earlier = ReportTurn(datetime.fromisoformat(f"{DAY}T08:00:00-05:00"), "Can you check the mural?")
    later = ReportTurn(datetime.fromisoformat(f"{DAY}T18:00:00Z"), "I checked the mural.")
    duplicate = replace(original.turns[0], time=datetime.fromisoformat(f"{DAY}T15:30:00Z"))
    updated = replace(original, summary="Budget review finished.", turns=(later, duplicate, earlier, earlier))
    assert stage_report(settings, updated) == rundowns.StageResult("written", path=path)
    revised = path.read_text()
    assert "Budget review finished." in revised and original.summary not in revised
    assert revised.index(earlier.text) < revised.index("I'll send the budget.") < revised.index(later.text)
    assert revised.count(earlier.text) == revised.count("I'll send the budget.") == 1
    assert "> Then I'll file it." in revised
    age(path)
    assert run(settings_path) == 0
    (second,) = due(hub)
    assert (second.source_id, second.path) == (first.source_id, first.path)
    assert first.version != second.version
    prior_text = versions.cited_text(hub, first)
    assert prior_text is not None and original.summary in prior_text


@pytest.mark.parametrize(
    ("code", "updates"),
    (
        ("empty_title", {"title": " "}),
        ("empty_summary", {"summary": "\n"}),
        ("unknown_scope", {"scope": "unknown"}),
        ("scope_changed", {"scope": "scope-b"}),
        ("too_large", {"summary": "é" * 60_000, "turns": ()}),
        ("turn_outside_day", {"turns": (ReportTurn(datetime.fromisoformat(f"{DAY}T04:59Z"), "Before midnight"),)}),
        ("turn_outside_day", {"turns": (ReportTurn(datetime.fromisoformat(f"{DAY}T12:00"), "No timezone"),)}),
    ),
)
def test_report_refusals_preserve_the_previous_file(
    settings_path: Path, hub: Settings, code: str, updates: dict
) -> None:
    configure(settings_path, {})
    settings_path.write_text(settings_path.read_text().replace("Etc/UTC", "America/New_York"))
    settings = load(settings_path)
    original = replace(
        report(conversation_id="thread-1"),
        turns=(ReportTurn(datetime.fromisoformat(f"{DAY}T17:30:00-05:00"), "x" * 100_000),),
    )
    staged = stage_report(settings, original)
    assert staged.path is not None
    before = (staged.path.read_bytes(), staged.path.stat().st_mtime_ns)
    assert stage_report(settings, replace(original, **updates)) == rundowns.StageResult(
        "refused", code, scope="shared" if code == "scope_changed" else None
    )
    assert (staged.path.read_bytes(), staged.path.stat().st_mtime_ns) == before
    assert due(hub) == []


def test_restaging_recovers_filed_scope_and_turns_when_staging_file_is_gone(hub: Settings, settings_path: Path) -> None:
    configure(settings_path, {})
    settings = load(settings_path)
    original = report()
    staged = stage_report(settings, original)
    assert staged.path is not None
    age(staged.path)
    assert run(settings_path) == 0
    staged.path.unlink()
    assert stage_report(settings, replace(original, scope="scope-a")) == rundowns.StageResult(
        "refused", "scope_changed", scope="shared"
    )
    assert not staged.path.exists()
    assert {source.scope for source in due(hub)} == {"shared"}
    turn = ReportTurn(datetime.fromisoformat(f"{DAY}T17:00Z"), "I sent the budget.")
    retry = replace(original, summary="Budget sent.", turns=(turn,))
    assert stage_report(settings, retry) == staged
    restored = staged.path.read_text()
    assert "I'll send the budget." in restored and turn.text in restored


def test_report_day_defaults_to_hub_day_at_receipt_even_across_utc_midnight(hub: Settings, settings_path: Path) -> None:
    root = configure(settings_path, {})
    settings_path.write_text(settings_path.read_text().replace("Etc/UTC", "America/New_York"))
    received = datetime.fromisoformat("2026-11-21T04:59:59Z")
    submit = partial(
        file_claude_report, settings_path, kind="App chat", title="Budget", scope="shared", summary="Budget discussed."
    )
    untimed = ClaudeTurnInput(text="I'll send the budget.")
    for day in ("2026-11-19", "2026-11-21"):
        assert submit(day=day, turns=[untimed], received_at=received) == {
            "status": "refused",
            "reason": "invalid_turn_time",
        }
    assert not (root / "reports").exists()
    written = submit(turns=[untimed], received_at=received)
    assert written["status"] == "written" and written["conversation_id"]
    (path,) = root.rglob("*.md")
    assert path.name == f"{DAY}.md"
    parsed = rundowns.parse_report(path.read_text(), load(settings_path).timezone)
    assert parsed is not None
    assert parsed.conversation_id == written["conversation_id"]
    assert parsed.turns == (ReportTurn(received, untimed.text, receipt_time=True),)
    assert parsed.turns[0].time.isoformat() == f"{DAY}T23:59:59-05:00"
    older = (
        path.read_text().replace("the owner's section", "Ada's section").replace("## Owner's turns", "## Ada's turns")
    )
    assert rundowns.parse_report(older, load(settings_path).timezone) == parsed
    # The next local day can still receive a report for yesterday with a real turn time.
    timed = ClaudeTurnInput(time=f"{DAY}T22:00:00-05:00", text="I checked the mural.")
    assert submit(day=DAY, turns=[timed], received_at=datetime.fromisoformat("2026-11-21T05:00:01Z")) == written


@pytest.mark.parametrize("filed", (False, True))
def test_receipt_turn_retries_keep_original_words_and_times(hub: Settings, settings_path: Path, filed: bool) -> None:
    root = configure(settings_path, {})
    submit = partial(
        file_claude_report,
        settings_path,
        kind="App chat",
        title="Garden budget",
        scope="shared",
        summary="Budget discussed.",
        day=DAY,
    )
    received = datetime.fromisoformat(f"{DAY}T17:00Z")
    timed = ClaudeTurnInput(time=f"{DAY}T16:00Z", text="I'll check the mural.")
    untimed = ClaudeTurnInput(text="I'll send the budget.\nThen I'll file it.")
    turns = [timed, untimed, untimed]
    written = submit(turns=turns, received_at=received)
    assert written["status"] == "written" and written["conversation_id"]
    (path,) = root.rglob("*.md")
    before = path.read_text()
    assert f"### {received.isoformat()} (receipt time)" in before
    assert f"### {DAY}T16:00:00+00:00\n" in before
    if filed:
        age(path)
        assert run(settings_path) == 0
        path.unlink()
    retried = datetime.fromisoformat(f"{DAY}T18:00Z")
    assert submit(scope="scope-a", turns=turns, received_at=retried) == {
        "status": "refused",
        "reason": "scope_changed",
        "scope": "shared",
    }
    assert submit(turns=turns, received_at=retried) == {**written, "status": "unchanged"}
    if filed:
        assert not path.exists()
    else:
        assert path.read_text() == before
    later = ClaudeTurnInput(text="I sent the budget.")
    repeated = ClaudeTurnInput(text="  I'll send the budget.   Then I'll file it. ")
    repeated_timed = ClaudeTurnInput(text=timed.text)
    assert submit(turns=[repeated, repeated_timed, later], received_at=retried) == written
    revised = rundowns.parse_report(path.read_text(), load(settings_path).timezone)
    assert revised is not None
    assert revised.turns == (
        ReportTurn(datetime.fromisoformat(f"{DAY}T16:00Z"), timed.text),
        ReportTurn(received, untimed.text, receipt_time=True),
        ReportTurn(retried, later.text, receipt_time=True),
    )
    # Timed turns with the same words at different times are distinct.
    assert submit(turns=[ClaudeTurnInput(time=f"{DAY}T19:00Z", text=timed.text)], received_at=retried) == written
    assert path.read_text().count(timed.text) == 2


def test_files_committed_source_and_leaves_unchanged_content_alone(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    root = configure(settings_path, {FIRST: "scope-a"})
    sample(root, FIRST, body=b'---\nproject: "Working project"\n---\n# Funding\n')
    assert run(settings_path) == 0
    assert capsys.readouterr().out == ""
    (source,) = due(hub)
    assert source.scope == "scope-a"
    assert DAY in source.source_id
    path = hub.root / source.path
    assert queue.file_version(path) == source.version
    fields = header_fields(path.read_text())
    assert fields["scope"] == source.scope
    assert fields["title"] == "Working project rundown"
    assert git(hub, "ls-files", "--", source.path) == source.path
    head = git(hub, "rev-parse", "HEAD")

    def unexpected_git(*args: object) -> None:
        pytest.fail(f"unchanged rundown queried Git: {args[1:]}")

    monkeypatch.setattr(rundowns, "git", unexpected_git)
    monkeypatch.setattr(versions, "git_bytes", unexpected_git)
    assert run(settings_path) == 0
    assert capsys.readouterr().out == ""
    assert git(hub, "rev-parse", "HEAD") == head
    assert due(hub) == [source]


def test_files_rundown_with_scanner_from_capture_bin_dir(
    hub: Settings, settings_path: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = configure(settings_path, {FIRST: "scope-a"})
    sample(root, FIRST)
    bin_dir = tmp_path / "capture-bin"
    bin_dir.mkdir()
    scanner = bin_dir / "gitleaks"
    scanner.write_text("#!/bin/sh\nprintf '[]\\n'\n", encoding="utf-8")
    scanner.chmod(0o755)
    with settings_path.open("a", encoding="utf-8") as stream:
        stream.write(f"\n[capture]\nbin_dir = {json.dumps(str(bin_dir))}\n")

    git_bin = shutil.which("git")
    assert git_bin is not None
    scheduler_bin = tmp_path / "scheduler-bin"
    scheduler_bin.mkdir()
    (scheduler_bin / "git").symlink_to(git_bin)
    monkeypatch.setenv("PATH", str(scheduler_bin))

    assert run(settings_path) == 0
    (source,) = due(hub)
    assert "# Mural notes" in git(hub, "show", f"HEAD:{source.path}")


def test_secret_refusal_names_the_input_once_per_version_and_leaves_no_git_object(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = configure(settings_path, {FIRST: "scope-a"})
    token = b"ghp_" + b"A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
    body = b"# Notes\n\n" + token + b"\n"
    path = sample(root, FIRST, body=body)
    alert = f"hub-rundowns: {path.parent.resolve() / path.name}: gitleaks flagged content: github-pat\n"
    before = git(hub, "cat-file", "--batch-all-objects", "--batch-check=%(objectname)")
    assert run(settings_path) != 0
    assert capsys.readouterr().out == alert

    state = state_snapshot(hub.state.iterdir())
    assert run(settings_path, "--dry-run") == 0
    assert capsys.readouterr().out == ""
    assert state_snapshot(hub.state.iterdir()) == state
    assert run(settings_path) == 0
    assert capsys.readouterr().out == ""

    sample(root, FIRST, body=body + b"\nRevised notes.\n")
    assert run(settings_path, "--dry-run") == 0
    assert "would file" in capsys.readouterr().out
    assert state_snapshot(hub.state.iterdir()) == state
    assert run(settings_path) != 0
    assert capsys.readouterr().out == alert
    assert run(settings_path) == 0
    assert capsys.readouterr().out == ""

    sample(root, FIRST, body=body)
    assert run(settings_path) == 0
    assert capsys.readouterr().out == ""
    assert git(hub, "cat-file", "--batch-all-objects", "--batch-check=%(objectname)") == before
    assert git(hub, "status", "--porcelain") == ""
    assert not list((hub.root / hub.layout.sources).rglob(f"{DAY}.md"))
    assert due(hub) == []


def test_real_run_creates_a_missing_publish_lock(hub: Settings, settings_path: Path) -> None:
    root = configure(settings_path, {FIRST: "scope-a"})
    sample(root, FIRST)
    lock = hub.state / "publish.lock"
    lock.unlink()
    assert run(settings_path) == 0
    assert lock.is_file()
    assert len(due(hub)) == 1


def test_dry_run_previews_without_creating_a_missing_publish_lock(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = configure(settings_path, {FIRST: "scope-a"})
    sample(root, FIRST)
    lock = hub.state / "publish.lock"
    lock.unlink()
    assert run(settings_path, "--dry-run") == 0
    assert "would file" in capsys.readouterr().out
    assert not lock.exists()
    assert due(hub) == []


def test_yaml_tag_in_front_matter_cannot_stop_other_scopes(hub: Settings, settings_path: Path) -> None:
    root = configure(settings_path, {FIRST: "scope-a", SECOND: "scope-b"})
    sample(root, SECOND, body=b'---\nproject: "Library Murals"\nflag: !!bool maybe\n---\n# Notes\n')
    sample(root, FIRST)
    assert run(settings_path) == 0
    filed = {source.scope: source for source in due(hub)}
    assert filed.keys() == {"scope-a", "scope-b"}
    assert header_fields((hub.root / filed["scope-b"].path).read_text())["title"] == "Library Murals rundown"


def test_project_is_limited_to_one_line_and_200_characters(hub: Settings, settings_path: Path) -> None:
    root = configure(settings_path, {FIRST: "scope-a"})
    project = "Mural\nplanning " + "x" * 220
    sample(root, FIRST, body=f"---\nproject: {json.dumps(project)}\n---\n# Notes\n".encode())
    assert run(settings_path) == 0
    (source,) = due(hub)
    filed = (hub.root / source.path).read_text()
    name = project.replace("\n", " ")[:200]
    assert header_fields(filed)["title"] == f"{name} rundown"
    assert f"in the {name} Project" in source.context
    assert f"> {source.context}\n" in filed


def test_edit_creates_a_new_version_and_keeps_the_prior_citation(hub: Settings, settings_path: Path) -> None:
    root = configure(settings_path, {FIRST: "scope-a"})
    sample(root, FIRST)
    assert run(settings_path) == 0
    (before,) = due(hub)
    sample(root, FIRST, body=b'---\nproject: "unfinished\n---\n# Revised mural notes\n')
    assert run(settings_path) == 0
    (after,) = due(hub)
    assert (after.source_id, after.scope, after.path) == (before.source_id, before.scope, before.path)
    assert before.version != after.version
    with closing(queue.open_db(hub, readonly=True)) as db:
        assert queue.get(db, before.source_id, before.version) is not None
    assert versions.cited_text(hub, before) is not None


def test_two_folders_on_the_same_day_keep_separate_sources_and_scopes(hub: Settings, settings_path: Path) -> None:
    root = configure(settings_path, {FIRST: "scope-a", SECOND: "scope-b"})
    sample(root, FIRST)
    sample(root, SECOND)
    assert run(settings_path) == 0
    assert {row.scope for row in due(hub)} == {"scope-a", "scope-b"}
    assert len({row.source_id for row in due(hub)}) == 2
    for row in due(hub):
        assert header_fields((hub.root / row.path).read_text())["scope"] == row.scope


def test_unmapped_alert_clears_after_the_folder_stops_holding_rundowns(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = configure(settings_path, {})
    path = sample(root, FIRST)
    assert run(settings_path) != 0
    alert = capsys.readouterr().out
    assert FIRST in alert
    assert "[rundowns.folders]" in alert
    assert due(hub) == []
    assert run(settings_path) == 0
    assert capsys.readouterr().out == ""
    path.unlink()
    assert run(settings_path) == 0
    sample(root, FIRST)
    assert run(settings_path) != 0
    assert FIRST in capsys.readouterr().out


@pytest.mark.parametrize("location", ("outside", "another_scope"))
def test_symlink_cannot_import_another_folders_rundown(hub: Settings, settings_path: Path, location: str) -> None:
    root = configure(settings_path, {FIRST: "scope-a"})
    other = root.parent / "outside" if location == "outside" else root
    target = sample(other, SECOND)
    path = root / FIRST / "rundowns" / target.name
    path.parent.mkdir(parents=True)
    path.symlink_to(target)
    results = rundowns.file_rundowns(load(settings_path))
    assert rundowns.Result("unsafe_path", path.parent.resolve() / path.name) in results
    assert due(hub) == []


def test_symlinked_rundowns_folder_cannot_import_another_scopes_files(hub: Settings, settings_path: Path) -> None:
    root = configure(settings_path, {FIRST: "scope-a", SECOND: "scope-b"})
    target = sample(root, SECOND)
    folder = root / FIRST / "rundowns"
    folder.parent.mkdir()
    folder.symlink_to(target.parent, target_is_directory=True)
    results = rundowns.file_rundowns(load(settings_path))
    assert results == [rundowns.Result("unsafe_path", folder.parent.resolve() / folder.name)]
    assert {source.scope for source in due(hub)} == {"scope-b"}


def test_dry_run_previews_without_writing(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = configure(settings_path, {FIRST: "scope-a"})
    path = sample(root, FIRST)
    before = git(hub, "rev-parse", "HEAD")
    state = state_snapshot(hub.state.iterdir())
    assert run(settings_path, "--dry-run") == 0
    preview = capsys.readouterr().out
    assert "would file" in preview and "scope-a" in preview
    assert git(hub, "rev-parse", "HEAD") == before
    assert git(hub, "status", "--porcelain") == ""
    assert state_snapshot(hub.state.iterdir()) == state
    assert path.is_file()
    assert due(hub) == []


def test_ignores_unconfigured_job(settings_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert run(settings_path) == 0
    assert capsys.readouterr().out == ""


def test_missing_staging_folder_is_quiet_until_a_report_arrives(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    missing = settings_path.parent / "not-yet"
    with settings_path.open("a", encoding="utf-8") as stream:
        stream.write(f"\n[rundowns]\nroot = {json.dumps(str(missing))}\n")
    assert run(settings_path) == 0
    assert capsys.readouterr().out == ""
    assert stage_report(load(settings_path), report()).status == "written"
    assert missing.is_dir()


def test_report_the_secret_scan_flags_is_refused_before_staging(hub: Settings, settings_path: Path) -> None:
    root = configure(settings_path, {})
    token = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
    turn = ReportTurn(datetime.fromisoformat(f"{DAY}T11:00:00-05:00"), f"Use {token} for the build.")
    refused = stage_report(load(settings_path), replace(report(), turns=(turn,)))
    assert (refused.status, refused.code) == ("refused", "secret")
    assert not (root / "reports").exists()
    assert stage_report(load(settings_path), report()).status == "written"


def test_a_root_with_orchard_folders_takes_no_reports(hub: Settings, settings_path: Path) -> None:
    root = configure(settings_path, {FIRST: "scope-a"})
    staged = report()
    assert stage_report(load(settings_path), staged).code == "invalid_settings"
    planted = root / "reports" / staged.key / f"{DAY}.md"
    planted.parent.mkdir(parents=True)
    planted.write_text(rundowns.render_report(staged), encoding="utf-8")
    age(planted)
    assert run(settings_path) == 0
    assert due(hub) == []


@pytest.mark.parametrize("scope", ("absent", "shared"))
def test_bad_mapping_only_fails_the_rundowns_job(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str], scope: str
) -> None:
    root = configure(settings_path, {FIRST: scope})
    sample(root, FIRST)
    assert load(settings_path).root == hub.root
    assert run(settings_path) != 0
    (line,) = capsys.readouterr().out.splitlines()
    assert f"rundowns.folders.{FIRST}" in line and repr(scope) in line
    assert due(hub) == []


def test_mapping_accepts_discovered_scope_and_home_relative_root(
    hub: Settings, settings_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    scope = settle(hub, [Key("channel:local-museum", "Local Museum")]).scope
    assert scope and scope not in hub.scopes
    root = configure(settings_path, {FIRST: scope}, configured_root="~/projects")
    sample(root, FIRST)
    with monkeypatch.context() as home:
        home.setenv("HOME", str(settings_path.parent))
        settings = load(settings_path)
    assert rundowns.file_rundowns(settings) == []
    assert {source.scope for source in due(hub)} == {scope}


def test_reports_invalid_files_and_waits_until_the_rundown_is_quiet(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = configure(settings_path, {FIRST: "scope-a"})
    sample(root, FIRST, body=b"\xff")
    sample(root, FIRST, "2026-11-21", body=b"x" * 200_001)
    fresh = sample(root, FIRST, "2026-11-22", old=False)
    assert run(settings_path) != 0
    reported = capsys.readouterr().out
    assert "UTF-8" in reported and "200 KB" in reported
    assert due(hub) == []
    sample(root, FIRST, fresh.stem)
    assert run(settings_path) != 0
    assert fresh.stem in due(hub)[0].source_id


def test_changing_a_folder_mapping_refuses_to_file_it_into_another_scope(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = configure(settings_path, {FIRST: "scope-a"})
    sample(root, FIRST)
    assert run(settings_path) == 0
    settings_path.write_text(settings_path.read_text().replace(f'"{FIRST}" = "scope-a"', f'"{FIRST}" = "scope-b"'))
    sample(root, FIRST, "2026-11-21")
    assert run(settings_path) != 0
    assert "scope-a" in capsys.readouterr().out
    (existing,) = due(hub)
    assert existing.scope == "scope-a"
