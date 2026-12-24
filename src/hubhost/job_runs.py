"""Schedule activity and pending failures for a hub's jobs."""

from __future__ import annotations

import fcntl
import json
import re
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path

from hubhost.process import clean
from hubhost.vault_commit import write_file

PENDING_LIMIT = 32
REPORT_INTERVAL = timedelta(hours=24)


@dataclass(frozen=True)
class Run:
    start: str
    end: str
    exit_code: int
    timed_out: bool
    stdout: tuple[str, ...]
    stopped: bool = False

    def problems(self) -> tuple[str, ...]:
        if self.stopped:
            return ("stopped",)
        if self.timed_out:
            return ("timed out",)
        lines = sorted({clean(line) or "blank stdout line" for line in self.stdout})
        if self.exit_code and (self.exit_code != 1 or not lines):
            lines.insert(0, f"exit {self.exit_code}")
        return tuple(lines)


@dataclass(frozen=True)
class JobRuns:
    last_started: str = ""
    last_good: str = ""
    last_run: Run | None = None
    last_loaded: str = ""
    last_finished: str = ""
    pending_failures: tuple[Run, ...] = ()
    last_reported: dict[str, str] = field(default_factory=dict)


def _decode(row: dict) -> Run:
    return Run(**{**row, "stdout": tuple(row["stdout"])})


def read(state: Path) -> dict[str, JobRuns]:
    try:
        data = json.loads((state / "job-runs.json").read_bytes())
    except FileNotFoundError:
        return {}
    entries = {}
    for name, entry in data.items():
        last = _decode(entry["last_run"]) if entry["last_run"] is not None else None
        # Older records only kept the latest result. Carry a failure forward on upgrade.
        pending = (last,) if last is not None and last.problems() else ()
        if "pending_failures" in entry:
            pending = tuple(_decode(run) for run in entry["pending_failures"])
        entries[name] = JobRuns(
            last_started=entry["last_started"],
            last_good=entry["last_good"],
            last_run=last,
            last_loaded=entry.get("last_loaded", ""),
            last_finished=entry.get("last_finished", last.end if last is not None else ""),
            pending_failures=pending,
            last_reported=entry.get("last_reported", {}),
        )
    return entries


def stamp() -> str:
    return datetime.now(UTC).isoformat(timespec="microseconds")


@contextmanager
def _locked(state: Path) -> Iterator[dict[str, JobRuns]]:
    state.mkdir(parents=True, exist_ok=True)
    with (state / "job-runs.lock").open("a+b") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield read(state)


def _write(state: Path, entries: dict[str, JobRuns]) -> None:
    payload = json.dumps({job: asdict(entry) for job, entry in entries.items()}, indent=2, sort_keys=True)
    write_file(state / "job-runs.json", (payload + "\n").encode())


def record_load(state: Path, name: str, loaded: str) -> None:
    with _locked(state) as entries:
        prior = entries.get(name, JobRuns())
        entries[name] = replace(prior, last_loaded=max(prior.last_loaded, loaded))
        _write(state, entries)


def record(state: Path, name: str, start: str, run: Run | None = None) -> None:
    with _locked(state) as entries:
        prior = entries.get(name, JobRuns())
        updated = replace(prior, last_started=max(prior.last_started, start))
        if run is not None:
            updated = replace(updated, last_finished=max(prior.last_finished, run.end))
            problems = run.problems()
            if not problems:
                updated = replace(updated, last_good=max(updated.last_good, run.end))
            elif all(failure.problems() != problems for failure in prior.pending_failures):
                updated = replace(updated, pending_failures=(*prior.pending_failures, run)[-PENDING_LIMIT:])
            if prior.last_run is None or prior.last_run.start <= run.start:
                updated = replace(updated, last_run=run)
        entries[name] = updated
        _write(state, entries)


def take_reports(
    state: Path, now: datetime, problems: Callable[[dict[str, JobRuns]], dict[str, set[str]]]
) -> list[str]:
    """Select due reports and consume pending failures in one locked update."""
    cutoff = now - REPORT_INTERVAL
    stamp = now.isoformat(timespec="microseconds")
    with _locked(state) as entries:
        findings = problems(entries)
        reports = []
        updated = {}
        for name in entries.keys() | findings.keys():
            entry = entries.get(name, JobRuns())
            last_good = datetime.fromisoformat(entry.last_good) if entry.last_good else None
            reported = {}
            for key, value in entry.last_reported.items():
                at = datetime.fromisoformat(value)
                if at > cutoff and (last_good is None or at >= last_good):
                    reported[key] = value
            for problem in sorted(findings.get(name, ())):
                normalized = re.sub(r"\d+(?:[.,]\d+)*", "#", problem)
                key = sha256(normalized.encode()).hexdigest()
                if key not in reported:
                    reports.append(f"{name} {problem}")
                    reported[key] = stamp
            updated[name] = replace(entry, pending_failures=(), last_reported=reported)
        if updated != entries:
            _write(state, updated)
        return sorted(reports)
