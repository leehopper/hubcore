"""Execute a scheduled command and report standing problems for Hermes cron."""

from __future__ import annotations

import signal
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path
from types import FrameType

from hubcore import cron
from hubcore.settings import ScheduledJob, Settings
from hubhost import job_runs
from hubhost.process import run_logged

STDOUT_LINES = 20
LINE_CHARS = 512


def run(settings: Settings, job: ScheduledJob, directory: Path) -> int:
    stopped = False

    def stop(_signal: int, _frame: FrameType | None) -> None:
        nonlocal stopped
        stopped = True

    previous = signal.signal(signal.SIGTERM, stop)
    try:
        start = job_runs.stamp()
        job_runs.record(settings.state, job.name, start)
        result = run_logged(job.command, directory, job.timeout, STDOUT_LINES * LINE_CHARS, lambda: stopped)
        lines = tuple(line[:LINE_CHARS] for line in result.stdout.splitlines()[:STDOUT_LINES])
        code = 128 + signal.SIGTERM if stopped else result.exit_code
        record = job_runs.Run(start, job_runs.stamp(), code, result.timed_out and not stopped, lines, stopped=stopped)
        job_runs.record(settings.state, job.name, start, record)
        return code
    finally:
        signal.signal(signal.SIGTERM, previous)


def _problems(
    jobs: tuple[ScheduledJob, ...], now: datetime, recorded: dict[str, job_runs.JobRuns]
) -> dict[str, set[str]]:
    zone = cron.machine_timezone()
    scheduled = {job.name for job in jobs}
    lines: dict[str, set[str]] = defaultdict(set)
    for name, runs in recorded.items():
        failures = runs.pending_failures
        if name in scheduled and runs.last_run is not None and runs.last_run.end > runs.last_good:
            # The latest failure is still standing after its pending report is consumed.
            failures = (*failures, runs.last_run)
        for failure in failures:
            lines[name].update(f"failed: {problem}" for problem in failure.problems())
    for job in jobs:
        runs = recorded.get(job.name, job_runs.JobRuns())
        started = datetime.fromisoformat(runs.last_started) if runs.last_started else None
        last = runs.last_run
        if started is not None and (last is None or started > datetime.fromisoformat(last.start)):
            if (now - started).total_seconds() > job.timeout:
                lines[job.name].add(f"run started at {runs.last_started} has no result after its timeout")
            continue
        last_good = f"(last good run {runs.last_good or 'never'})"
        cutoff = now - timedelta(minutes=2) if cron.every_minute(job.cron) else cron.two_slots_ago(job.cron, now, zone)
        last_active = max(runs.last_loaded, runs.last_started, runs.last_finished)
        if not last_active or datetime.fromisoformat(last_active) < cutoff:
            lines[job.name].add(f"missed two scheduled periods {last_good}")
    return lines


def watch(settings: Settings, now: datetime) -> list[str]:
    schedule = settings.schedule
    if schedule is None:
        return []
    return job_runs.take_reports(settings.state, now, lambda recorded: _problems(schedule.jobs, now, recorded))
