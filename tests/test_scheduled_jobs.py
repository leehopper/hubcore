from __future__ import annotations

import json
import os
import plistlib
import select
import shutil
import signal
import subprocess
import sys
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from hubcore import cron, settings
from hubcore.settings import Settings
from hubhost import job_runs, jobs, launchd_jobs

SCHEDULE = """
[schedule]
label_prefix = "org.example"
profile = "example-hub"

[[schedule.jobs]]
name = "capture"
cron = "* * * * *"
command = ["capture.sh"]
timeout = 1
credentials = false
"""
CREDENTIAL_JOB = """
[[schedule.jobs]]
name = "roster"
cron = "30 7,19 * * mon-fri"
command = ["roster.sh"]
credentials = true
"""


@pytest.fixture
def scheduled(settings_path: Path) -> Path:
    with settings_path.open("a") as stream:
        stream.write(SCHEDULE)
    return settings_path


def job(path: Path, *args: str) -> int:
    return jobs.main([*args, "--settings", str(path)])


@pytest.fixture
def watch_at(scheduled: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]):
    def watch(now: datetime) -> list[str]:
        monkeypatch.setattr(jobs, "datetime", SimpleNamespace(now=lambda _zone: now))
        capsys.readouterr()
        assert job(scheduled, "watch") == 0
        return capsys.readouterr().out.splitlines()

    return watch


def finish(state: Path, name: str, now: datetime, *lines: str) -> None:
    stamp = now.isoformat(timespec="microseconds")
    job_runs.record(state, name, stamp, job_runs.Run(stamp, stamp, 0, False, lines))


def script(path: Path, body: str) -> None:
    executable = path.parent / "scripts/capture.sh"
    executable.parent.mkdir(exist_ok=True)
    executable.write_text(f"#!/bin/sh\n{body}\n")
    executable.chmod(0o755)


