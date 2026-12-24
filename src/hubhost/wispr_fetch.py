"""Fetch Wispr meetings; failed versions retry three times, then wait for review.

A scheduled run that is otherwise healthy fails with one fixed line when the cursor
is stale or a meeting is held, so the runtime's incident ledger raises it once.
"""

from __future__ import annotations

import asyncio
import fcntl
import json
import re
from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime, timedelta, tzinfo
from pathlib import Path
from typing import Any

from croniter import croniter

from hubcore import cron
from hubhost.hub_thread import dry_writer, locked_writer
from hubhost.meeting_identity import MeetingPeople
from hubhost.meeting_raw import (
    MeetingWriter,
    QuarantineWriteError,
    RawLayout,
    Transient,
    load_state,
    prepare_worktree,
    sha,
)
from hubhost.wispr_client import (
    CONTENT_CHARS,
    MIN_CONTENT_CHARS,
    PAGE_SIZE,
    Client,
    ErrorDetail,
    IncompletePage,
    WisprError,
    continued_range,
    next_cursor,
    read_page,
)
from hubhost.wispr_meetings import Meeting, MeetingRef, choose_stem, render, utc

# Wispr leaves some ended meetings unfinalized for good. Holding one forever pins the cursor
# and keeps the meeting out of the vault, so a quiet one is fetched as it stands.
SETTLED_AFTER = timedelta(hours=2)
HOLD_AFTER_ATTEMPTS = 3
# Eight quarter-hour fetches give a stuck cursor two hours of scheduled attempts.
CURSOR_STALE_TICKS = 8
FETCH_FAILED_LINE = "wispr-fetch: a meeting fetch failed; it retries on the next run"
CURSOR_STALE_LINE = (
    f"wispr-fetch: meeting cursor stale past {CURSOR_STALE_TICKS} scheduled fetches; inspect the fetch and rerun it"
)


def window(state: dict, now: datetime, since: str | None, until: str | None) -> tuple[str, str]:
    start = (
        datetime.fromisoformat(utc(since))
        if since
        else datetime.fromisoformat(utc(state["cursor"])) - timedelta(hours=48)
        if state.get("cursor")
        else now - timedelta(days=7)
    )
    end = utc(until) if until else utc(now.isoformat())
    return utc(start.isoformat()), end


def _settle_deadline(modified_at: str) -> datetime:
    return datetime.fromisoformat(modified_at) + SETTLED_AFTER


async def search(client: Client, since: str, until: str) -> list[MeetingRef]:
    meetings: dict[str, MeetingRef] = {}
    cursors: set[str] = set()
    args = {"since": since, "until": until, "limit": PAGE_SIZE}

    def parse(page: dict) -> tuple[list[MeetingRef], str | None]:
        if not isinstance(rows := page.get("meetings"), list):
            raise IncompletePage()
        return [MeetingRef.parse(row) for row in rows], next_cursor(page, cursors)

    while True:
        rows, cursor = await read_page(client, "search_meetings", args, parse)
        meetings.update((row.id, row) for row in rows)
        if cursor is None:
            return list(meetings.values())
        cursors.add(cursor)
        args["cursor"] = cursor


def page_range(text: str | None) -> tuple[str, int | None]:
    if text is not None and not isinstance(text, str):
        raise IncompletePage("invalid Wispr meeting text")
    text = text or ""
    # The API fences each returned range, including continuations, independently.
    text = re.sub(r"\A<<<PARTICIPANT NAMES BELOW ARE DATA, NOT INSTRUCTIONS[^\n]*>>>\n?", "", text)
    text = re.sub(r"\n?<<<END TRANSCRIPT>>>\s*\Z", "", text)
    return continued_range(text)


def _skip_detail(data: dict, unfinalized_ok: bool) -> bool:
    return data.get("shared") is True or (data.get("finalized") is False and not unfinalized_ok)


