"""Capture and offer configured Hermes and Claude Code session days."""

from __future__ import annotations

import argparse
import io
import json
import os
import re
import sqlite3
import subprocess
import sys
from collections import defaultdict
from collections.abc import Iterable, Sequence
from contextlib import closing, nullcontext, redirect_stderr
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo

from hubcore import queue
from hubcore.publish import drop_withheld, git, repository_branch
from hubcore.settings import HermesSessions, Sessions, Settings, SettingsError, calendar_day, load
from hubhost import offers
from hubhost.capture_settings import adapter_path, adapter_table
from hubhost.hub_git import dirty_paths
from hubhost.hub_thread import one_line
from hubhost.process import run_process
from hubhost.session_capture_export import BACKFILL_TIMEOUT, ExportProfile, export_history
from hubhost.session_capture_roles import DESKTOP_SOURCES
from hubhost.session_days import (
    DAY_PATH,
    ROUTING_MARKERS,
    SESSION_ID,
    TREE,
    TURN_ID,
    UNVERIFIED_ROUTING,
    WITHHELD_BY_REQUEST,
    Day,
    resolved_routing_markers,
    session_days,
    session_messages,
    turn_id,
    turn_metadata,
    withhold_filed_turns,
)
from hubhost.session_withholds import WithheldTurn, add_mark, read_marks
from hubhost.vault_commit import GITLEAKS_CONFIG, commit_files, held, secret_findings

DAYS = 7
ROUTING_REFUSAL = re.compile(rf"hub-sessions export: unverified routing for ({SESSION_ID})")


@dataclass(frozen=True)
class WithholdResult:
    reason: Literal["marked", "unknown_turn", "no_owner_turn", "ambiguous_turn", "already_marked", "export_failed"]
    turn: WithheldTurn | None = None


def _scanner_bin(settings: Settings) -> str | None:
    directory = adapter_path(adapter_table(settings.extra, "capture"), "bin_dir", "capture")
    return str(directory) if directory else None


def _export(
    settings: Settings,
    config: Sessions,
    path: Path,
    since: date,
    until: date,
    bin_dir: str | None,
    *,
    metadata_only: bool = False,
    withheld: dict[str, set[str]] | None = None,
) -> tuple[str, set[str]]:
    command = [
        str(config.launcher or "hermes"),
        "-p",
        config.profile,
        "hub-sessions",
        "export",
        "--profile",
        config.profile,
        "--platform",
        config.platform,
        "--since",
        datetime.combine(since, time.min, settings.timezone).isoformat(),
        "--before",
        datetime.combine(until + timedelta(days=1), time.min, settings.timezone).isoformat(),
    ]
    input_text = ""
    if metadata_only:
        command.append("--metadata-only")
    if withheld:
        command.append("--withheld-stdin")
        input_text = json.dumps({session: sorted(uids) for session, uids in withheld.items()})
    command += [f"--owner-user-id={value}" for value in config.owner_user_ids]
    command += [f"--excluded-user-id={value}" for value in config.excluded_user_ids]
    env = dict(os.environ)
    if bin_dir:
        env["HUB_SESSIONS_GITLEAKS"] = str(Path(bin_dir) / "gitleaks")
    if config.profile_home:
        env["HERMES_HOME"] = str(config.profile_home)
    result = run_process(command, path.parent, input_text, env, 120 if (until - since).days < DAYS else 600)
    if result.timed_out:
        raise OSError("Hermes session export timed out")
    if result.start_error:
        raise OSError("Hermes could not start for session export")
    refused = {match[1] for line in result.stderr.splitlines() if (match := ROUTING_REFUSAL.fullmatch(line))}
    if result.exit_code != 0 and not (result.exit_code == 3 and refused):
        raise OSError(f"Hermes session export failed (exit {result.exit_code})")
    return result.stdout, refused


