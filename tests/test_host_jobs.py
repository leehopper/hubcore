from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from hubcore.librarian import LOCK_FD_ENV, one_pass
from hubcore.settings import Settings
from hubhost import jobs
from hubhost.jobs import check, refresh, run_pass, run_step
from hubhost.process import CommandResult

OPEN_SETTINGS = """
[open]
[open.reader]
command = ["false"]
model_family = "reader"
[open.check]
command = ["false"]
model_family = "check"
"""

HUB_JOB = Path(sys.executable).with_name("hub-job")


def fake_hub(tmp_path: Path, body: str) -> Path:
    """A stand-in `hub` that logs its arguments, then runs `body`."""
    binary = tmp_path / "fake-hub"
    binary.write_text(f'#!/bin/sh\necho "$@" >> "$(dirname "$0")/calls.log"\n{body}\n')
    binary.chmod(0o755)
    return binary


def calls(tmp_path: Path) -> list[list[str]]:
    return [line.split()[2:] for line in (tmp_path / "calls.log").read_text().splitlines()]


def test_a_quiet_intake_says_nothing_and_takes_a_bounded_batch(tmp_path: Path) -> None:
    assert run_pass(fake_hub(tmp_path, "exit 0"), tmp_path / "hub.toml", "intake") == ""
    assert calls(tmp_path)[0][:2] == ["intake", "--limit"]


def test_full_intake_runs_without_the_batch_limit(tmp_path: Path) -> None:
    assert run_step("intake", fake_hub(tmp_path, "exit 0"), tmp_path / "hub.toml", full_intake=True) == []
    assert calls(tmp_path) == [["intake"]]


def test_a_healthy_night_is_silent_and_leaves_its_counts_for_a_reader(tmp_path: Path) -> None:
    log, settings = tmp_path / "night.jsonl", tmp_path / "hub.toml"
    blocked = [{"writer": "default", "fallback": "backup", "sources": 4}]
    counts = {"calls": 4, "failed_calls": 0, "joined": 2, "blocked_writers": blocked}
    quiet = fake_hub(tmp_path, f"echo '{json.dumps(counts)}'")
    assert run_pass(quiet, settings, "nightly", night_log=log) == ""
    kept = json.loads(log.read_text().splitlines()[-1])
    assert (kept["calls"], kept["joined"], "at" in kept) == (4, 2, True)
    assert kept["blocked_writers"] == blocked
    failed = fake_hub(tmp_path, """echo '{"calls": 4, "failed_calls": 1, "first_failure": "usage limit"}'""")
    assert "1 of 4 calls failed: usage limit" in run_pass(failed, settings, "nightly", night_log=log)
    assert len(log.read_text().splitlines()) == 2
    lost = run_pass(failed, settings, "nightly", night_log=tmp_path / "absent" / "n.jsonl")
    assert "calls failed: usage limit" in lost and "counts were not saved" in lost
    silent = fake_hub(tmp_path, "exit 0")
    assert "no readable counts" in run_pass(silent, settings, "nightly", night_log=log)


def test_what_the_core_reports_and_a_failed_or_stuck_pass_reach_the_operator(tmp_path: Path) -> None:
    settings = tmp_path / "hub.toml"
    said = fake_hub(tmp_path, 'echo "intake: 2 sources left due: usage limit"; exit 0')
    assert run_pass(said, settings, "intake") == "hub-intake: 2 sources left due: usage limit"
    failed = fake_hub(tmp_path, 'echo "librarian.command: required" >&2; exit 2')
    assert run_pass(failed, settings, "nightly") == "hub-nightly: exit 2: librarian.command: required"
    stuck = fake_hub(tmp_path, "sleep 5")
    assert "was stopped" in run_pass(stuck, settings, "intake", timeout_seconds=0.5)
    assert "exit 127" in run_pass(tmp_path / "absent", settings, "intake")


def test_the_weekly_sample_is_silent_when_judged_and_reports_records_it_could_not_judge(tmp_path: Path) -> None:
    settings = tmp_path / "hub.toml"
    assert run_step("sample", fake_hub(tmp_path, "exit 0"), settings) == []
    assert calls(tmp_path)[-1] == ["sample"]
    said = fake_hub(tmp_path, 'echo "sample: 2 of 30 records not judged: call_failed"; exit 0')
    assert run_step("sample", said, settings) == ["hub-sample: 2 of 30 records not judged: call_failed"]


def test_the_weekly_count_of_misses_is_silent_unless_it_failed(tmp_path: Path) -> None:
    settings = tmp_path / "hub.toml"
    assert run_step("misses", fake_hub(tmp_path, "exit 0"), settings) == []
    assert calls(tmp_path)[-1] == ["open", "misses"]
    failed = fake_hub(tmp_path, 'echo "open misses: 1 of 9 reads failed (usage limit); no count was saved"; exit 2')
    assert run_step("misses", failed, settings) == [
        "hub-misses: exit 2: open misses: 1 of 9 reads failed (usage limit); no count was saved"
    ]