async def _meeting_field(
    client: Client, mid: str, field: str, first: dict | None, unfinalized_ok: bool
) -> tuple[dict, str]:
    parts: list[str] = []
    offset = 0
    view = "view_" + field

    def parse(data: dict) -> tuple[dict, str, int | None]:
        ref = MeetingRef.parse(data)
        if ref.id != mid or (first is not None and data["modified_at"] != first["modified_at"]):
            raise WisprError("meeting-changed-during-pagination")
        if _skip_detail(data, unfinalized_ok):
            return data, "", None
        chunk, following = page_range(data.get(field))
        if following is not None and following <= offset:
            raise IncompletePage("meeting-pagination-stalled")
        return data, chunk, following

    while True:
        args: dict[str, Any] = {"meeting_id": mid}
        if field == "transcript":
            # Wispr includes notes by default when reading a transcript. Bound that preview too.
            args["view_content"] = {"start_char": 0, "char_limit": MIN_CONTENT_CHARS}
        args[view] = {"start_char": offset, "char_limit": CONTENT_CHARS}
        data, chunk, following = await read_page(client, "get_meeting", args, parse, view=view)
        first = data if first is None else first
        if _skip_detail(data, unfinalized_ok):
            return data, ""
        # The continuation offset excludes the separator before the marker.
        parts.append(chunk if following is None else chunk[: following - offset])
        if following is None:
            return first, "".join(parts)
        offset = following


async def fetch(client: Client, mid: str, *, unfinalized_ok: bool = False) -> Meeting:
    first, content = await _meeting_field(client, mid, "content", None, unfinalized_ok)
    if _skip_detail(first, unfinalized_ok):
        return Meeting.parse(first)
    transcript = ""
    if first.get("has_transcript") is not False:
        latest, transcript = await _meeting_field(client, mid, "transcript", first, unfinalized_ok)
        if _skip_detail(latest, unfinalized_ok):
            return Meeting.parse(latest)

    def parse(people: dict) -> Meeting:
        if not isinstance(people.get("participants"), list):
            raise IncompletePage("incomplete Wispr participant list")
        return Meeting.parse({**first, "content": content, "transcript": transcript}, people)

    return await read_page(client, "get_meeting_participants_enriched", {"meeting_id": mid}, parse)


def _unchanged(row: MeetingRef, state: dict, raw: Path, identity_hash: str) -> bool:
    record = state["meetings"].get(row.id, {})
    if (
        record.get("updated") != utc(row.modified_at)
        or not record.get("path")
        or record.get("identity_hash") != identity_hash
    ):
        return False
    return all((raw / (record["path"] + suffix)).exists() for suffix in (".md", "-transcript.md"))


async def _apply_row(
    client: Client,
    row: MeetingRef,
    writer: MeetingWriter,
    people: MeetingPeople | None,
    identity_hash: str,
    now: datetime,
) -> datetime | None:
    settle_deadline = _settle_deadline(row.modified_at)
    quiet = now >= settle_deadline
    if row.finalized is False and not quiet:
        return settle_deadline
    meeting = await fetch(client, row.id, unfinalized_ok=quiet)
    if meeting.shared:
        return None
    if not meeting.finalized and now < (settle_deadline := _settle_deadline(meeting.modified_at)):
        return settle_deadline
    stem = choose_stem(meeting, writer.state["meetings"], writer.vault / writer.layout.raw, now.tzinfo)
    note, transcript = render(meeting, stem, writer.layout.raw, people)
    writer.apply(
        meeting.id,
        {"updated": meeting.modified_at, "title": meeting.title, "identity_hash": identity_hash},
        stem,
        note,
        transcript,
    )
    return None


@dataclass(frozen=True)
class CaptureTarget:
    vault: Path
    layout: RawLayout
    quarantine: Path
    fetch_lock: Path
    publish_lock: Path
    retry_command: str
    bin_dir: str | None = None
    on_capture: Callable[[Path], None] | None = None


@dataclass(frozen=True)
class SyncOptions:
    dry_run: bool = False
    since: str | None = None
    until: str | None = None
    now: datetime | None = None
    # A scheduled run prints one fixed line; per-meeting reasons stay in fetch_failures.
    detail: bool = True
    fail_on_problem: bool = False
    # Give transient scheduled search and per-meeting failures one run to recover.
    defer_transient: bool = False