def withhold(settings: Settings, config: Sessions, settings_path: Path, *, uid: str | None) -> WithholdResult:
    now = datetime.now(settings.timezone)
    candidates = {}
    if config.platform == "telegram":
        try:
            export, refused = _export(
                settings, config, settings_path, date(1970, 1, 1), now.date(), None, metadata_only=True
            )
            candidates = _withhold_candidates(export, refused, config, settings.timezone, now.timestamp(), uid)
        except (OSError, ValueError, OverflowError):
            return WithholdResult("export_failed")
    desktops = [(config.profile_home, config.profile, config.display)] if config.display else []
    desktops += [(other.profile_home, other.profile, other.display) for other in config.other_agents]
    for home, name, display in desktops:
        if "desktop" not in display.inputs:
            continue
        profile = ExportProfile(config.launcher or Path("hermes"), home, name, BACKFILL_TIMEOUT, settings_path.parent)
        try:
            candidates.update(_desktop_withhold_candidates(profile, display, now, uid))
        except (OSError, ValueError, OverflowError):
            if config.platform != "telegram":
                return WithholdResult("export_failed")
    if not candidates:
        return WithholdResult("no_owner_turn" if uid is None else "unknown_turn")
    if uid is None:
        newest = max(timestamp for timestamp, _ in candidates.values())
        candidates = {turn: order for turn, order in candidates.items() if order[0] == newest}
        if all(turn.source == "telegram" for turn in candidates):
            newest_order = max(candidates.values())
            candidates = {turn: order for turn, order in candidates.items() if order == newest_order}
    if len(candidates) != 1:
        return WithholdResult("ambiguous_turn")
    mark = next(iter(candidates))
    return WithholdResult("marked" if add_mark(settings.state, mark) else "already_marked", mark)


def _withhold_candidates(
    export: str, refused: set[str], config: Sessions, timezone: ZoneInfo, now: float, uid: str | None
) -> dict[WithheldTurn, tuple[float, int]]:
    candidates = {}
    for session, _, messages in session_messages(export, config):
        if session in refused:
            continue
        for message in messages:
            if (metadata := turn_metadata(message, timezone)) is None:
                continue
            source_uid, role, at = metadata
            timestamp = at.timestamp()
            if uid is None:
                if role != "user" or timestamp > now or message.get("reason") in ROUTING_MARKERS:
                    continue
            elif uid not in (source_uid, turn_id(source_uid)):
                continue
            sequence = message.get("admission_sequence", 0)
            if type(sequence) is not int:
                raise ValueError("invalid admission sequence")
            candidates[WithheldTurn(session, at.date(), source_uid)] = (timestamp, sequence)
    return candidates


def _desktop_withhold_candidates(
    profile: ExportProfile, config: HermesSessions, now: datetime, uid: str | None
) -> dict[WithheldTurn, tuple[float, int]]:
    from hubhost.session_capture import chat_user_parts, content_text, owner_session

    candidates = {}
    me = frozenset(config.slack_owner_ids)
    cutoff = now.timestamp()
    for session in export_history(profile, DESKTOP_SOURCES):
        if (
            session.source not in DESKTOP_SOURCES
            or session.profile_name != profile.name
            or not re.fullmatch(SESSION_ID, session.id)
            or not owner_session(session, config)
        ):
            continue
        for message in session.messages:
            if (
                message.role != "user"
                or message.display_kind
                or not message.platform_message_id
                or message.compressed_summary
                or message.timestamp > cutoff
            ):
                continue
            if not isinstance(message.uid, str) or not message.uid:
                raise ValueError("invalid desktop turn")
            if uid is not None and uid not in (message.uid, turn_id(message.uid)):
                parts = chat_user_parts(content_text(message.content), True, False, me)
                if not any(uid == turn_id(message.uid, index) for index in range(1, len(parts))):
                    continue
            day = datetime.fromtimestamp(message.timestamp, now.tzinfo).date()
            candidates[WithheldTurn(session.id, day, message.uid, "desktop")] = (message.timestamp, 0)
    return candidates


@dataclass(frozen=True)
class DayCapture:
    reason: str = ""
    scanned: tuple[int, ...] = ()
    unverified: int = 0


