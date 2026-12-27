"""Publish and offer display and coding session days through the hub's capture flow."""

from __future__ import annotations

import sqlite3
import sys
from collections.abc import Iterable
from contextlib import nullcontext
from dataclasses import replace
from datetime import date
from pathlib import Path

from hubcore.publish import git, repository_branch
from hubcore.settings import Sessions, Settings
from hubhost import offers
from hubhost.hub_git import dirty_paths
from hubhost.session_capture import (
    DRY_PATHS,
    TURN_ID,
    Session,
    Write,
    _turn_blocks,
    candidates,
    claude_sessions,
    hermes_sessions,
    plan_recaptures,
    plan_withholds,
    plan_writes,
    session_rows,
    source_id_of,
    withhold_desktop_turns,
)
from hubhost.session_capture_export import BACKFILL_TIMEOUT, EXPORT_TIMEOUT, ExportProfile
from hubhost.session_days import TREE
from hubhost.session_withholds import read_marks
from hubhost.sessions_job import _queued_versions
from hubhost.slack_job import load_channels
from hubhost.slack_settings import read_slack_settings
from hubhost.vault_commit import GITLEAKS_CONFIG, commit_files, held, secret_findings


def apply_writes(settings: Settings, writes: Iterable[Write], bin_dir: str | None, tracked: set[str]) -> list[str]:
    """Scan new or changed turns, then commit the safe render while holding the publish lock."""
    problems: list[str] = []
    config = settings.root / GITLEAKS_CONFIG
    for write in writes:
        path = settings.root / write.path
        if path.resolve() != path or path.exists() != (write.path in tracked):
            problems.append(f"{write.path}: is not a clean capture file")
            continue
        snippets = [write.base, *(turn for turn, _ in write.turns)]
        positions = list(range(len(snippets)))
        if write.previous is not None:
            filed = {block for _, block in _turn_blocks(write.previous)[1]}
            positions = [position for position in positions[1:] if snippets[position] not in filed]
        try:
            flagged = {
                positions[index] for index in secret_findings([snippets[i] for i in positions], config, bin_dir=bin_dir)
            }
        except (OSError, ValueError):
            problems.append(f"{write.path}: could not be scanned for secrets")
            continue
        if 0 in flagged:
            problems.append(f"{write.path} was not written: the secret scan flags its header")
            continue
        first = len(TURN_ID.findall(write.base)) + 1
        kept = [stand_in if at in flagged else turn for at, (turn, stand_in) in enumerate(write.turns, 1)]
        problems.extend(
            f"{write.path}: turn {first + at - 1} was withheld by the secret scan" for at in sorted(flagged)
        )
        suffix = " recapture" if write.recapture else ""
        try:
            existing = path.read_text(encoding="utf-8") if path.exists() else None
            expected = write.previous if write.previous is not None else write.base
            if (existing is not None or write.previous is not None) and existing != expected:
                problems.append(f"{write.path}: the day changed while it was being rendered")
                continue
            done = commit_files(
                settings.root,
                [(write.path, (write.base + "".join(kept)).encode("utf-8"))],
                f"session-days: {write.source_id}{suffix}",
                settings.state / "publish.lock",
                bin_dir=bin_dir,
                lock_held=True,
            )
        except (OSError, ValueError):
            problems.append(f"{write.path}: could not be written or restored")
            continue
        if not done.ok:
            problems.append(f"{write.path} was not committed: {done.reason}")
    return problems


def _clean_days(settings: Settings) -> tuple[set[str], set[str]]:
    dirty = dirty_paths(settings.root, TREE)
    tracked = set(git(settings, "ls-tree", "-r", "--name-only", "-z", "HEAD", "--", TREE).split("\0")) - {""}
    return tracked - dirty, dirty


def _known(settings: Settings, days: Iterable[str]) -> list[str]:
    """The days the queue already had, so a day filed without an offer stays unoffered."""
    known = {source_id for source_id, _ in _queued_versions(settings)}
    return [day for day in days if source_id_of(day) in known]


def _recapture_rows(settings: Settings, rows: list[dict], only_recaptures: bool) -> list[dict]:
    selected = []
    for row in rows:
        subject = f"session-days: {row['source_id']} recapture"
        if git(settings, "log", "-1", "--format=%s", "--", row["path"]) == subject:
            row["recapture"] = True
        elif only_recaptures:
            continue
        selected.append(row)
    return selected


def run_display_capture(
    settings: Settings,
    config: Sessions,
    settings_path: Path,
    *,
    since: date,
    until: date,
    coding_since: date,
    write_until: date,
    backfill: bool,
    dry_run: bool,
    recapture: bool,
    offer_kinds: list[str] | None,
    bin_dir: str | None,
) -> tuple[list[str], list[str]]:
    """Run enabled collectors and return problem lines and dry-run details."""
    # Enqueue takes the publish lock again for recaptures, so keep a separate job lock
    # across both publication and its offer. Telegram uses its own format and lock flow.
    with nullcontext() if dry_run else held(settings.state / "session-display.lock"):
        problems, details, rows = _capture(
            settings,
            config,
            settings_path,
            since=since,
            until=until,
            coding_since=coding_since,
            write_until=write_until,
            backfill=backfill,
            dry_run=dry_run,
            recapture=recapture,
            offer_kinds=offer_kinds,
            bin_dir=bin_dir,
        )
        if not dry_run:
            try:
                if offers.offer(Path(sys.executable).with_name("hub"), settings_path, rows):
                    problems.append("session days could not be queued")
            except (OSError, ValueError, sqlite3.Error):
                problems.append("session days could not be queued")
        return problems, details