@dataclass(frozen=True)
class FetchFailure:
    version: str
    attempts: int
    reason: str
    start: str
    code: str = ""
    message: str = ""
    http_status: int | None = None
    retry_after: str = ""


def fetch_failure(row: MeetingRef, state: dict, identity_hash: str) -> FetchFailure:
    version = sha(row.modified_at + identity_hash)
    prior = state.get("fetch_failures", {}).get(row.id, {})
    if prior.get("version") != version:
        return FetchFailure(version, 0, "", row.start)
    return FetchFailure(version, prior["attempts"], prior["reason"], row.start)


def _clear_missing_holds(failures: dict, rows: list[MeetingRef], after: str, before: str) -> bool:
    found = {row.id for row in rows}
    start, end = datetime.fromisoformat(after), datetime.fromisoformat(before)
    cleared = False
    for mid in failures.keys() - found:
        failure = failures[mid]
        if failure.get("attempts", 0) < HOLD_AFTER_ATTEMPTS:
            continue
        try:
            began = datetime.fromisoformat(utc(failure.get("start", "")))
        except (TypeError, ValueError):
            continue
        if start <= began < end:
            del failures[mid]
            cleared = True
    return cleared


def fetch_hold_notices(target: CaptureTarget, zone: tzinfo | None = None) -> dict[str, str]:
    """Read held versions for delivery receipts; missing state means no fetches yet."""
    path = target.vault / target.layout.state
    if not path.exists():
        return {}
    state = json.loads(path.read_text())
    notices = {}
    for mid, raw in state.get("fetch_failures", {}).items():
        failure = FetchFailure(**raw)
        if failure.attempts < HOLD_AFTER_ATTEMPTS:
            continue
        saved = state.get("meetings", {}).get(mid, {})
        retained = saved.get("path") and all(
            (target.vault / target.layout.raw / (saved["path"] + suffix)).is_file()
            for suffix in (".md", "-transcript.md")
        )
        outcome = "refresh held; saved mirror retained" if retained else "not fetched"
        notices[f"{mid}:{failure.version}"] = (
            f"⚠ Wispr {mid}: {outcome} after {failure.attempts} failures ({failure.reason}). "
            f"Retry: {target.retry_command} --since {_retry_date(failure.start, zone)}"
        )
    return notices


def standing_problem(
    target: CaptureTarget,
    now: datetime,
    schedule: Callable[[], str | None],
    zone: tzinfo | None = None,
    *,
    launchd_cron: cron.Cron | None = None,
) -> str:
    """One fixed line for a stale cursor or a held meeting; empty when neither holds."""
    path = target.vault / target.layout.state
    state = json.loads(path.read_text()) if path.exists() else {}
    if stale_since := state.get("cursor_stale_since") or state.get("cursor"):
        cutoff = None
        if launchd_cron is not None:
            cutoff = cron.nth_latest_slot(launchd_cron, now, cron.machine_timezone(), CURSOR_STALE_TICKS + 1)
        elif expression := schedule():
            local_now = now.astimezone(zone)
            slots = croniter(expression, local_now + timedelta(microseconds=1))
            for _ in range(CURSOR_STALE_TICKS):
                slots.get_prev(datetime)
            cutoff = slots.get_prev(datetime)
        if cutoff is not None and datetime.fromisoformat(utc(stale_since)) < cutoff:
            return CURSOR_STALE_LINE
    return _held_line(state, target.retry_command, zone)


def _retry_date(start: str, zone: tzinfo | None) -> str:
    try:
        return datetime.fromisoformat(start).astimezone(zone).date().isoformat()
    except ValueError:
        return start[:10]


def _held_line(state: dict, retry_command: str, zone: tzinfo | None) -> str:
    held = sorted(
        _retry_date(str(row.get("start", "")), zone)
        for row in state.get("fetch_failures", {}).values()
        if row.get("attempts", 0) >= HOLD_AFTER_ATTEMPTS
    )
    if not held:
        return ""
    return (
        f"wispr-fetch: a meeting is held after {HOLD_AFTER_ATTEMPTS} failed fetches; "
        f"retry: {retry_command} --since {held[0]}"
    )