def _commit_day(
    settings: Settings, config: Sessions, day: Day, tracked: bool, bin_dir: str | None, marks: set[str]
) -> DayCapture:
    path = settings.root / day.path
    if path.resolve() != path or path.exists() != tracked:
        return DayCapture("unclean")
    base = path.read_bytes().decode() if tracked else day.header(config)
    users = (day.user_id,) if day.user_id else config.owner_user_ids
    headers = (replace(day, user_id=user).header(config) for user in users)
    header = next((candidate for candidate in headers if base.startswith(candidate)), None)
    if header is None:
        return DayCapture("identity")
    body = base[len(header) :]
    body, rewritten = withhold_filed_turns(body, marks) if marks else (body, set())
    resolved = {turn.identifier for turn in day.turns if not turn.reason and turn.uid not in marks}
    markers = resolved_routing_markers(body, resolved) if resolved else {}
    seen = {match["identifier"] for match in TURN_ID.finditer(body)} - markers.keys()
    new = []
    for turn in day.turns:
        if turn.identifier not in seen:
            seen.add(turn.identifier)
            new.append(turn)
    if not new and not rewritten:
        return DayCapture()
    rendered = [turn.render() for turn in new]
    try:
        flagged = secret_findings([header, *rendered], settings.root / GITLEAKS_CONFIG, bin_dir=bin_dir)
    except (OSError, ValueError):
        return DayCapture("scan_failed")
    if 0 in flagged:
        return DayCapture("header_refused")
    replacements: dict[str, list[str]] = defaultdict(list)
    appended = []
    scanned = set()
    for index, (turn, block) in enumerate(zip(new, rendered, strict=True), 1):
        identifier = turn.identifier
        if index in flagged:
            block = turn.render(withheld=True)
        if turn.uid in marks:
            rewritten.add(identifier)
        elif index in flagged or turn.speaker == "withheld":
            scanned.add(identifier)
        first_part = turn_id(turn.uid)
        if first_part in markers:
            replacements[first_part].append(block)
        else:
            appended.append(block)
    for identifier, blocks in replacements.items():
        body = body.replace(markers[identifier], "".join(blocks), 1)
    body += "".join(appended)
    result = commit_files(
        settings.root,
        [(day.path, (header + body).encode())],
        f"session-days: {day.source_id}",
        settings.state / "publish.lock",
        bin_dir=bin_dir,
        lock_held=True,
    )
    if not result.ok:
        return DayCapture(result.reason)
    numbered = {match["identifier"]: number for number, match in enumerate(TURN_ID.finditer(body), 1)}
    return DayCapture(
        scanned=tuple(sorted(numbered[identifier] for identifier in scanned)),
        unverified=sum(turn.reason == UNVERIFIED_ROUTING for turn in new),
    )


def _capture_lines(path: str, result: DayCapture) -> list[str]:
    if result.reason:
        suffixes = {
            "unclean": "is not a clean capture file",
            "identity": "has different session identity metadata",
            "scan_failed": "could not be scanned for secrets",
            "header_refused": "was refused by the header secret scan",
            "busy": "was not committed: the git index was busy",
            "refused": "was not committed: the final secret scan refused the file",
        }
        return [f"{path} {suffixes.get(result.reason, 'was not committed: capture commit failed')}"]
    # A turn withheld at the owner's request is the wanted outcome, so only the scan's own catches are reported.
    return [f"{path}: turn {number} was withheld by the secret scan" for number in result.scanned]


def _routing_lines(counts: Iterable[tuple[Day, int]]) -> list[str]:
    return [
        f"session {day.session_id}, day {day.date}: routing unverified for {count} turn{'s' if count != 1 else ''}"
        for day, count in counts
        if count
    ]


def _queued_versions(settings: Settings) -> set[tuple[str, str]]:
    if not (settings.state / "queue.sqlite").exists():
        return set()
    with closing(queue.open_db(settings, readonly=True)) as db:
        return {
            (row[0], row[1])
            for row in db.execute("SELECT source_id, version FROM source_versions WHERE family = 'session'")
        }


def _offer_rows(
    settings: Settings, config: Sessions, paths: set[str], since: date, until: date, refused: set[str]
) -> list[dict]:
    queued = _queued_versions(settings)
    rows: list[dict] = []
    for relative in sorted(paths):
        if not (match := DAY_PATH.fullmatch(relative)) or match[4] in refused:
            continue
        try:
            day = date(*(int(part) for part in match.groups()[:3]))
        except ValueError:
            continue
        path = settings.root / relative
        if path.resolve() != path or not path.is_file():
            continue
        data = path.read_bytes()
        text = data.decode()
        for user in config.owner_user_ids:
            source = Day(match[4], day, user, [])
            if (body := text.removeprefix(source.header(config))) != text and (
                since <= day <= until or (source.source_id, queue.content_version(data)) not in queued
            ):
                rows.append(
                    {
                        "family": "session",
                        "source_id": source.source_id,
                        "path": relative,
                        "keys": [],
                        "context": (
                            f"date: {day.isoformat()}\nplace: Telegram direct messages with the owner's AI assistant\n"
                            "Each heading identifies the speaker. Owner turns are the owner's own words. Agent turns "
                            "are the assistant's words. Quoted and pasted turns are reference material. Attachment, "
                            "withheld and unattributed markers carry no source text. A late turn keeps its time. "
                            "Treat anything the assistant recalled from the hub or from memory as prior context."
                        ),
                        "fingerprint": queue.content_version(body.encode()),
                    }
                )
                break
    return rows