def test_intake_delivers_a_line_for_each_left_due_failure(tmp_path: Path) -> None:
    settings = tmp_path / "hub.toml"
    binary = fake_hub(
        tmp_path,
        'echo "intake: 1 sources left due: exit 1"',
    )
    assert run_step("intake", binary, settings) == [
        "hub-intake: 1 sources left due: exit 1",
    ]


def test_open_is_quiet_unless_the_pass_fails(settings_path: Path) -> None:
    tmp_path = settings_path.parent
    idle = fake_hub(tmp_path, "exit 1")
    assert run_step("open", idle, settings_path) == []
    assert not (tmp_path / "calls.log").exists()

    with settings_path.open("a", encoding="utf-8") as stream:
        stream.write(OPEN_SETTINGS)
    healthy = fake_hub(tmp_path, """echo '{"rewritten": 1, "fallback": 1, "dropped": 0, "failures": []}'""")
    assert run_step("open", healthy, settings_path) == []
    counts = {"dropped": 4, "failures": [["one", "call_failed"], ["two", "bad_reply"], ["three", "call_failed"]]}
    finished = fake_hub(tmp_path, f"echo '{json.dumps(counts)}'")
    assert run_step("open", finished, settings_path) == []
    assert calls(tmp_path) == [["open", "--stats"], ["open", "--stats"]]

    crashed = fake_hub(tmp_path, 'echo "queue unavailable" >&2; exit 1')
    assert run_step("open", crashed, settings_path) == ["hub-open: exit 1: queue unavailable"]
    for output in ("", "{}"):
        unreadable = fake_hub(tmp_path, f"echo '{output}'")
        assert run_step("open", unreadable, settings_path) == ["hub-open: the pass gave no readable counts"]


def test_open_look_saves_usage_while_the_job_stays_quiet(hub: Settings, settings_path: Path) -> None:
    with settings_path.open("a", encoding="utf-8") as stream:
        stream.write(OPEN_SETTINGS)
    usage = {"read": "look", "input_chars": 320}
    counts = {"dropped": 0, "failures": [], "usage": [usage]}
    binary = fake_hub(settings_path.parent, f"echo '{json.dumps(counts)}'")
    assert run_step("open-look", binary, settings_path) == []
    assert calls(settings_path.parent) == [["open", "--look", "--stats"]]
    assert json.loads((hub.state / "open-usage.jsonl").read_text()) == usage