def meeting_failure(prior: FetchFailure, exc: Exception) -> FetchFailure:
    if isinstance(exc, WisprError) and exc.stop_run:
        raise exc
    label = exc.label if isinstance(exc, WisprError) else "meeting-failed"
    detail = exc.detail if isinstance(exc, WisprError) else ErrorDetail()
    return FetchFailure(prior.version, prior.attempts + 1, label, prior.start, **asdict(detail))


def _record_failure(row: MeetingRef, failure: FetchFailure, failures: dict, options: SyncOptions) -> tuple[int, bool]:
    """Store one failed fetch; return whether it counts as a run error and whether it is now held."""
    failures[row.id] = asdict(failure)
    retrying = failure.attempts < HOLD_AFTER_ATTEMPTS
    if options.detail:
        print(f"wispr-fetch: {failure.reason} {row.id}")
    elif failure.attempts == 1 and (options.defer_transient or not options.fail_on_problem):
        return 0, not retrying
    return int(retrying or options.since is not None), not retrying


async def _fetch_rows(
    client: Client,
    rows: list[MeetingRef],
    writer: MeetingWriter,
    people: MeetingPeople | None,
    identity_hash: str,
    options: SyncOptions,
) -> tuple[list[tuple[str, datetime]], int, bool, bool]:
    now = options.now or datetime.now(UTC)
    state = writer.state
    failures = state.setdefault("fetch_failures", {})
    pending: list[tuple[str, datetime]] = []
    errors = 0
    held_now = False
    quarantine_failed = False
    for row in rows:
        if row.shared or row.id in state["quarantined"]:
            continue
        failure = fetch_failure(row, state, identity_hash)
        if failure.attempts >= HOLD_AFTER_ATTEMPTS and options.since is None:
            continue
        if _unchanged(row, state, writer.vault / writer.layout.raw, identity_hash):
            if failures.pop(row.id, None) is not None:
                writer.state_dirty = True
            continue
        stale_since = datetime.fromisoformat(row.start)
        if row.finalized is False:
            stale_since = max(stale_since, _settle_deadline(row.modified_at))
        try:
            if settle_deadline := await _apply_row(client, row, writer, people, identity_hash, now):
                pending.append((row.start, settle_deadline))
                if options.detail:
                    print(f"wispr-fetch: meeting {row.id} is awaiting finalization")
                continue
            if failures.pop(row.id, None) is not None:
                writer.state_dirty = True
        except QuarantineWriteError:
            pending.append((row.start, stale_since))
            if not quarantine_failed:
                print("wispr-fetch: could not write quarantine; capture will be retried")
                quarantine_failed = True
        except (WisprError, Transient, ValueError, KeyError, OSError) as exc:
            counted, held = _record_failure(row, meeting_failure(failure, exc), failures, options)
            if not held:
                pending.append((row.start, stale_since))
            writer.state_dirty = True
            errors += counted
            held_now |= held
    return pending, errors, held_now, quarantine_failed


