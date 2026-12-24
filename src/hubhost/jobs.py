"""`hub-job`: a hub's scheduled steps for any settings file.

Watch and health print findings for the scheduler to deliver and exit 0. They print nothing when
there is nothing to report and exit 1 if the check itself fails. Other steps keep their own exit
codes and time bounds.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path

from hubcore.settings import Settings, SettingsError, load
from hubhost import launchd_jobs, scheduled_runs
from hubhost.process import CommandResult, run_process

# Launchd runs one intake pass at a time. Give slow batches time to drain even when a writer
# handles two sources at a time. Each writer call has its own configured timeout.
INTAKE_LIMIT = 18
INTAKE_SECONDS = 1800
# The nightly pass is asked for its counts: a healthy night prints nothing, so without them
# nobody can tell a night that decided nothing from one that never looked.
STEPS = {
    "intake": ("intake", "--limit", str(INTAKE_LIMIT)),
    "nightly": ("nightly", "--stats"),
    "sample": ("sample",),
    "misses": ("open", "misses"),
}
# The weekly sample runs its judge calls a few at a time.
# The nightly pass decides every topic that gained a record that day in one go; a backlog read can
# touch hundreds of topics, and a stopped night leaves all of them due again.
SAMPLE_SECONDS = 1800
NIGHTLY_SECONDS = 1800
# The first open read and a history backfill can each cover months of conversations.
OPEN_SECONDS = 7200
# A week of messages is read whole, a few conversations at a time.
MISSES_SECONDS = 7200
HISTORY_SECONDS = 7200
INDEX_STEPS = ("index", "embed")
INDEX_SECONDS = 3000
# The check reads the hub's pages and the queue, so a check stuck past this bound is stopped and reported.
CHECK_SECONDS = 240


def night_counts(said: str, log: Path | None) -> str:
    """Keep the night's counts for a reader and report problems with the pass or its counts."""
    try:
        counts = json.loads(said)
        failed, calls = int(counts.get("failed_calls", 0)), int(counts.get("calls", 0))
    except (ValueError, TypeError, AttributeError):
        return f"hub-nightly: the pass gave no readable counts: {said[-200:]}"
    why = " ".join(str(counts.get("first_failure") or "").split())[:200]
    problems = [f"{failed} of {calls} calls failed: {why}"] if failed else []
    if counts.get("busy"):
        problems.append("the pass did not run because the librarian lock was busy")
    if log is not None:
        at = datetime.now().astimezone().isoformat(timespec="seconds")
        try:
            with log.open("a", encoding="utf-8") as lines:
                lines.write(json.dumps({"at": at, **counts}, sort_keys=True) + "\n")
        except OSError as error:
            # The counts are the only record of the night, so losing them is worth a line.
            problems.append(f"the night's counts were not saved ({type(error).__name__}): {said[-200:]}")
    return f"hub-nightly: {'; '.join(problems)}" if problems else ""


def run_pass(
    binary: Path,
    settings: Path,
    step: str,
    timeout_seconds: float = INTAKE_SECONDS,
    night_log: Path | None = None,
    *,
    full_intake: bool = False,
) -> str:
    """Run one librarian pass and return its operator lines separated by newlines."""
    args = ("intake",) if step == "intake" and full_intake else STEPS[step]
    result = _run(binary, settings, args, timeout_seconds)
    if problem := _pass_problem(step, result, timeout_seconds):
        return problem
    if step == "nightly":
        # The counts are the last line of stdout; a warning on stderr is not a broken night.
        return night_counts((result.stdout.strip().splitlines() or [""])[-1], night_log)
    if step == "intake":
        return "\n".join(f"hub-{line.strip()}" for line in (result.stdout + result.stderr).splitlines() if line.strip())
    # The core prints only when something needs a reader.
    said = " ".join((result.stdout + " " + result.stderr).split())
    return f"hub-{said}" if said else ""


def _run(binary: Path, settings: Path, args: tuple[str, ...], timeout_seconds: float) -> CommandResult:
    command = [str(binary), "--settings", str(settings), *args]
    return run_process(command, settings.parent, "", os.environ, timeout_seconds)


def _pass_problem(step: str, result: CommandResult, timeout_seconds: float) -> str:
    if result.timed_out:
        return f"hub-{step}: the pass ran past {timeout_seconds:g} seconds and was stopped; its work stays due"
    if result.exit_code:
        said = " ".join((result.stdout + " " + result.stderr).split())
        return f"hub-{step}: exit {result.exit_code}: {said[-300:]}"
    return ""


def _run_open(binary: Path, settings: Path, state: Path, *, look: bool = False) -> list[str]:
    step = "open-look" if look else "open"
    args = ("open", "--look", "--stats") if look else ("open", "--stats")
    result = _run(binary, settings, args, OPEN_SECONDS)
    if problem := _pass_problem(step, result, OPEN_SECONDS):
        return [problem]
    try:
        counts = json.loads(result.stdout)
    except json.JSONDecodeError:
        counts = None
    if (
        not isinstance(counts, dict)
        or type(counts.get("dropped")) is not int
        or not isinstance(counts.get("failures"), list)
    ):
        return [f"hub-{step}: the pass gave no readable counts"]
    # Health alerts when a conversation stays due past the waiting threshold.
    problems = [f"hub-{step}: {name} ({code})" for name, code in counts["failures"]] if look else []
    if usage := counts.get("usage"):
        try:
            with (state / "open-usage.jsonl").open("a", encoding="utf-8") as log:
                log.write("".join(json.dumps(row) + "\n" for row in usage))
        except OSError as error:
            problems.append(f"hub-{step}: usage log could not be saved ({type(error).__name__})")
    return problems