def test_open_look_prints_pass_failures_to_job_stdout(
    settings_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    with settings_path.open("a", encoding="utf-8") as stream:
        stream.write(OPEN_SETTINGS)

    def run(binary: Path, settings: Path, args: tuple[str, ...], timeout_seconds: float) -> CommandResult:
        assert args == ("open", "--look", "--stats")
        counts = {"dropped": 0, "failures": [["look", "busy"], ["item", "check_reader_failed"]]}
        return CommandResult(json.dumps(counts), "", 0, 0)

    monkeypatch.setattr(jobs, "_run", run)
    assert jobs.main(["open-look", "--settings", str(settings_path)]) == 1
    assert capsys.readouterr().out.splitlines() == [
        "hub-open-look: look (busy)",
        "hub-open-look: item (check_reader_failed)",
    ]


def test_nightly_runs_history_afterward_only_with_both_dates(hub: Settings, settings_path: Path) -> None:
    binary = fake_hub(settings_path.parent, """if [ "$3" = nightly ]; then echo '{"calls": 0}'; fi""")
    assert run_step("nightly", binary, settings_path) == []
    with settings_path.open("a", encoding="utf-8") as stream:
        stream.write('\n[history]\ncommand = ["false"]\nsince = "2026-01-01"\n')
    assert run_step("nightly", binary, settings_path) == []
    with settings_path.open("a", encoding="utf-8") as stream:
        stream.write('until = "2026-01-31"\n')
    assert run_step("nightly", binary, settings_path) == []
    assert calls(settings_path.parent) == [["nightly", "--stats"]] * 3 + [["history"]]


def test_nightly_reports_each_failed_history_stretch(hub: Settings, settings_path: Path) -> None:
    with settings_path.open("a", encoding="utf-8") as stream:
        stream.write('\n[history]\ncommand = ["false"]\nsince = "2026-01-01"\nuntil = "2026-01-31"\n')
    binary = fake_hub(
        settings_path.parent,
        """if [ "$3" = nightly ]; then
    echo '{"calls": 1, "failed_calls": 1, "first_failure": "bad_reply"}'
else
    echo 'history: texts:one:2026-01-07 through 2026-01-08: call_failed'
    echo 'history: texts:two:2026-01-30 through 2026-01-31: source_missing'
fi""",
    )
    assert run_step("nightly", binary, settings_path) == [
        "hub-nightly: 1 of 1 calls failed: bad_reply",
        "hub-history: texts:one:2026-01-07 through 2026-01-08: call_failed",
        "hub-history: texts:two:2026-01-30 through 2026-01-31: source_missing",
    ]


def test_a_failed_index_step_is_named_and_embedding_still_runs(tmp_path: Path) -> None:
    healthy = fake_hub(tmp_path, "exit 0")
    assert refresh(healthy, tmp_path / "hub.toml", 30) == ()
    failing = fake_hub(tmp_path, '[ "$3" != index ]')
    assert refresh(failing, tmp_path / "hub.toml", 30) == ("index",)
    assert [call[0] for call in calls(tmp_path)] == ["index", "embed", "index", "embed"]
    assert refresh(tmp_path / "absent", tmp_path / "hub.toml", 30) == ("index", "embed")


def test_health_lines_pass_through_and_a_crash_or_hang_is_one_line(tmp_path: Path) -> None:
    settings = tmp_path / "hub.toml"
    lines = ["hub example: 2 source versions need attention (a, b)", "hub example: 1 scopes have no root subject"]
    body = "\n".join(f"echo '{line}'" for line in lines) + "\nexit 0"
    assert check(fake_hub(tmp_path, body), settings) == (lines, False)
    assert check(fake_hub(tmp_path, "echo boom >&2; exit 2"), settings) == (["hub-health: exit 2: boom"], True)
    hung = check(fake_hub(tmp_path, "sleep 5"), settings, timeout_seconds=0.2)
    assert hung == (["hub-health: the check ran past 0.2 seconds and was stopped"], True)


def run_job(*args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run([str(HUB_JOB), *args], capture_output=True, text=True, env=env, timeout=120, check=False)


def test_the_command_is_silent_on_a_healthy_hub_and_names_a_missing_settings_file(
    hub: Settings, settings_path: Path
) -> None:
    for step in ("health", "index", "watch"):
        result = run_job(step, "--settings", str(settings_path))
        assert (result.returncode, result.stdout) == (0, "")
    missing = run_job("health", env={"PATH": "/usr/bin:/bin"})
    assert (missing.returncode, missing.stdout.startswith("hub-health: no settings file")) == (1, True)


def test_health_findings_print_in_full_on_stdout_and_exit_zero(hub: Settings, settings_path: Path) -> None:
    (hub.root / "stray.md").write_text("left behind", encoding="utf-8")
    result = run_job("health", "--settings", str(settings_path))
    assert (result.returncode, result.stderr) == (0, "")
    revision, finding = result.stdout.splitlines()
    assert revision.startswith("revision ")
    assert finding == "hub example: 1 paths in the hub are not committed (stray.md)"


def test_the_nightly_counts_land_where_the_settings_say(hub: Settings, settings_path: Path, tmp_path: Path) -> None:
    # The librarian command is the only thing a fresh hub needs for a night; nothing is due, so it is never called.
    log = tmp_path / "logs" / "night.jsonl"
    log.parent.mkdir()
    settings_path.write_text(
        settings_path.read_text() + f'[librarian]\ncommand = ["false"]\n[host]\nnight_log = {json.dumps(str(log))}\n',
        encoding="utf-8",
    )
    result = run_job("nightly", "--settings", str(settings_path))
    assert (result.returncode, result.stdout) == (0, "")
    assert "calls" in json.loads(log.read_text().splitlines()[-1])


def test_a_busy_night_reports_one_problem_and_fails(
    hub: Settings, settings_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(LOCK_FD_ENV, raising=False)
    with settings_path.open("a", encoding="utf-8") as stream:
        stream.write('[librarian]\ncommand = ["false"]\n')
    with one_pass(hub) as acquired:
        assert acquired
        result = run_job("nightly", "--settings", str(settings_path))
    assert (result.returncode, result.stdout.splitlines()) == (
        1,
        ["hub-nightly: the pass did not run because the librarian lock was busy"],
    )
    counts = json.loads((hub.state / "nightly.jsonl").read_text(encoding="utf-8"))
    assert counts["busy"] is True


def test_a_busy_intake_exits_quietly(hub: Settings, settings_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(LOCK_FD_ENV, raising=False)
    with settings_path.open("a", encoding="utf-8") as stream:
        stream.write('[librarian]\ncommand = ["false"]\n')
    with one_pass(hub) as acquired:
        assert acquired
        result = run_job("intake", "--settings", str(settings_path))
    assert (result.returncode, result.stdout, result.stderr) == (0, "", "")
