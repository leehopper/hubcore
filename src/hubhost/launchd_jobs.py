"""Render and reconcile per-user launchd definitions for hub jobs."""

from __future__ import annotations

import fcntl
import os
import plistlib
import shutil
import subprocess
from collections.abc import Sequence
from pathlib import Path

from hubcore import cron
from hubcore.settings import Schedule, ScheduledJob, Settings, SettingsError, valid_job_name
from hubhost import job_runs
from hubhost.vault_commit import write_file


def select(schedule: Schedule | None, names: Sequence[str]) -> tuple[ScheduledJob, ...]:
    if schedule is None:
        raise SettingsError("configure [schedule] in settings")
    if not names:
        return schedule.jobs
    jobs = {job.name: job for job in schedule.jobs}
    unknown = [name for name in names if name not in jobs]
    if unknown:
        raise SettingsError(f"unknown scheduled job {unknown[0]!r}")
    return tuple(jobs[name] for name in dict.fromkeys(names))


def definition(label: str, schedule: Schedule, job: ScheduledJob, settings: Path, entry: Path, log: Path) -> bytes:
    path = os.pathsep.join(dict.fromkeys(str(directory) for directory in (entry.parent, *schedule.search_path)))
    if job.credentials:
        hermes = shutil.which("hermes", path=path)
        if hermes is None:
            raise SettingsError(f"{job.name}: hermes is missing from the launchd PATH")
        argv = [str(Path(hermes).absolute()), "-p", schedule.profile, "hub-run", job.name]
        if settings != schedule.profile_home / "hub.toml":
            argv.extend(("--settings", str(settings)))
    else:
        argv = [str(entry), "run", job.name, "--settings", str(settings)]
    values = {
        "Label": label,
        "ProgramArguments": argv,
        "WorkingDirectory": str(settings.parent),
        "EnvironmentVariables": {"PATH": path, "HERMES_HOME": str(schedule.profile_home)},
        "StandardOutPath": str(log),
        "StandardErrorPath": str(log),
    }
    # launchd holds StartInterval jobs, but not calendar ones, after a macOS restart that never finishes.
    return plistlib.dumps({**values, "StartCalendarInterval": cron.calendar_entries(job.cron)})


def launchctl(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["/bin/launchctl", *args], capture_output=True, text=True, timeout=30, check=False)


def _change(*args: str) -> None:
    result = launchctl(*args)
    if result.returncode:
        message = " ".join(result.stderr.split()) or f"exit {result.returncode}"
        raise OSError(f"launchctl {' '.join(args)}: {message}")


def _load(path: Path, contents: bytes, log: Path, domain: str, service: str) -> bool:
    try:
        previous = path.read_bytes()
    except FileNotFoundError:
        previous = None
    active = launchctl("print", service).returncode == 0
    if active and previous == contents:
        return False
    log.parent.mkdir(parents=True, exist_ok=True)
    if active:
        _change("bootout", service)
    try:
        if previous != contents:
            write_file(path, contents)
        _change("bootstrap", domain, str(path))
    except (OSError, subprocess.SubprocessError) as error:
        try:
            if previous is None:
                path.unlink(missing_ok=True)
            elif previous != contents:
                write_file(path, previous)
            if active and previous is not None:
                _change("bootstrap", domain, str(path))
        except (OSError, subprocess.SubprocessError) as rollback:
            raise OSError(f"{error}; restoring {service} failed: {rollback}") from error
        raise
    return True


def manage(
    settings: Settings, path: Path, entry: Path, action: str, names: Sequence[str], *, dry_run: bool = False
) -> None:
    if action not in {"render", "load", "unload"}:
        raise ValueError(f"unknown schedule action {action!r}")
    if action == "unload" and not names:
        raise ValueError("schedule unload requires at least one job name")
    schedule = settings.schedule
    if schedule is None:
        raise SettingsError("configure [schedule] in settings")
    selected: dict[str, ScheduledJob | None]
    if action == "unload":
        for name in names:
            if not valid_job_name(name):
                raise SettingsError(f"invalid scheduled job name {name!r}")
        selected = dict.fromkeys(names)
    else:
        selected = {job.name: job for job in select(schedule, names)}
    staging = settings.state / "job-schedule"
    agents = Path.home() / "Library/LaunchAgents"
    domain = f"gui/{os.getuid()}"
    for name, job in selected.items():
        label = f"{schedule.label_prefix}.{settings.name}.{name}"
        destination = (staging if action == "render" else agents) / f"{label}.plist"
        log = schedule.profile_home / "logs" / f"{label}.log"
        contents = definition(label, schedule, job, path, entry, log) if job is not None else b""
        service = f"{domain}/{label}"
        if dry_run:
            print(f"{action} {service} ({destination})")
            continue
        staging.mkdir(parents=True, exist_ok=True)
        with (staging / ".lock").open("a+b") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            if action == "render":
                write_file(destination, contents)
            elif action == "load":
                if _load(destination, contents, log, domain, service):
                    job_runs.record_load(settings.state, name, job_runs.stamp())
            else:
                if launchctl("print", service).returncode == 0:
                    _change("bootout", service)
                destination.unlink(missing_ok=True)