def _run_history(binary: Path, settings: Path) -> list[str]:
    result = _run(binary, settings, ("history",), HISTORY_SECONDS)
    if problem := _pass_problem("history", result, HISTORY_SECONDS):
        return [problem]
    return [f"hub-{line}" for line in result.stdout.splitlines() if line.strip()]


def refresh(binary: Path, settings: Path, timeout_seconds: float = INDEX_SECONDS) -> tuple[str, ...]:
    """Run every index step, even after a failure, and return the steps that failed."""
    failed = []
    for step in INDEX_STEPS:
        result = run_process(
            [str(binary), "--settings", str(settings), step], settings.parent, "", os.environ, timeout_seconds
        )
        if result.timed_out or result.exit_code:
            failed.append(step)
    return tuple(failed)


def check(binary: Path, settings: Path, timeout_seconds: float = CHECK_SECONDS) -> tuple[list[str], bool]:
    """The core's health lines unchanged, empty when the hub is healthy, and whether the check itself failed."""
    command = [str(binary), "--settings", str(settings), "health"]
    result = run_process(command, settings.parent, "", os.environ, timeout_seconds)
    if result.timed_out:
        return [f"hub-health: the check ran past {timeout_seconds:g} seconds and was stopped"], True
    if result.exit_code:
        said = " ".join((result.stdout + " " + result.stderr).split())
        return [f"hub-health: exit {result.exit_code}: {said[-300:]}"], True
    return [line for line in result.stdout.splitlines() if line.strip()], False


def night_log(loaded: Settings) -> Path:
    """`[host] night_log` from the settings file, else a file in the hub's state folder."""
    host = loaded.extra.get("host", {})
    path = host.get("night_log") if isinstance(host, dict) else None
    if path is None:
        return loaded.state / "nightly.jsonl"
    if not isinstance(path, str) or not Path(path).expanduser().is_absolute():
        raise SettingsError("host.night_log: expected an absolute path")
    return Path(path).expanduser()


def run_step(step: str, binary: Path, settings: Path, *, full_intake: bool = False) -> list[str]:
    """The lines an operator should read after one step; empty when it was healthy."""
    if step == "index":
        return [f"hub-index: {name} failed; search may miss the newest text" for name in refresh(binary, settings)]
    if step in {"open", "open-look", "nightly"}:
        try:
            loaded = load(settings)
            if step != "nightly":
                if loaded.open is None:
                    return []
                return _run_open(binary, settings, loaded.state, look=step == "open-look")
            log = night_log(loaded)
        except SettingsError as error:
            return [f"hub-{step}: {error}"]
        problem = run_pass(binary, settings, "nightly", NIGHTLY_SECONDS, night_log=log)
        problems = problem.splitlines()
        if loaded.history.since is not None and loaded.history.until is not None:
            problems.extend(_run_history(binary, settings))
        return problems
    bound = {"intake": INTAKE_SECONDS, "sample": SAMPLE_SECONDS, "misses": MISSES_SECONDS}[step]
    problem = run_pass(binary, settings, step, bound, full_intake=full_intake)
    return problem.splitlines()


def _scheduled(args: argparse.Namespace, path: Path, entry: Path) -> int:
    try:
        settings = load(path)
        if args.step == "schedule":
            launchd_jobs.manage(settings, path, entry, args.target, args.jobs, dry_run=args.dry_run)
            return 0
        if args.step == "run":
            (job,) = launchd_jobs.select(settings.schedule, [args.target])
            return scheduled_runs.run(settings, job, path.parent)
        lines = scheduled_runs.watch(settings, datetime.now(UTC))
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print(f"hub-{args.step}: {error}")
        return 1
    for line in lines:
        print(line)
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="hub-job", description="Run one of a hub's scheduled steps.")
    parser.add_argument(
        "step",
        choices=(
            "intake",
            "nightly",
            "sample",
            "misses",
            "open",
            "open-look",
            "index",
            "health",
            "schedule",
            "run",
            "watch",
        ),
    )
    parser.add_argument("target", nargs="?", help="schedule action (render, load, unload) or job name for run")
    parser.add_argument("jobs", nargs="*", help="job names for schedule load or unload")
    parser.add_argument("--dry-run", action="store_true", help="show the schedule operation without applying it")
    parser.add_argument("--all", action="store_true", help="take all due sources in an intake pass")
    parser.add_argument("--settings", type=Path, default=os.environ.get("HUB_SETTINGS") or None)
    args = parser.parse_intermixed_args(argv)
    if args.all and args.step != "intake":
        parser.error("--all is only for intake")
    if args.dry_run and args.step != "schedule":
        parser.error("--dry-run is only for schedule")
    if args.step == "schedule":
        if args.target not in {"render", "load", "unload"}:
            parser.error("schedule requires render, load or unload")
        if args.target == "render" and args.jobs:
            parser.error("schedule render takes no job names")
        if args.target == "unload" and not args.jobs:
            parser.error("schedule unload requires at least one job name")
    elif args.step == "run":
        if args.target is None or args.jobs:
            parser.error("run requires one job name")
    elif args.target is not None:
        parser.error(f"{args.step} takes no job names")
    if args.settings is None:
        print(f"hub-{args.step}: no settings file; pass --settings or set HUB_SETTINGS")
        return 1
    # The `hub` command installed beside this one, in the same environment.
    binary = Path(sys.executable).with_name("hub")
    if args.step == "health":
        lines, failed = check(binary, args.settings.resolve())
        for line in lines:
            print(line)
        return int(failed)
    if args.step in {"schedule", "run", "watch"}:
        return _scheduled(args, args.settings.resolve(), binary.with_name("hub-job"))
    problems = run_step(args.step, binary, args.settings.resolve(), full_intake=args.all)
    for line in problems:
        print(line)
    return 1 if problems else 0
