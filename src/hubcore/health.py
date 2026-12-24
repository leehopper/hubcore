from __future__ import annotations

import fcntl
import json
import os
import sqlite3
import subprocess
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from importlib import metadata
from pathlib import Path

from hubcore import openlist, people_holds, queue, sample
from hubcore.layout import identifier_key, missing_roots, scan_subjects
from hubcore.publish import repository_branch, uncommitted_paths
from hubcore.records import citations
from hubcore.settings import Settings

# How long the dirty check waits for a publish in flight; a publish commits within seconds.
LOCK_WAIT_SECONDS = 30.0
# A usage limit can take a week to reset, and a lost sign-in fails the agent's own chats too.
CALL_FAILURE_ALERT_DAYS = 7


@dataclass(frozen=True)
class Problem:
    code: str
    name: str
    count: int = 0
    ids: tuple[str, ...] = ()
    due_hours: int = 0
    age_hours: int = 0
    total: int = 0
    waiting: openlist.Waiting | None = None


def revision() -> str:
    """Read the revision from the checkout or installation this module was loaded from."""
    try:
        source = Path(__file__).resolve().parent.parent
        # A source checkout uses the src layout. An installed copy can sit inside another checkout.
        if source.name != "src":
            return _installed_revision()
        checkout = source.parent
        try:
            # Linked worktrees have a .git file in the same place a regular checkout has a directory.
            (checkout / ".git").lstat()
        except FileNotFoundError:
            return _installed_revision()

        # Git hooks can export paths for a different checkout.
        env = os.environ.copy()
        for key in ("GIT_DIR", "GIT_COMMON_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_PREFIX"):
            env.pop(key, None)
        command = ["git", "-C", str(checkout), "--no-optional-locks"]
        head = subprocess.run(
            [*command, "rev-parse", "--short", "HEAD"], capture_output=True, text=True, check=True, timeout=5, env=env
        ).stdout.strip()
        status = subprocess.run(
            [*command, "status", "--porcelain", "--untracked-files=normal"],
            capture_output=True,
            check=True,
            timeout=5,
            env=env,
        ).stdout
        return f"{head} dirty" if status else head
    except (OSError, RuntimeError, ValueError, metadata.PackageNotFoundError, subprocess.SubprocessError):
        return "unknown"


def _installed_revision() -> str:
    installed = metadata.distribution("hubcore")
    try:
        direct_url = json.loads(installed.read_text("direct_url.json") or "{}")
    except (OSError, ValueError):
        direct_url = {}
    vcs_info = direct_url.get("vcs_info") if isinstance(direct_url, dict) else None
    commit_id = vcs_info.get("commit_id") if isinstance(vcs_info, dict) else None
    if isinstance(commit_id, str) and commit_id:
        return commit_id[:7]
    return installed.version or "unknown"