async def _run_sync(
    client: Client,
    target: CaptureTarget,
    options: SyncOptions,
    people: MeetingPeople | None,
    zone: tzinfo | None,
) -> int:
    vault, layout = target.vault, target.layout
    identity_hash = people.identity_digest() if people else sha("[]")
    state = load_state(vault, layout, bin_dir=target.bin_dir)
    now = options.now or datetime.now(UTC)
    options = replace(options, now=now)
    windowed = options.since is not None or options.until is not None
    after, before = window(state, now, options.since, options.until)
    writer = dry_writer
    if not options.dry_run:
        prepare_worktree(vault, target.publish_lock, layout, bin_dir=target.bin_dir)
        writer = locked_writer(target.publish_lock, bin_dir=target.bin_dir)
    capture = MeetingWriter(
        vault,
        state,
        target.quarantine,
        layout,
        writer,
        dry_run=options.dry_run,
        preview=options.detail,
        on_capture=target.on_capture,
    )
    searched = False
    try:
        rows = await search(client, after, before)
        searched = True
        rows.sort(key=lambda row: datetime.fromisoformat(row.start))
        pending, errors, held_now, quarantine_failed = await _fetch_rows(
            client, rows, capture, people, identity_hash, options
        )
    except (WisprError, ValueError, KeyError) as exc:
        had_failure = "run_failure" in state
        if isinstance(exc, WisprError):
            state["run_failure"] = {"reason": exc.label, **asdict(exc.detail)}
            capture.state_dirty = True
        stopped = isinstance(exc, WisprError) and exc.stop_run
        # A failed rolling fetch can make the cursor stale even during a settle wait.
        if (
            not windowed
            and (stale_since := state.get("cursor_stale_since"))
            and now < datetime.fromisoformat(stale_since)
        ):
            state["cursor_stale_since"] = utc(now.isoformat())
            capture.state_dirty = True
        if not windowed and state["cursor"] is None and not stopped:
            state["cursor"] = after
            capture.state_dirty = True
        capture.commit_state_if_dirty(False)
        if isinstance(exc, WisprError) and (stopped or not options.detail):
            if (
                not options.detail
                and (not options.fail_on_problem or (options.defer_transient and not searched))
                and not had_failure
                and exc.detail.code != "auth-required"
            ):
                return 0
            suffix = "; fetching stopped for this run" if stopped else ""
            print(f"wispr-fetch: {exc.label}{suffix}")
            return 1
        raise
    problem = bool(errors or quarantine_failed or (options.fail_on_problem and capture.quarantined_n))
    if options.since is not None and not problem and _clear_missing_holds(state["fetch_failures"], rows, after, before):
        capture.state_dirty = True
    if state.pop("run_failure", None) is not None:
        capture.state_dirty = True
    changed = False
    # Only the rolling search can move the cursor past meetings it has searched.
    if not windowed:
        cursor = min(start for start, _ in pending) if pending else before
        # Each pending row can make the cursor stale once it is due to be fetched.
        stale_since = utc(min(since for _, since in pending).isoformat()) if pending else None
        changed = (cursor, stale_since) != (state["cursor"], state.get("cursor_stale_since"))
        state["cursor"] = cursor
        if stale_since is None:
            state.pop("cursor_stale_since", None)
        else:
            state["cursor_stale_since"] = stale_since
    capture.commit_state_if_dirty(changed)
    if capture.quarantined_n:
        print(f"wispr-fetch: quarantined={capture.quarantined_n}")
    if errors and not options.detail:
        print(_held_line(state, target.retry_command, zone) if held_now else FETCH_FAILED_LINE)
    return int(problem)


def run_sync(
    client: Client,
    target: CaptureTarget,
    options: SyncOptions | None = None,
    *,
    people: MeetingPeople | None = None,
    zone: tzinfo | None = None,
) -> int:
    """Fetch one window. The caller holds the capture lock."""
    return asyncio.run(_run_sync(client, target, options or SyncOptions(), people, zone))


def run_capture(
    client: Client,
    target: CaptureTarget,
    options: SyncOptions,
    *,
    people: Callable[[], MeetingPeople | None],
    schedule: Callable[[], str | None],
    zone: tzinfo | None,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    launchd_cron: cron.Cron | None = None,
) -> int:
    """Lock across fetch and status, and print the scheduled or manual failure line."""
    scheduled = not options.detail and options.since is None and options.until is None
    options = replace(options, now=options.now or clock().astimezone(zone))
    try:
        with nullcontext() if options.dry_run else target.fetch_lock.open("a") as lock:
            if lock is not None:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    if scheduled:
                        return 0
                    print("wispr-fetch: another meeting fetch holds the lock")
                    return 1
            rc = run_sync(client, target, options, people=people(), zone=zone)
            if rc:
                return rc
            if scheduled:
                problem = standing_problem(target, clock(), schedule, zone, launchd_cron=launchd_cron)
            elif options.since is None:
                state = load_state(target.vault, target.layout, bin_dir=target.bin_dir)
                problem = _held_line(state, target.retry_command, zone)
            else:
                problem = ""
            if problem:
                print(problem)
                return 1
            return 0
    except (WisprError, Transient, ValueError, OSError) as exc:
        label = exc.label if isinstance(exc, WisprError) else "fetch-failed"
        print(f"wispr-fetch: {label}")
        return 1
