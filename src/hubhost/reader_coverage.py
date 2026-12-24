"""Search coverage from the hub's scheduled job runs and source queue."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import datetime
from zoneinfo import ZoneInfo

from hubcore import queue
from hubcore.settings import Settings
from hubhost import job_runs


def _local_time(value: str, zone: ZoneInfo) -> str:
    return datetime.fromisoformat(value).astimezone(zone).isoformat(timespec="minutes") if value else "unknown"


def describe(settings: Settings, source_hits: set[str]) -> tuple[list[str], dict[str, str]]:
    """Two coverage lines and the most recent capture time for each source hit's path."""
    runs = job_runs.read(settings.state)
    jobs = settings.schedule.jobs if settings.schedule else ()
    freshness = []
    for job in jobs:
        name = job.name.removeprefix("hub-")
        run = runs.get(job.name)
        freshness.append(f"{name}={_local_time(run.last_good if run else '', settings.timezone)}")

    captured = {}
    try:
        with closing(queue.open_db(settings, readonly=True)) as db:
            pending = (
                " ".join(
                    f"{family}={count}"
                    for family, count in db.execute(
                        "SELECT family, COUNT(*) FROM source_versions WHERE state IN ('due', 'retrying', 'attention') "
                        "GROUP BY family ORDER BY family"
                    )
                )
                or "none"
            )
            if source_hits:
                marks = ",".join("?" for _ in source_hits)
                captured = {
                    path: _local_time(at, settings.timezone)
                    for path, at in db.execute(
                        f"SELECT path, MAX(seen_at) FROM source_versions WHERE path IN ({marks}) GROUP BY path",
                        tuple(source_hits),
                    )
                }
    except sqlite3.Error:
        pending = "unknown"
    return [f"Coverage (last good run): {' '.join(freshness) or 'unknown'}", f"Pending (unlanded): {pending}"], captured
