"""Capture Wispr and offer meeting sources for a configured hub."""

from __future__ import annotations

import argparse
import json
import os
import shlex
import sqlite3
import sys
from collections.abc import Callable, Sequence
from datetime import UTC, date, datetime, time, timedelta, tzinfo
from pathlib import Path

from hubcore.publish import repository_branch
from hubcore.settings import Meetings, Settings, SettingsError, calendar_day, load
from hubhost.capture_settings import read_capture_bin_dir
from hubhost.hub_meetings import Signals, calendar_events, meeting_day, meeting_status, offer_meetings
from hubhost.hub_thread import one_line
from hubhost.mail_keys import owner_frame
from hubhost.meeting_identity import MeetingPeople
from hubhost.meeting_raw import RawLayout
from hubhost.people import PagePeople, SubjectPeople
from hubhost.wispr_client import WisprClient
from hubhost.wispr_fetch import CaptureTarget, SyncOptions, run_capture

OFFER_DAYS_BACK = 7


def _midnight(day: date, zone: tzinfo) -> str:
    return datetime.combine(day, time.min, zone).astimezone(UTC).isoformat()


def _schedule(settings_path: Path) -> str | None:
    try:
        jobs = json.loads((settings_path.parent / "cron/jobs.json").read_text())["jobs"]
    except FileNotFoundError:
        return None
    return next((job["schedule"].get("expr") for job in jobs if job.get("name") == "hub-meetings"), None)


def _fetch(
    settings: Settings,
    config: Meetings,
    settings_path: Path,
    people: MeetingPeople,
    options: SyncOptions,
    on_capture: Callable[[Path], None],
) -> int:
    if not options.dry_run and repository_branch(settings) != settings.branch:
        raise SettingsError("hub.branch: repository is not ready for meeting capture")
    client = WisprClient.for_profile(config.wispr_profile)
    command = Path(sys.executable).with_name("hub-meetings")
    retry = (str(command),) if command.is_file() else (sys.executable, "-m", "hubhost.meetings_job")
    target = CaptureTarget(
        settings.root,
        RawLayout(config.raw_tree, config.cursor, "wispr-raw"),
        config.quarantine,
        settings.state / "meetings-fetch.lock",
        settings.state / "publish.lock",
        shlex.join((*retry, "--settings", str(settings_path))),
        read_capture_bin_dir(settings),
        on_capture=on_capture,
    )
    jobs = settings.schedule.jobs if settings.schedule is not None else ()
    launchd_cron = next((job.cron for job in jobs if Path(job.command[0]).name == "hub-meetings.sh"), None)
    return run_capture(
        client,
        target,
        options,
        people=lambda: people,
        schedule=lambda: _schedule(settings_path),
        zone=config.timezone,
        launchd_cron=launchd_cron,
    )


def run(
    settings: Settings,
    config: Meetings,
    settings_path: Path,
    *,
    dry_run: bool = False,
    sync: bool = False,
    since: date | None = None,
    until: date | None = None,
) -> int:
    """Fetch first and queue existing meetings even when capture fails."""
    zone = config.timezone
    now = datetime.now(zone)
    people_type = PagePeople if config.legacy_slugs else SubjectPeople
    own = owner_frame(settings)
    options = SyncOptions(
        dry_run=dry_run,
        since=_midnight(since, zone) if since else None,
        until=_midnight(until + timedelta(days=1), zone) if until else None,
        now=now,
        detail=sync,
        fail_on_problem=True,
        defer_transient=not (dry_run or sync or since or until),
    )
    captures: set[Path] = set()
    try:
        failed = _fetch(settings, config, settings_path, people_type(settings, own), options, captures.add)
    except SystemExit as error:
        # The raw capture refuses a dirty worktree by exiting before it can fetch.
        print(f"hub-meetings: {one_line(str(error))}")
        failed = 1
    except Exception as error:
        print(f"hub-meetings: Wispr fetch failed: {one_line(str(error) or type(error).__name__)}")
        failed = 1
    if dry_run:
        return failed
    try:
        signals = Signals(calendar_events(settings.root, config.calendar_tree, zone), settings.scopes)
        raw = settings.root / config.raw_tree
        captured = ((note, day) for note in sorted(captures) if (day := meeting_day(raw, note)) is not None)
        problem = offer_meetings(
            settings.root,
            settings_path,
            Path(sys.executable).with_name("hub"),
            config.offer_trees,
            since or now.date() - timedelta(days=OFFER_DAYS_BACK),
            people_type(settings, own),
            signals,
            until=until,
            captured=captured,
        )
    except (OSError, ValueError, TypeError) as error:
        problem = str(error) or type(error).__name__
    if problem:
        print(f"hub-meetings: meetings could not be queued: {one_line(problem)}")
    return int(bool(problem or failed))


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="hub-meetings", description="Capture and offer meetings for a hub.")
    parser.add_argument("--settings", type=Path, default=os.environ.get("HUB_SETTINGS") or None)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--sync", action="store_true", help="Fetch now and show manual sync diagnostics")
    mode.add_argument("--dry-run", action="store_true", help="Read Wispr without writing captures or queuing sources")
    mode.add_argument("--status", action="store_true", help="Print the meeting queue counts as one JSON line")
    parser.add_argument("--source-id", action="append", default=[], help="Include this source's receipts in --status")
    parser.add_argument("--since", metavar="YYYY-MM-DD", help="First local day to fetch and offer")
    parser.add_argument("--until", metavar="YYYY-MM-DD", help="Last local day to fetch and offer")
    args = parser.parse_args(argv)
    try:
        if args.settings is None:
            raise SettingsError("no settings file; pass --settings or set HUB_SETTINGS")
        if args.source_id and not args.status:
            raise SettingsError("--source-id requires --status")
        if args.status and (args.since or args.until):
            raise SettingsError("--status does not take a date window")
        since = calendar_day(args.since, "--since") if args.since else None
        until = calendar_day(args.until, "--until") if args.until else None
        if until is not None and (since is None or until < since or until == date.max):
            raise SettingsError("--until requires --since and must be on or after it with a following day")
        settings_path = args.settings.resolve()
        settings = load(settings_path)
        if settings.meetings is None:
            raise SettingsError("configure [meetings] to run this job")
        if args.status:
            print(json.dumps(meeting_status(settings.state, args.source_id)))
            return 0
        return run(
            settings, settings.meetings, settings_path, dry_run=args.dry_run, sync=args.sync, since=since, until=until
        )
    except sqlite3.Error:
        print("hub-meetings: the meeting queue could not be read")
    except (OSError, ValueError) as error:
        print(f"hub-meetings: {one_line(str(error))}")
    return 1


if __name__ == "__main__":
    sys.exit(main())