def check(settings: Settings, db: sqlite3.Connection | None, now: datetime) -> list[Problem]:
    """The hub's problems; `db` is None when the queue is missing."""
    problems: list[Problem] = []
    if not (settings.state / "index.sqlite").is_file():
        problems.append(Problem("index_missing", settings.name))
    if repository_branch(settings) != settings.branch:
        problems.append(Problem("not_ready", settings.name))
    else:
        dirty = _uncommitted(settings)
        if dirty:
            problems.append(Problem("uncommitted", settings.name, len(dirty), tuple(dirty[:5])))
    known, repeated_ids = scan_subjects(settings)
    repeated = sorted(repeated_ids)
    if repeated:
        problems.append(Problem("duplicate_subject", settings.name, len(repeated), tuple(repeated[:3])))
    holders: dict[str, set[str]] = {}
    for subject in known.values():
        if subject.type == "person" and subject.status == "active":
            for key in subject.keys:
                holders.setdefault(identifier_key(f"key:{key}"), set()).add(subject.uid)
    shared = ["+".join(sorted(ids)) for _, ids in sorted(holders.items()) if len(ids) > 1]
    if shared:
        problems.append(Problem("shared_key", settings.name, len(shared), tuple(shared[:3])))
    if held_offers := people_holds.pending_count(settings, known):
        problems.append(Problem("held_offers", settings.name, held_offers))
    rootless = missing_roots(settings)
    if rootless:
        problems.append(Problem("missing_root", settings.name, len(rootless), tuple(rootless[:3])))
    if settings.open and (fallback := _open_fallback(settings, now)) is not None:
        problems.append(fallback)
    if db is None:
        problems.append(Problem("queue_missing", settings.name))
        return problems
    # Records citing versions the queue does not know mean the queue was lost or replaced.
    held = {(row[0], row[1]) for row in db.execute("SELECT source_id, version FROM source_versions")}
    # A version that landed during the scan is in the queue by now, so each is asked once more.
    unknown = sorted(f"{s}@{v}" for s, v in citations(settings).keys() - held if queue.get(db, s, v) is None)
    if unknown:
        problems.append(Problem("unknown_sources", settings.name, len(unknown), tuple(unknown[:3])))
    attention = queue.counts(db)["attention"]
    if attention:
        problems.append(Problem("attention", settings.name, attention, tuple(queue.attention_ids(db))))
    oldest = queue.oldest_unsettled(db)
    cutoff = now - timedelta(hours=settings.health.due_hours)
    if oldest is not None and oldest < cutoff:
        problems.append(
            Problem(
                "overdue",
                settings.name,
                queue.overdue_count(db, cutoff),
                due_hours=settings.health.due_hours,
                age_hours=int((now - oldest).total_seconds() // 3600),
            )
        )
    newest = queue.newest_by_family(db)
    for family, hours in settings.health.gaps:
        if family not in newest or now - newest[family] > timedelta(hours=hours):
            problems.append(Problem("quiet", settings.name, ids=(family,), due_hours=hours))
    if settings.open:
        waiting = openlist.oldest_waiting_cause(settings, db, now)
        if waiting is not None:
            hours = settings.open.waiting_alert_hours
            age = now - waiting.since
            if waiting.cause == "calls_failing":
                hours = CALL_FAILURE_ALERT_DAYS * 24
                age = now - waiting.cause_since
            if age > timedelta(hours=hours):
                problems.append(
                    Problem(
                        "open_waiting",
                        settings.name,
                        due_hours=hours,
                        age_hours=int(age.total_seconds() // 3600),
                        waiting=waiting,
                    )
                )
    problems.extend(_sample(settings, now))
    return problems


def _open_fallback(settings: Settings, now: datetime) -> Problem | None:
    cutoff = now - timedelta(hours=24)
    fallback = total = 0
    try:
        with (settings.state / "open-usage.jsonl").open(encoding="utf-8", errors="replace") as log:
            for line in log:
                try:
                    row = json.loads(line)
                    if not isinstance(row, dict) or row.get("completed_read") is not True:
                        continue
                    route, stamp = row.get("route"), row.get("at")
                    if route not in ("reader", "fallback") or not isinstance(stamp, str):
                        continue
                    at = datetime.fromisoformat(stamp)
                except ValueError:
                    continue
                if at.tzinfo is not None and cutoff <= at <= now:
                    total += 1
                    fallback += route == "fallback"
    except OSError:
        return None
    if fallback >= 3 and 2 * fallback > total:
        return Problem("open_fallback", settings.name, fallback, total=total)
    return None


def _uncommitted(settings: Settings) -> list[str]:
    """Uncommitted hub paths read under the publish lock, so a write in flight is not reported. Whatever writes
    into the hub commits it, so a path left over is a write that stopped or would be lost. Empty when a
    publish holds the lock past the wait: the next run looks again."""
    if not settings.state.is_dir():
        return uncommitted_paths(settings)  # health never makes state, and with no state nothing publishes
    with (settings.state / "publish.lock").open("a+b") as lock:
        deadline = time.monotonic() + LOCK_WAIT_SECONDS
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    return []
                time.sleep(0.1)
        return uncommitted_paths(settings)


def _sample(settings: Settings, now: datetime) -> list[Problem]:
    """A line for each meaning measure of the last weekly sample over its bar, or one line when the
    last sample is overdue, so an old result is not reported as this week's. Over-bar lines come once per sample, so a
    result already read is not alerted all week."""
    taken = sample.load(settings)
    if taken is None:
        return []
    age = now - datetime.fromisoformat(taken.taken_at)
    if age > timedelta(days=settings.sample.every_days + 2):
        return [
            Problem(
                "sample_stale", settings.name, ids=(taken.taken_at[:10],), age_hours=int(age.total_seconds() // 3600)
            )
        ]
    return [
        Problem(f"sample_{name}", settings.name, len(ids), tuple(ids[:5]))
        for name, ids in sample.report_over_bar(settings, taken)
    ]


def _span(hours: int) -> tuple[str, str]:
    """A gap in words and as written in settings: (`2 days`, `2d`) or (`36 hours`, `36h`)."""
    if hours % 24 == 0:
        days = hours // 24
        return f"{days} day{'s' * (days != 1)}", f"{days}d"
    return f"{hours} hour{'s' * (hours != 1)}", f"{hours}h"


def render(problem: Problem) -> str:
    prefix = f"hub {problem.name}:"
    if problem.code == "not_ready":
        return f"{prefix} not ready (root missing, not a git repository, or wrong branch)"
    if problem.code == "index_missing":
        return f"{prefix} search index is missing; run index, then embed"
    if problem.code == "queue_missing":
        return f"{prefix} queue is missing from the state folder; run requeue"
    if problem.code == "unknown_sources":
        return (
            f"{prefix} {problem.count} source versions cited by records are not in the queue "
            f"({', '.join(problem.ids)}); run requeue"
        )
    if problem.code == "attention":
        return f"{prefix} {problem.count} source versions need attention ({', '.join(problem.ids)})"
    if problem.code == "duplicate_subject":
        return f"{prefix} {problem.count} subject ids are on more than one page ({', '.join(problem.ids)})"
    if problem.code == "shared_key":
        keys = "key is" if problem.count == 1 else "keys are each"
        return (
            f"{prefix} {problem.count} {keys} on more than one person ({', '.join(problem.ids)}); "
            "merge the people or retire the key"
        )
    if problem.code == "held_offers":
        offers = "offer" if problem.count == 1 else "offers"
        return f"{prefix} {problem.count} held person {offers}. Run hub subject same-names for details."
    if problem.code == "missing_root":
        return f"{prefix} {problem.count} scopes have no root subject ({', '.join(problem.ids)}); run init"
    if problem.code == "overdue":
        return (
            f"{prefix} {problem.count} source versions unsettled for over {problem.due_hours} hours; "
            f"oldest {problem.age_hours} hours"
        )
    if problem.code == "quiet":
        words, written = _span(problem.due_hours)
        return f"{prefix} {problem.ids[0]}: no new source in over {words} (gap {written})"
    if problem.code == "open_waiting":
        waiting = problem.waiting
        assert waiting is not None
        if waiting.cause == "calls_failing":
            return (
                f"{prefix} open list model calls have failed for {problem.age_hours // 24} days "
                f"(since {waiting.cause_since.date()}); check the reader and check models' sign-in and limits"
            )
        start = f"{prefix} open list has a conversation waiting {problem.age_hours} hours"
        if waiting.cause == "failing":
            return f"{start}; its reads fail with {waiting.detail}"
        if waiting.cause == "not_run":
            if waiting.detail:
                last = datetime.fromisoformat(waiting.detail)
                clock = last.strftime("%I:%M %p").lstrip("0").lower()
                return f"{start}; the reader has not run since {last:%Y-%m-%d} {clock}"
            return f"{start}; the reader has not run"
        return f"{start}; the reader runs but has not reached it"
    if problem.code == "open_fallback":
        return f"{prefix} open list fallback answered {problem.count} of {problem.total} reads in the last 24 hours"
    if problem.code == "uncommitted":
        return f"{prefix} {problem.count} paths in the hub are not committed ({', '.join(problem.ids)})"
    if problem.code == "sample_stale":
        return f"{prefix} no weekly sample since {problem.ids[0]} ({problem.age_hours // 24} days)"
    if problem.code.startswith("sample_"):
        measure = {"unsupported": "unsupported by their source", "wrong_scope": "under the wrong scope"}
        name = problem.code.removeprefix("sample_")
        return (
            f"{prefix} {problem.count} records in the weekly sample are {measure.get(name, name)}, "
            f"over the bar ({', '.join(problem.ids)})"
        )
    raise ValueError(f"unknown problem code: {problem.code}")