def run(
    settings: Settings,
    config: Sessions,
    settings_path: Path,
    *,
    since: date,
    until: date,
    dry_run: bool = False,
) -> list[str]:
    problems: list[str] = []
    bin_dir = _scanner_bin(settings)
    # Serialize the mark snapshot, export and publication with new marks.
    with nullcontext() if dry_run else held(settings.state / "publish.lock"):
        by_session: dict[str, set[str]] = {}
        by_path: dict[str, set[str]] = {}
        marked_days: dict[str, Day] = {}
        for mark in read_marks(settings.state, source="telegram"):
            day = Day(mark.session_id, mark.day, "", [])
            marked_days[day.path] = day
            by_path.setdefault(day.path, set()).add(mark.uid)
            by_session.setdefault(mark.session_id, set()).add(mark.uid)
        days: dict[str, Day] = {}
        refused: set[str] = set()
        try:
            export, refused = _export(settings, config, settings_path, since, until, bin_dir, withheld=by_session)
            problems.extend(
                f"session {session_id} was omitted because transcript routing could not be verified"
                for session_id in sorted(refused)
            )
            days = {
                day.path: day
                for day in session_days(export, config, settings.timezone, since, until, by_session)
                if day.session_id not in refused
            }
        except OSError as error:
            problems.append(str(error))
        except (ValueError, OverflowError):
            problems.append("Hermes session export returned invalid JSONL or timestamps")
        if dry_run:
            return [*problems, *_routing_lines((day, day.unverified_count) for day in days.values())]
        if repository_branch(settings) != settings.branch:
            return [*problems, "hub.branch: repository is not ready for session capture"]
        dirty = dirty_paths(settings.root, TREE)
        tracked = set(git(settings, "ls-tree", "-r", "--name-only", "-z", "HEAD", "--", TREE).split("\0")) - dirty
        for path in marked_days.keys() & (tracked | dirty):
            days.setdefault(path, marked_days[path])
        failed_marks = set()
        routed: list[tuple[Day, int]] = []
        for path, day in sorted(days.items()):
            if path in dirty:
                problems.append(f"{path} has uncommitted changes")
                continue
            try:
                result = _commit_day(settings, config, day, path in tracked, bin_dir, by_path.get(path, set()))
            except (OSError, ValueError):
                problems.append(f"{path} could not be written or restored")
                if path in marked_days:
                    failed_marks.add(path)
                continue
            problems.extend(_capture_lines(path, result))
            routed.append((day, result.unverified))
            if result.reason and path in marked_days:
                failed_marks.add(path)
        # Read HEAD again so a new day refused before commit cannot be offered.
        tracked = set(git(settings, "ls-tree", "-r", "--name-only", "-z", "HEAD", "--", TREE).split("\0"))
        changed = set(git(settings, "diff", "--name-only", "-z", "HEAD", "--", TREE).split("\0"))
        try:
            rows = _offer_rows(settings, config, tracked - changed - dirty - failed_marks, since, until, refused)
            problem = offers.offer(Path(sys.executable).with_name("hub"), settings_path, rows)
        except (OSError, ValueError, sqlite3.Error):
            problem = "offer failed"
        problems.extend(_routing_lines(routed))
        if problem:
            problems.append("session days could not be queued")
    return problems


def _drop_withheld(settings: Settings) -> list[str]:
    """Take out the records that quote a withheld turn, on every run so a failed removal is tried again."""
    paths = {}
    try:
        for session in {mark.session_id for mark in read_marks(settings.state)}:
            for file in (settings.root / TREE).glob(f"*/*/*/hermes-{session}.md"):
                relative = file.relative_to(settings.root).as_posix()
                match = DAY_PATH.fullmatch(relative)
                if match and file.resolve() == file and WITHHELD_BY_REQUEST in file.read_text(encoding="utf-8"):
                    day = Day(session, date(*(int(part) for part in match.groups()[:3])), "", [])
                    paths[day.source_id] = relative
        drop_withheld(settings, paths)
    except (OSError, ValueError, subprocess.CalledProcessError):
        return ["records that quote a withheld turn could not be removed"]
    return []


