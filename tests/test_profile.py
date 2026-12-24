from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from hubcore.settings import load

PROFILE = Path(__file__).resolve().parents[1] / "profile"
STEPS = (
    "intake",
    "nightly",
    "open",
    "misses",
    "index",
    "health",
    "watch",
    "texts",
    "mail",
    "calendar",
    "rundowns",
    "meetings",
    "notes",
    "sessions",
    "chat",
)


def installed(tmp_path: Path, hub_job: str | None) -> tuple[Path, dict[str, str]]:
    """The profile's scripts copied into a profile folder, with HUB_CORE at a stand-in checkout."""
    home = tmp_path / "profile"
    shutil.copytree(PROFILE / "scripts", home / "scripts")
    core = tmp_path / "core"
    (core / ".venv" / "bin").mkdir(parents=True)
    if hub_job is not None:
        job = core / ".venv" / "bin" / "hub-job"
        job.write_text(f"#!/bin/sh\n{hub_job}\n")
        job.chmod(0o755)
        shutil.copy2(job, job.with_name("hub-texts"))
        shutil.copy2(job, job.with_name("hub-mail"))
        shutil.copy2(job, job.with_name("hub-calendar"))
        shutil.copy2(job, job.with_name("hub-rundowns"))
        shutil.copy2(job, job.with_name("hub-notes"))
        shutil.copy2(job, job.with_name("python"))
        shutil.copy2(job, job.with_name("hermes"))
    return home, {
        "PATH": "/usr/bin:/bin",
        "HOME": str(tmp_path),
        "HUB_CORE": str(core),
        "HERMES_BIN": str(core / ".venv/bin/hermes"),
    }


def test_the_example_settings_load_with_the_core_loader(tmp_path: Path) -> None:
    settings = load(PROFILE / "hub.toml.example")
    assert settings.scopes == ("shared", "scope-a")
    assert settings.librarian.command[0].endswith("/hub-claude")
    assert (settings.reader.records, settings.reader.latest) == (6, 20)
    assert settings.open is None and settings.search.vectors is None

    text = (PROFILE / "hub.toml.example").read_text().replace('# brief = "', '# # brief = "')
    every = tmp_path / "hub.toml"
    every.write_text(re.sub(r"^# (?=\[|\w+ = )", "", text, flags=re.M))
    settings = load(every)
    assert settings.search.vectors is not None
    assert settings.open is not None and settings.open.fallback is not None
    assert settings.history.since is not None and settings.history.until is not None


@pytest.mark.parametrize("step", (*(step for step in STEPS if step != "mail"), "open-look"))
def test_each_shim_runs_its_step_with_the_profiles_settings(tmp_path: Path, step: str) -> None:
    home, env = installed(tmp_path, 'echo "$@"')
    ran = subprocess.run(
        ["/bin/bash", str(home / "scripts" / f"hub-{step}.sh")], env=env, capture_output=True, text=True, check=False
    )
    commands = {
        "texts": ["pull", "file"],
        "intake": ["intake --all"],
        "calendar": [""],
        "rundowns": ["file"],
        "meetings": ["-m hubhost.meetings_job"],
        "notes": [""],
        "sessions": ["-m hubhost.sessions_job"],
        "chat": ["hub-slack"],
    }.get(step, [step])
    settings = home.resolve() / "hub.toml"
    suffix = " --" if step == "chat" else ""
    expected = [f"{command} --settings {settings}{suffix}".lstrip() for command in commands]
    assert (ran.returncode, ran.stdout.splitlines()) == (0, expected)


@pytest.mark.parametrize(("hour", "window"), [("05", " --since 2026-12-13"), ("22", "")])
def test_mail_reads_two_days_until_the_last_run_of_the_day(tmp_path: Path, hour: str, window: str) -> None:
    home, env = installed(tmp_path, 'echo "$@"')
    clock = tmp_path / "clock" / "date"
    clock.parent.mkdir()
    clock.write_text(f'#!/bin/sh\n[ "$1" = +%H ] && echo {hour} || echo 2026-12-13\n')
    clock.chmod(0o755)
    ran = subprocess.run(
        ["/bin/bash", str(home / "scripts/hub-mail.sh")],
        env={**env, "PATH": f"{clock.parent}:{env['PATH']}"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert (ran.returncode, ran.stdout) == (0, f"--settings {home.resolve() / 'hub.toml'}{window}\n")


def test_texts_starts_with_pull_on_every_run_and_reports_step_failures(tmp_path: Path) -> None:
    home, env = installed(
        tmp_path,
        'printf "%s\\n" "$1" >> "$TRACE"\nif [ "$1" = "$FAIL_STEP" ]; then printf "%s failed\\n" "$1"; exit 2; fi',
    )
    trace = tmp_path / "trace"
    script = home / "scripts" / "hub-texts.sh"
    for failure, status, output in (("file", 1, "file failed\n"), ("pull", 1, "pull failed\n"), ("", 0, "")):
        ran = subprocess.run(
            ["/bin/bash", str(script)],
            env={**env, "TRACE": str(trace), "FAIL_STEP": failure},
            capture_output=True,
            text=True,
            check=False,
        )
        assert (ran.returncode, ran.stdout, ran.stderr) == (status, output, "")
    assert trace.read_text().splitlines() == ["pull", "file", "pull", "pull", "file"]


def test_a_shim_without_the_core_says_so_in_one_line(tmp_path: Path) -> None:
    home, env = installed(tmp_path, None)
    ran = subprocess.run(
        ["/bin/bash", str(home / "scripts" / "hub-health.sh")], env=env, capture_output=True, text=True, check=False
    )
    assert ran.returncode == 1
    assert len(ran.stdout.splitlines()) == 1
    assert "did not run" in ran.stdout


def test_every_shipped_job_runs_a_shipped_script_without_an_agent() -> None:
    jobs = json.loads((PROFILE / "cron" / "jobs.json").read_text(encoding="utf-8"))["jobs"]
    assert len(jobs) == 4
    for job in jobs:
        assert job["no_agent"] is True
        assert job["deliver"] == "all"
        assert (PROFILE / "scripts" / job["script"]).is_file()
    schedules = {job["name"]: (job["schedule"]["kind"], job["schedule"]["expr"]) for job in jobs}
    assert schedules == {
        "hub-index": ("cron", "3-59/10 * * * *"),
        "hub-rundowns": ("cron", "0 22 * * *"),
        "hub-health": ("cron", "45 6 * * *"),
        "hub-watch": ("cron", "*/30 * * * *"),
    }
    assert {job["name"] for job in jobs if job.get("enabled") is False} == {"hub-rundowns"}


def test_the_profile_names_no_home_path_or_instance() -> None:
    instance = re.compile(r"/Users/|/home/|~/|/\.hermes|hermes-agent", re.IGNORECASE)
    for path in PROFILE.rglob("*"):
        if path.is_file() and "__pycache__" not in path.parts:
            assert not instance.search(path.read_text(encoding="utf-8")), path