def test_render_is_independent_of_the_callers_path(scheduled: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = scheduled.parent / "home"
    local_bin = home / ".local/bin"
    local_bin.mkdir(parents=True)
    hermes = local_bin / "hermes"
    hermes.write_text("#!/bin/sh\nexit 99\n")
    hermes.chmod(0o755)
    monkeypatch.setenv("HOME", str(home))
    scheduled.write_text(scheduled.read_text() + CREDENTIAL_JOB)
    staging = settings.load(scheduled).state / "job-schedule"

    monkeypatch.setenv("PATH", f"/caller-one/bin:{local_bin}")
    assert job(scheduled, "schedule", "render") == 0
    first = {path.name: path.read_bytes() for path in staging.glob("*.plist")}
    assert len(first) == 2
    monkeypatch.setenv("PATH", "/caller-two/bin")
    assert job(scheduled, "schedule", "render") == 0
    assert {path.name: path.read_bytes() for path in staging.glob("*.plist")} == first

    expected_path = f"{Path(sys.executable).parent}:{local_bin}:/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin"
    assert all(plistlib.loads(value)["EnvironmentVariables"]["PATH"] == expected_path for value in first.values())
    roster = plistlib.loads(first["org.example.example.roster.plist"])
    assert roster["ProgramArguments"][0] == str(hermes)


def test_render_writes_lintable_plists_with_the_renderer_environment(
    scheduled: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plutil = shutil.which("plutil")
    if not plutil or sys.platform != "darwin":
        pytest.skip("macOS plutil is required")
    home = scheduled.parent / "profile & logs"
    renamed = home / "hub.toml"
    home.mkdir()
    renamed.write_text(
        scheduled.read_text().replace("[schedule]", '[schedule]\npath = ["~/profile & logs"]') + CREDENTIAL_JOB
    )
    hermes = home / "hermes"
    hermes.write_text("#!/bin/sh\nexit 99\n")
    hermes.chmod(0o755)
    monkeypatch.setenv("HOME", str(scheduled.parent))
    monkeypatch.setenv("PATH", "/caller/bin")

    assert job(renamed, "schedule", "render") == 0
    files = sorted((settings.load(renamed).state / "job-schedule").glob("*.plist"))
    assert len(files) == 2
    subprocess.run([plutil, "-lint", *map(str, files)], check=True, capture_output=True)
    capture, roster = (plistlib.loads(file.read_bytes()) for file in files)
    binary = Path(sys.executable).with_name("hub-job")
    assert capture["Label"] == "org.example.example.capture"
    assert capture["ProgramArguments"] == [str(binary), "run", "capture", "--settings", str(renamed)]
    assert capture["EnvironmentVariables"] == {"PATH": f"{binary.parent}:{home}", "HERMES_HOME": str(home)}
    log = str(home / "logs/org.example.example.capture.log")
    assert capture["StandardOutPath"] == capture["StandardErrorPath"] == log
    assert capture["StartCalendarInterval"] == [{}] and "StartInterval" not in capture
    assert roster["ProgramArguments"] == [str(hermes), "-p", "example-hub", "hub-run", "roster"]
    assert roster["StartCalendarInterval"] == [
        {"Minute": 30, "Hour": hour, "Weekday": weekday} for hour in (7, 19) for weekday in range(1, 6)
    ]


def test_schedule_load_is_idempotent_and_unload_works_after_row_removal(
    scheduled: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    calls: list[tuple[str, ...]] = []
    active = set()
    domain = f"gui/{os.getuid()}"
    service = f"{domain}/org.example.example.capture"
    home = tmp_path / "home"
    target = home / "Library/LaunchAgents/org.example.example.capture.plist"
    monkeypatch.setenv("HOME", str(home))
    reject_change = False

    def fake_launchctl(*args: str) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        verb, name, *paths = args
        if verb == "bootstrap":
            assert paths == [str(target)] and target.is_file()
            if reject_change and target.read_bytes() != original:
                return subprocess.CompletedProcess(args, 1, "", "definition refused")
            active.add(service)
        elif verb == "bootout":
            active.remove(name)
        code = int(verb == "print" and name not in active)
        return subprocess.CompletedProcess(args, code, "", "")

    monkeypatch.setattr(launchd_jobs, "launchctl", fake_launchctl)
    for action, names in (("render", ()), ("load", ("capture",)), ("unload", ("capture",))):
        assert job(scheduled, "schedule", action, "--dry-run", *names) == 0
        assert f"{action} {service}" in capsys.readouterr().out
    assert calls == [] and not home.exists() and not settings.load(scheduled).state.exists()
    assert job(scheduled, "schedule", "load", "capture") == 0
    assert calls == [("print", service), ("bootstrap", domain, str(target))]
    original = target.read_bytes()
    calls.clear()
    monkeypatch.setenv("PATH", "/different-caller/bin")
    assert job(scheduled, "schedule", "load") == 0
    assert calls == [("print", service)]
    scheduled.write_text(scheduled.read_text().replace("* * * * *", "*/5 * * * *"))
    assert job(scheduled, "schedule", "render") == 0
    assert target.read_bytes() == original
    reject_change = True
    calls.clear()
    assert job(scheduled, "schedule", "load", "capture") == 1
    assert "definition refused" in capsys.readouterr().out
    assert calls == [
        ("print", service),
        ("bootout", service),
        ("bootstrap", domain, str(target)),
        ("bootstrap", domain, str(target)),
    ]
    assert target.read_bytes() == original and service in active

    reject_change = False
    calls.clear()
    assert job(scheduled, "schedule", "load", "capture") == 0
    assert calls == [("print", service), ("bootout", service), ("bootstrap", domain, str(target))]
    assert "StartCalendarInterval" in plistlib.loads(target.read_bytes())
    calls.clear()
    scheduled.write_text(scheduled.read_text().split("[[schedule.jobs]]", 1)[0])
    assert job(scheduled, "schedule", "unload", "capture") == 0
    assert calls == [("print", service), ("bootout", service)] and not target.exists()


def test_watch_counts_missed_slots_from_a_successful_load(
    scheduled: Path, monkeypatch: pytest.MonkeyPatch, watch_at
) -> None:
    loaded_at = datetime(2026, 12, 9, 12, tzinfo=UTC)
    clock = [loaded_at]
    monkeypatch.setattr(job_runs, "stamp", lambda: clock[0].isoformat(timespec="microseconds"))
    home = scheduled.parent / "home"
    monkeypatch.setenv("HOME", str(home))
    active = set()

    def fake_launchctl(*args: str) -> subprocess.CompletedProcess[str]:
        if args[0] == "bootstrap":
            active.add(f"{args[1]}/org.example.example.capture")
        return subprocess.CompletedProcess(args, int(args[0] == "print" and args[1] not in active), "", "")

    monkeypatch.setattr(launchd_jobs, "launchctl", fake_launchctl)
    assert job(scheduled, "schedule", "load", "capture") == 0
    assert watch_at(loaded_at + timedelta(minutes=1)) == []
    clock[0] += timedelta(minutes=3)
    assert job(scheduled, "schedule", "load", "capture") == 0
    assert watch_at(clock[0]) == ["capture missed two scheduled periods (last good run never)"]


def test_run_records_exit_status_capped_stdout_and_logs_full_output(
    scheduled: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    script(scheduled, 'for n in $(/usr/bin/seq 35); do echo "problem $n"; done\necho stderr >&2\nexit 42')
    assert job(scheduled, "run", "capture") == 42
    out, err = capfd.readouterr()
    assert out.splitlines()[-1] == "problem 35" and err == "stderr\n"
    state = settings.load(scheduled).state
    entry = job_runs.read(state)["capture"]
    run = entry.last_run
    assert run is not None and run.exit_code == 42 and not run.timed_out
    assert run.start == entry.last_started and run.start <= run.end and not entry.last_good
    assert run.stdout == tuple(f"problem {n}" for n in range(1, 21))


def test_timeout_keeps_stdout_and_returns_124(scheduled: Path, capfd: pytest.CaptureFixture[str]) -> None:
    scheduled.write_text(scheduled.read_text().replace("timeout = 1", "timeout = 5"))
    script(scheduled, "echo started; sleep 30; echo finished")
    assert job(scheduled, "run", "capture") == 124
    result = job_runs.read(settings.load(scheduled).state)["capture"].last_run
    assert result is not None and (result.exit_code, result.timed_out, result.stdout) == (124, True, ("started",))
    assert capfd.readouterr().out == "started\n"


def test_sigterm_stops_the_child_group_and_records_the_run(scheduled: Path, watch_at) -> None:
    scheduled.write_text(scheduled.read_text().replace("timeout = 1", "timeout = 30"))
    script(
        scheduled,
        '''trap 'wait "$worker"; echo stopped > stopped; exit 0' TERM
sleep 60 &
worker=$!
echo "$$"
wait "$worker"''',
    )
    entry = Path(sys.executable).with_name("hub-job")
    process = subprocess.Popen(
        [str(entry), "run", "capture", "--settings", str(scheduled)], stdout=subprocess.PIPE, text=True
    )
    assert process.stdout is not None
    group = None
    finished = False
    try:
        ready, _, _ = select.select([process.stdout], [], [], 5)
        assert ready
        group = int(process.stdout.readline())
        process.terminate()
        process.communicate(timeout=8)
        assert process.returncode == 128 + signal.SIGTERM
        assert (scheduled.parent / "stopped").read_text() == "stopped\n"
        with pytest.raises(ProcessLookupError):
            os.killpg(group, 0)
        finished = True
    finally:
        if not finished:
            if group is not None:
                with suppress(ProcessLookupError):
                    os.killpg(group, signal.SIGKILL)
            if process.poll() is None:
                process.kill()
            process.communicate(timeout=5)
    result = job_runs.read(settings.load(scheduled).state)["capture"].last_run
    assert result is not None and (result.exit_code, result.stopped, result.timed_out) == (143, True, False)
    assert watch_at(datetime.now(UTC)) == ["capture failed: stopped"]


@pytest.mark.parametrize("previous_failure", [False, True])
def test_watch_gives_an_unfinished_run_its_full_timeout(scheduled: Path, previous_failure: bool, watch_at) -> None:
    scheduled.write_text(scheduled.read_text().replace("timeout = 1", "timeout = 300"))
    loaded = settings.load(scheduled)
    start = datetime(2026, 12, 9, 12, tzinfo=UTC)
    started = start.isoformat(timespec="microseconds")
    if previous_failure:
        previous_start = (start - timedelta(minutes=1)).isoformat(timespec="microseconds")
        previous_end = (start - timedelta(seconds=30)).isoformat(timespec="microseconds")
        job_runs.record(
            loaded.state, "capture", previous_start, job_runs.Run(previous_start, previous_end, 1, False, ())
        )
        assert watch_at(start) == ["capture failed: exit 1"]
    job_runs.record(loaded.state, "capture", started)

    assert watch_at(start + timedelta(minutes=3)) == []
    assert watch_at(start + timedelta(minutes=5)) == []
    overdue = f"capture run started at {started} has no result after its timeout"
    assert watch_at(start + timedelta(minutes=6)) == [overdue]
    assert watch_at(start + timedelta(hours=2)) == []


def test_watch_takes_distinct_failures_even_after_quiet_runs(
    scheduled: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    for messages in (("guest unavailable", "index unavailable"), ("index unavailable", "guest unavailable")):
        script(scheduled, "\n".join(f"echo '{message}'" for message in messages))
        assert job(scheduled, "run", "capture") == 0
    script(scheduled, "exit 0")
    assert job(scheduled, "run", "capture") == 0
    capsys.readouterr()
    assert job(scheduled, "watch") == 0
    assert capsys.readouterr().out.splitlines() == [
        "capture failed: guest unavailable",
        "capture failed: index unavailable",
    ]
    assert job(scheduled, "watch") == 0
    assert capsys.readouterr().out == ""


def test_watch_uses_the_jobs_stdout_for_an_exit_one(scheduled: Path, capfd: pytest.CaptureFixture[str]) -> None:
    script(scheduled, "echo 'refresh failed'; exit 1")
    assert job(scheduled, "run", "capture") == 1
    capfd.readouterr()
    assert job(scheduled, "watch") == 0
    assert capfd.readouterr().out == "capture failed: refresh failed\n"


def test_watch_repeats_a_standing_problem_after_24_hours(scheduled: Path, watch_at) -> None:
    scheduled.write_text(scheduled.read_text().replace("* * * * *", "0 9 * * *"))
    state = settings.load(scheduled).state
    now = datetime(2026, 12, 9, 12, tzinfo=UTC)
    finish(state, "capture", now, "2 of 9 sources failed after 3.5 seconds at 10:02")
    assert watch_at(now) == ["capture failed: 2 of 9 sources failed after 3.5 seconds at 10:02"]

    changed = "11 of 12 sources failed after 4 seconds at 12:25"
    finish(state, "capture", now + timedelta(minutes=30), changed)
    assert watch_at(now + timedelta(minutes=30)) == []
    assert watch_at(now + timedelta(hours=23, minutes=59)) == []
    assert watch_at(now + timedelta(hours=24)) == [f"capture failed: {changed}"]
    assert watch_at(now + timedelta(hours=24, minutes=30)) == []


def test_watch_reports_the_same_problem_again_after_a_good_run(scheduled: Path, watch_at) -> None:
    state = settings.load(scheduled).state
    now = datetime(2026, 12, 9, 12, tzinfo=UTC)
    problem = "source unavailable"
    finish(state, "capture", now, problem)
    assert watch_at(now) == [f"capture failed: {problem}"]
    finish(state, "capture", now + timedelta(seconds=30))
    finish(state, "capture", now + timedelta(minutes=1), problem)
    assert watch_at(now + timedelta(minutes=1)) == [f"capture failed: {problem}"]


def test_watch_reports_a_second_jobs_problem_while_the_first_is_held(scheduled: Path, watch_at) -> None:
    scheduled.write_text(scheduled.read_text() + CREDENTIAL_JOB)
    state = settings.load(scheduled).state
    now = datetime(2026, 12, 9, 12, tzinfo=UTC)
    problem = "x" * 250 + " source unavailable"
    finish(state, "roster", now)
    finish(state, "capture", now, problem)
    assert watch_at(now) == [f"capture failed: {problem}"]

    later = now + timedelta(minutes=1)
    finish(state, "capture", later, problem)
    finish(state, "roster", later, problem)
    assert watch_at(later) == [f"roster failed: {problem}"]


def test_watch_loads_a_state_file_from_before_alert_tracking(scheduled: Path, watch_at) -> None:
    state = settings.load(scheduled).state
    now = datetime(2026, 12, 9, 12, tzinfo=UTC)
    stamp = now.isoformat(timespec="microseconds")
    run = {"start": stamp, "end": stamp, "exit_code": 2, "timed_out": False, "stdout": ["source busy"]}
    state.mkdir()
    (state / "job-runs.json").write_text(
        json.dumps({"capture": {"last_started": stamp, "last_good": "", "last_run": run, "pending_failures": [run]}})
    )
    assert watch_at(now) == ["capture failed: exit 2", "capture failed: source busy"]
    assert watch_at(now) == []


def test_watch_exits_one_when_it_cannot_read_job_state(scheduled: Path, capsys: pytest.CaptureFixture[str]) -> None:
    state = settings.load(scheduled).state
    state.mkdir()
    (state / "job-runs.json").write_text("{")
    assert job(scheduled, "watch") == 1
    assert capsys.readouterr().out.startswith("hub-watch: ")


def test_watch_uses_the_machine_zone_for_calendar_slots(
    scheduled: Path, monkeypatch: pytest.MonkeyPatch, watch_at
) -> None:
    scheduled.write_text(scheduled.read_text().replace("* * * * *", "0 9 * * *"))
    loaded = settings.load(scheduled)
    assert loaded.timezone.key == "Etc/UTC"
    stamp = datetime(2026, 12, 7, 17, tzinfo=UTC).isoformat(timespec="microseconds")
    job_runs.record(loaded.state, "capture", stamp, job_runs.Run(stamp, stamp, 0, False, ()))
    now = datetime(2026, 12, 9, 13, tzinfo=UTC)
    monkeypatch.setattr(cron, "machine_timezone", lambda: ZoneInfo("America/New_York"))
    assert watch_at(now) == []
    monkeypatch.setattr(cron, "machine_timezone", lambda: ZoneInfo("Etc/UTC"))
    assert watch_at(now) == [f"capture missed two scheduled periods (last good run {stamp})"]


def test_watch_counts_missed_slots_from_a_long_runs_finish(scheduled: Path, watch_at) -> None:
    loaded = settings.load(scheduled)
    start = datetime(2026, 12, 9, 12, tzinfo=UTC)
    finish = start + timedelta(minutes=20)
    start_stamp = start.isoformat(timespec="microseconds")
    finish_stamp = finish.isoformat(timespec="microseconds")
    job_runs.record(loaded.state, "capture", start_stamp, job_runs.Run(start_stamp, finish_stamp, 0, False, ()))
    assert watch_at(finish + timedelta(minutes=1)) == []
    assert watch_at(finish + timedelta(minutes=3)) == [
        f"capture missed two scheduled periods (last good run {finish_stamp})"
    ]


def test_watch_reports_only_scheduled_jobs(hub: Settings, scheduled: Path, capsys: pytest.CaptureFixture[str]) -> None:
    with scheduled.open("a") as stream:
        stream.write('\n[health.gaps]\nmessages = "2d"\n')
    capsys.readouterr()
    assert job(scheduled, "watch") == 0
    assert capsys.readouterr().out.splitlines() == ["capture missed two scheduled periods (last good run never)"]