def _capture(
    settings: Settings,
    config: Sessions,
    settings_path: Path,
    *,
    since: date,
    until: date,
    coding_since: date,
    write_until: date,
    backfill: bool,
    dry_run: bool,
    recapture: bool,
    offer_kinds: list[str] | None,
    bin_dir: str | None,
) -> tuple[list[str], list[str], list[dict]]:
    problems: list[str] = []
    writes: list[Write] = []
    profile = ExportProfile(
        config.launcher or Path("hermes"),
        config.profile_home,
        config.profile,
        BACKFILL_TIMEOUT if backfill else EXPORT_TIMEOUT,
        settings_path.parent,
    )
    vault = settings.root
    hermes: list[Session] = []
    coding: list[Session] = []
    chats = [(profile, config.display, "")] if config.display is not None else []
    chats += [
        (replace(profile, home=other.profile_home, name=other.profile), other.display, other.agent)
        for other in config.other_agents
    ]
    for owning, display, agent in chats:
        try:
            hermes += hermes_sessions(owning, display, settings.timezone, recapture=recapture, since=since, agent=agent)
        except (OSError, ValueError, OverflowError, TypeError):
            named = f" with {agent}" if agent else ""
            problems.append(f"could not read or render Hermes display sessions{named}")
    if config.claude is not None and not recapture and coding_since <= write_until:
        try:
            coding = claude_sessions(config.claude, coding_since, settings.timezone, profile)
        except (OSError, ValueError, OverflowError, TypeError):
            problems.append("could not read, redact or render Claude Code sessions")

    with nullcontext() if dry_run else held(settings.state / "publish.lock"):
        if not dry_run and repository_branch(settings) != settings.branch:
            return [*problems, "hub.branch: repository is not ready for session capture"], [], []
        tracked, dirty = (set(), set()) if dry_run else _clean_days(settings)
        rewritten: list[str] = []
        still_marked: set[str] = set()
        if any("desktop" in display.inputs for _, display, _ in chats):
            marks = read_marks(settings.state, source="desktop")
            hermes = withhold_desktop_turns(hermes, marks, recapture=recapture)
            if not dry_run:
                rewrites = plan_withholds(vault, marks)
                problems.extend(apply_writes(settings, rewrites, bin_dir, tracked))
                rewritten = [write.path for write in rewrites]
                still_marked = {write.path for write in plan_withholds(vault, marks)}
        plan = plan_recaptures if recapture else plan_writes
        for sessions, first in ((hermes, since), (coding, coding_since)):
            try:
                writes.extend(plan(vault, sessions, first, write_until, blocked=dirty, problems=problems))
            except (OSError, ValueError):
                problems.append("could not read existing session-day files")
        if dry_run and recapture:
            return problems, [write.path for write in writes], []
        if not dry_run:
            problems.extend(apply_writes(settings, writes, bin_dir, tracked))

        kinds = [kind for kind in ("hermes", "cc") if offer_kinds is None or kind in offer_kinds]
        if config.display is None:
            kinds = [kind for kind in kinds if kind != "hermes"]
        if config.claude is None or recapture:
            kinds = [kind for kind in kinds if kind != "cc"]
        rows: list[dict] = []
        try:
            channels = {}
            if "hermes" in kinds and config.display and "slack" in config.display.inputs:
                slack = read_slack_settings(settings)
                channels = load_channels(slack.channels_cache, slack.party_prefix)
            # A day whose withholding failed still holds the words: neither offered nor shown as an earlier day.
            clean_days = None if dry_run else _clean_days(settings)[0] - still_marked
            files = (
                path
                for path in dict.fromkeys(
                    [*candidates(vault, until, since, coding_since), *_known(settings, rewritten)]
                )
                if clean_days is None or path in clean_days
            )
            rows = session_rows(
                vault,
                files,
                channels,
                kinds,
                project_scopes=config.claude.project_scopes if config.claude else (),
                clean_days=clean_days,
            )
            if not dry_run:
                rows = _recapture_rows(settings, rows, only_recaptures=recapture)
        except (OSError, ValueError, sqlite3.Error):
            problems.append("session days could not be prepared for queuing")
        if dry_run:
            head = ", ".join(write.path for write in writes[:DRY_PATHS])
            summary = f"hub-sessions dry run: would write {len(writes)} session-days and offer {len(rows)}"
            return problems, [f"{summary}; first: {head}"], []
    return problems, [], rows