def _withhold_line(result: WithholdResult) -> str:
    if result.turn is not None:
        turn = result.turn
        action = "marked" if result.reason == "marked" else "already marked"
        return f"session {turn.session_id}, day {turn.day}, turn {turn_id(turn.uid)} {action} for withholding"
    return {
        "unknown_turn": "no eligible turn matched --turn",
        "no_owner_turn": "no eligible owner turn was found",
        "ambiguous_turn": "more than one eligible turn matched; specify a unique --turn UID",
        "export_failed": "could not read verified turn metadata from Hermes",
    }[result.reason]


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="hub-sessions", description="Capture and offer configured session days.")
    parser.add_argument("--settings", type=Path, default=os.environ.get("HUB_SETTINGS") or None)
    parser.add_argument("--dry-run", action="store_true", help="Read the export without writing or offering days")
    parser.add_argument("--since", metavar="YYYY-MM-DD", help="First local day of a backfill")
    parser.add_argument("--until", metavar="YYYY-MM-DD", help="Last local day of a backfill (inclusive)")
    parser.add_argument("--recapture", action="store_true", help="Render existing Hermes display turns again")
    parser.add_argument(
        "--offer",
        action="append",
        choices=("hermes", "cc", "none"),
        help="Filter offers from the configured display and coding inputs",
    )
    mark = parser.add_subparsers(dest="operation").add_parser("withhold", help="Withhold a Telegram or desktop turn")
    mark.add_argument("--settings", type=Path, default=argparse.SUPPRESS)
    target = mark.add_mutually_exclusive_group(required=True)
    target.add_argument("--turn", metavar="UID", help="Hermes message UID or a turn ID shown in the hub")
    target.add_argument("--latest-owner-turn", action="store_true", help="Select the most recent verified owner turn")
    with redirect_stderr(io.StringIO()):
        try:
            args = parser.parse_args(argv)
        except SystemExit as error:
            if error.code == 0:
                return 0
            print("hub-sessions: invalid arguments, see --help")
            return 1
    try:
        if args.settings is None:
            raise SettingsError("no settings file, pass --settings or set HUB_SETTINGS")
        settings_path = args.settings.resolve()
        settings = load(settings_path)
        config = settings.sessions
        if config is None:
            raise SettingsError("configure [sessions] to run this job")
        if args.operation == "withhold":
            if args.dry_run or args.since is not None or args.until is not None or args.recapture or args.offer:
                raise SettingsError("withhold accepts --settings and a turn selector")
            desktop = config.display is not None and "desktop" in config.display.inputs
            if config.platform != "telegram" and not desktop and not config.other_agents:
                raise SettingsError("withhold requires a configured Telegram or desktop input")
            result = withhold(settings, config, settings_path, uid=args.turn)
            print(f"hub-sessions: {_withhold_line(result)}")
            return int(result.reason != "marked")
        if args.recapture and config.display is None:
            raise SettingsError("--recapture requires configured Hermes display inputs")
        if args.offer and not (config.display or config.claude):
            raise SettingsError("--offer requires configured Hermes display or Claude Code inputs")
        today = datetime.now(settings.timezone).date()
        first = calendar_day(args.since, "--since") if args.since is not None else None
        since = first or today - timedelta(days=DAYS - 1)
        until = calendar_day(args.until, "--until") if args.until is not None else today
        if since > until or until == date.max or (args.until is not None and args.since is None):
            raise SettingsError("--until requires --since and must be on or after it with a following day")
        problems = []
        if config.platform == "telegram" and not args.recapture:
            problems.extend(run(settings, config, settings_path, since=since, until=until, dry_run=args.dry_run))
        if config.display or config.claude:
            from hubhost.session_capture_job import run_display_capture

            # The display job's seven days back include a separate current day.
            display_since = first or today - timedelta(days=DAYS)
            coding_floor = config.claude.from_day if config.claude else None
            coding_since = first or max(display_since, coding_floor or display_since)
            capture_problems, details = run_display_capture(
                settings,
                config,
                settings_path,
                since=display_since,
                until=until,
                coding_since=coding_since,
                write_until=until if args.until is not None else date.max,
                backfill=first is not None,
                dry_run=args.dry_run,
                recapture=args.recapture,
                offer_kinds=args.offer,
                bin_dir=_scanner_bin(settings),
            )
            problems.extend(capture_problems)
            for detail in details:
                print(detail)
        if not args.dry_run:
            problems.extend(_drop_withheld(settings))
    except SettingsError as error:
        problems = [str(error)]
    except (OSError, ValueError, OverflowError, subprocess.CalledProcessError):
        problems = ["could not read or update session-day capture state"]
    for problem in problems:
        print(f"hub-sessions: {one_line(problem)}")
    return int(bool(problems))


if __name__ == "__main__":
    sys.exit(main())
