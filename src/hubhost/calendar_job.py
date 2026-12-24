"""Capture a Google calendar for a hub, one raw file per event, and offer its sources.

Each run refetches a fixed window and writes changed events, with a content hash for each version.
The raw file records rewrites so an edited occurrence can be offered until the queue has seen it.
A listing error writes nothing.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import quote
from zoneinfo import ZoneInfo

import yaml

from hubcore.queue import content_version
from hubcore.settings import Settings, SettingsError, load
from hubcore.versions import CALENDAR_DESCRIPTION_WITHHELD as WITHHELD
from hubhost.capture_settings import adapter_path, adapter_table, read_capture_bin_dir
from hubhost.google import (
    HTTP_TIMEOUT,
    conference_links,
    get_bytes,
    google_session,
    iter_items,
)
from hubhost.hub_meetings import title_keys
from hubhost.hub_thread import (
    Version,
    Writer,
    dated_file,
    dry_writer,
    held_files,
    locked_writer,
    one_line,
    read_header,
)
from hubhost.mail_keys import People, mail_domain, meeting_keys, owner_frame
from hubhost.offers import offer
from hubhost.people_pass import offer_calendar_people
from hubhost.process import clean, run_process
from hubhost.vault_commit import GITLEAKS_CONFIG, secret_findings

DAYS_BACK = 7
DAYS_AHEAD = 14
RAW_TREE = "raw/calendar"
PAGE_SIZE = 250
SOURCE_PREFIX = "calendar:"
EVENTS_URL = "https://www.googleapis.com/calendar/v3/calendars/{calendar_id}/events"
# The id names the file, so it must be a plain file name; Google's ids are base32hex and `_`.
EVENT_ID = re.compile(r"[A-Za-z0-9_-]{1,200}")
DRY_PATHS = 3
# A series edited from one occurrence on is split into a new series named `<id>_R<when>`.
SPLIT_SERIES = re.compile(r"_R\d{8}(T\d{6}Z?)?$")
# Where to work and when the owner is away name no party and hold no commitment; the agent reads
# them from the calendar itself.
UNOFFERED_TYPES = frozenset({"workingLocation", "outOfOffice"})
STATUSES = frozenset({"confirmed", "tentative", "cancelled"})
FIELD_LINES = (("Title", "title"), ("Start", "start"), ("End", "end"))
# Group calendars and rooms are invited by address, but they name no organization.
CALENDAR_MAIL = "calendar.google.com"

# Reads one URL's JSON reply.
Get = Callable[[str], dict]


@dataclass(frozen=True)
class CalendarSettings:
    credentials: Path
    calendar_id: str
    days_back: int
    days_ahead: int
    raw_tree: str
    bin_dir: str | None


def read_calendar_settings(settings: Settings, tokens: Path | None) -> CalendarSettings:
    table = adapter_table(settings.extra, "calendar")
    credentials = tokens or adapter_path(table, "credentials", "calendar", required=True)
    assert credentials is not None
    calendar_id = table.get("calendar_id", "primary")
    if not isinstance(calendar_id, str) or not calendar_id.strip():
        raise SettingsError("[calendar] calendar_id: expected a nonempty string")
    days_back = table.get("days_back", DAYS_BACK)
    days_ahead = table.get("days_ahead", DAYS_AHEAD)
    if type(days_back) is not int or days_back < 0:
        raise SettingsError("[calendar] days_back: expected a nonnegative integer")
    if type(days_ahead) is not int or days_ahead < 0:
        raise SettingsError("[calendar] days_ahead: expected a nonnegative integer")
    value = table.get("raw_tree", RAW_TREE)
    if not isinstance(value, str) or not value.strip():
        raise SettingsError("[calendar] raw_tree: expected a relative folder under hub.root")
    tree = Path(value)
    target = (settings.root / tree).resolve()
    if (
        tree.is_absolute()
        or ".." in tree.parts
        or not tree.parts
        or tree.parts[0] == ".git"
        or target == settings.root
        or not target.is_relative_to(settings.root)
        or target.is_relative_to(settings.root / ".git")
    ):
        raise SettingsError("[calendar] raw_tree: expected a relative folder under hub.root")
    return CalendarSettings(
        credentials, calendar_id, days_back, days_ahead, tree.as_posix(), read_capture_bin_dir(settings)
    )


@dataclass(frozen=True)
class Event:
    """One event version as the vault keeps it: its file's day, header and description."""

    event_id: str
    day: date
    header: dict
    description: str
    resource_addresses: frozenset[str] = frozenset()


@dataclass
class Result:
    listed: int = 0
    # Every listed event's id, in listing order.
    ids: list[str] = field(default_factory=list)
    written: list[str] = field(default_factory=list)
    # The written files that held an earlier capture of their event.
    rewritten: list[str] = field(default_factory=list)
    withheld: list[str] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)
    # Unchanged or successfully written occurrences, before queue suppression.
    filed: dict[str, Event] = field(default_factory=dict)


def window(today: date, zone: ZoneInfo, days_back: int, days_ahead: int) -> tuple[datetime, datetime]:
    """From midnight days_back days ago to the end of the day days_ahead days ahead."""
    first = today - timedelta(days=days_back)
    last = today + timedelta(days=days_ahead + 1)
    return (
        datetime.combine(first, datetime.min.time(), zone),
        datetime.combine(last, datetime.min.time(), zone),
    )


def list_events(get: Get, start: datetime, end: datetime, calendar_id: str) -> list[dict]:
    """Every event in the window, deleted ones included, one entry per recurring occurrence."""
    query: dict[str, str | int] = {
        "timeMin": start.isoformat(),
        "timeMax": end.isoformat(),
        "singleEvents": "true",
        "showDeleted": "true",
        "maxResults": PAGE_SIZE,
    }
    url = EVENTS_URL.format(calendar_id=quote(calendar_id, safe=""))
    return list(iter_items(get, url, query, "items"))


def _person(raw: Mapping) -> dict:
    found: dict[str, str | bool] = {"email": str(raw.get("email") or "")}
    if raw.get("displayName"):
        found["name"] = str(raw["displayName"])
    # Google marks the entry that is the calendar's owner.
    if raw.get("self"):
        found["self"] = True
    return found


def _attendee(raw: Mapping) -> dict:
    found = {**_person(raw), "response": str(raw.get("responseStatus") or "")}
    if raw.get("optional"):
        found["optional"] = True
    if raw.get("comment"):
        found["comment"] = str(raw["comment"])
    return found


def parse_event(raw: Mapping, zone: ZoneInfo, *, held_file: Path | None = None) -> Event | None:
    """The event as the vault keeps it, or None for an unfiled deletion with no start.

    Fields that change without the event changing (etag, updated, reminders) are left out, so an
    unchanged event renders the same bytes on every run.
    """
    event_id = str(raw.get("id") or "")
    if not EVENT_ID.fullmatch(event_id):
        raise ValueError(f"an event id that cannot name a file: {event_id[:40]!r}")
    bare_cancellation = raw.get("status") == "cancelled" and not raw.get("start")
    if bare_cancellation and held_file is not None and (held := _cancelled(held_file, event_id, zone)) is not None:
        return held
    # A cancelled occurrence may come back with only the start it was first given.
    start, end = raw.get("start") or raw.get("originalStartTime") or {}, raw.get("end") or {}
    timed = "dateTime" in start
    when = str(start.get("dateTime") or start.get("date") or "")
    if not when:
        if bare_cancellation and held_file is None:
            return None
        raise ValueError(f"event {event_id} has no start")
    day = datetime.fromisoformat(when).astimezone(zone).date() if timed else date.fromisoformat(when)
    attendees = raw.get("attendees") or []
    header: dict = {
        "type": "calendar-event",
        "source_id": f"{SOURCE_PREFIX}{event_id}",
        "event_id": event_id,
        "title": str(raw.get("summary") or "(no title)"),
        "status": str(raw.get("status") or "confirmed"),
        "start": when,
        "end": str(end.get("dateTime") or end.get("date") or ""),
        "all_day": not timed,
        "location": str(raw.get("location") or ""),
        "organizer": _person(raw.get("organizer") or {}),
        "attendees": sorted((_attendee(a) for a in attendees), key=lambda a: a["email"]),
        "link": str(raw.get("htmlLink") or ""),
        "conference_links": conference_links(raw),
    }
    if (raw.get("creator") or {}).get("self"):
        header["created_by_owner"] = True
    if raw.get("eventType") not in (None, "default"):
        header["event_type"] = str(raw["eventType"])
    if raw.get("recurringEventId"):
        header["recurring_event_id"] = str(raw["recurringEventId"])
    files = [
        {"title": str(a.get("title") or ""), "url": str(a.get("fileUrl") or "")} for a in raw.get("attachments") or []
    ]
    if files:
        header["attachments"] = files
    resource_addresses = frozenset(
        address
        for a in attendees
        if a.get("resource") is True and (address := str(a.get("email") or "").strip().lower())
    )
    return Event(event_id, day, header, str(raw.get("description") or "").strip(), resource_addresses)


def known_status(header: Mapping) -> str:
    status = str(header.get("status") or "")
    return status if status in STATUSES else "unknown"


def _named(person: Mapping) -> str:
    name, mail = clean(person.get("name") or ""), clean(person.get("email") or "")
    return f"{name} <{mail}>" if name else mail


def fields(header: Mapping) -> list[str]:
    """The event's fields as plain lines for the body, which is all a librarian reads.

    Responses stay in the header only: who accepted is not the event's content. Free text is
    kept to one line, so a title cannot add a field line of its own.
    """
    lines = [f"{name}: {clean(header[key])}" for name, key in FIELD_LINES]
    lines.append(f"Status: {known_status(header)}")
    if header.get("location"):
        lines.append(f"Location: {clean(header['location'])}")
    if header.get("event_type"):
        lines.append(f"Type: {clean(header['event_type'])}")
    if header.get("recurring_event_id"):
        lines.append("Series: one occurrence of a recurring event")
    if (header.get("organizer") or {}).get("email"):
        lines.append(f"Organizer: {_named(header['organizer'])}")
    attendees = header.get("attendees") or []
    if attendees:
        lines.append("Attendees:")
        lines += [f"- {_named(a)}" + (" (optional)" if a.get("optional") else "") for a in attendees]
    files = header.get("attachments") or []
    if files:
        lines.append("Attachments:")
        lines += [f"- {clean(a['title'])}" for a in files]
    return lines


def render(event: Event, withhold: bool = False) -> str:
    head = yaml.safe_dump(event.header, sort_keys=False, allow_unicode=True, width=1000)
    description = WITHHELD if withhold and event.description else event.description
    body = "\n".join(fields(event.header)) + (f"\n\n{description}" if description else "")
    return f"---\n{head}---\n\n{body}\n"


def changed(vault: Path, events: Iterable[tuple[str, Event]]) -> list[tuple[str, Event]]:
    """The events whose file is missing or differs, with the path each is written to."""
    due: list[tuple[str, Event]] = []
    for relative, event in events:
        file = vault / relative
        kept = file.read_text(encoding="utf-8") if file.is_file() else None
        # A file kept with its description withheld is current while the event is unchanged.
        if kept in (render(event), render(event, withhold=True)):
            continue
        if kept is not None and event.header.get("recurring_event_id"):
            event = replace(event, header={**event.header, "rewritten": True})
            if kept in (render(event), render(event, withhold=True)):
                continue
        due.append((relative, event))
    return due


def _scanned(vault: Path, due: list[tuple[str, Event]], result: Result, bin_dir: str | None) -> list[tuple[str, bytes]]:
    """Each due file's text, with a description the vault's secret scan flags withheld.

    The scan runs before anything is staged, since staging stores the text in the vault.
    """
    config = vault / GITLEAKS_CONFIG
    texts = [render(event) for _, event in due]
    flagged = sorted(secret_findings(texts, config, bin_dir=bin_dir))
    blocked: set[int] = set()
    if flagged:
        for at in flagged:
            texts[at] = render(due[at][1], withhold=True)
        result.withheld = [due[at][0] for at in flagged]
        blocked = {flagged[at] for at in secret_findings([texts[at] for at in flagged], config, bin_dir=bin_dir)}
        result.problems += [f"{due[at][0]} was not written: the secret scan flags its header" for at in sorted(blocked)]
    return [(relative, texts[at].encode("utf-8")) for at, (relative, _) in enumerate(due) if at not in blocked]


def _cancelled(file: Path, event_id: str, zone: ZoneInfo) -> Event | None:
    """A bare cancellation of a held event: the held fields, with only the status changed."""
    header = read_header(file)
    if not header.get("start"):
        return None
    body = file.read_text(encoding="utf-8", errors="replace").split("\n---\n", 1)[-1].strip()
    description = body.split("\n\n", 1)[1] if "\n\n" in body else ""
    return Event(event_id, event_day(header, zone), {**header, "status": "cancelled"}, description)


def capture(vault: Path, raw_events: list[dict], zone: ZoneInfo, writer: Writer, config: CalendarSettings) -> Result:
    """Write every new or changed event in one commit; an unchanged event writes nothing."""
    result = Result(listed=len(raw_events))
    events: list[tuple[str, Event]] = []
    held = held_files(vault, config.raw_tree)
    for raw in raw_events:
        previous = held.get(str(raw.get("id") or ""))
        try:
            event = parse_event(raw, zone, held_file=vault / previous if previous else None)
        except ValueError as error:
            result.problems.append(str(error))
            continue
        if event is not None:
            relative = dated_file(config.raw_tree, event.day, event.event_id, held)
            events.append((relative, event))
    result.ids = [event.event_id for _, event in events]
    due = changed(vault, events)
    changing = {relative for relative, _ in due}
    result.filed = {relative: event for relative, event in events if relative not in changing}
    if not due:
        return result
    existed = {relative for relative, _ in due if (vault / relative).is_file()}
    files = _scanned(vault, due, result, config.bin_dir)
    if not files:
        return result
    version = Version(tuple(files), (), f"calendar-raw: {len(files)} events")
    committed = writer(vault, version)
    if not committed.ok:
        detail = committed.said or committed.reason
        result.problems.append(f"{len(files)} events were not committed: {detail[-200:]}")
    else:
        result.written = [relative for relative, _ in files]
        result.rewritten = [relative for relative in result.written if relative in existed]
        written = set(result.written)
        result.filed.update((relative, event) for relative, event in due if relative in written)
    return result


def event_day(header: Mapping, zone: ZoneInfo) -> date:
    """The local day an event file's header starts on."""
    when = str(header["start"])
    if header.get("all_day"):
        return date.fromisoformat(when)
    return datetime.fromisoformat(when).astimezone(zone).date()


def party_mail(header: Mapping) -> list[str]:
    """The organizer's and attendees' addresses, without group calendars and rooms."""
    people = [header.get("organizer") or {}, *(header.get("attendees") or [])]
    found = (str(p.get("email") or "") for p in people if isinstance(p, Mapping))
    return list(dict.fromkeys(mail for mail in found if mail and not mail_domain(mail).endswith(CALENDAR_MAIL)))


def owner_took(header: Mapping, people: People) -> bool:
    """Whether the owner organized the event or accepted it, tentatively or not.

    Anyone can invite the owner and name any party in the invite, so an event the owner did not
    take settles nothing. Google's own marks say which entry is the owner, never an address.
    """
    organizer = header.get("organizer") or {}
    if organizer.get("self"):
        return True
    if header.get("created_by_owner") and mail_domain(str(organizer.get("email") or "")) in (people.own_domains):
        return True
    return any(
        isinstance(a, Mapping) and a.get("self") and a.get("response") in ("accepted", "tentative")
        for a in header.get("attendees") or []
    )


def calendar_rows(
    vault: Path,
    files: Iterable[str],
    people: People,
    scopes: Iterable[str],
    captured: date,
    zone: ZoneInfo,
) -> list[dict]:
    """One queue row per event file, keyed by its outside mail domains and the scopes its title names.

    Only an event the owner organized or accepted gives keys; any other is offered with none.
    A file's whole bytes are its version, so its sha is the fingerprint. Working-location and
    out-of-office events give none.
    """
    scopes = list(scopes)
    rows: list[dict] = []
    for relative in files:
        header = read_header(vault / relative)
        if not header.get("event_id") or header.get("event_type") in UNOFFERED_TYPES:
            continue
        title = str(header.get("title") or "")
        names = [str(p["name"]) for p in header.get("attendees") or [] if isinstance(p, dict) and p.get("name")]
        keys = (
            [
                *meeting_keys([{"emails": [mail]} for mail in party_mail(header)], people),
                *title_keys(title, scopes, names),
            ]
            if owner_took(header, people)
            else []
        )
        context = [
            "kind: calendar event",
            f"date: {event_day(header, zone).isoformat()}",
            f"captured: {captured.isoformat()}",
            f"title: {one_line(title)}",
            f"status: {known_status(header)}",
        ]
        rows.append(
            {
                "family": "calendar",
                "source_id": f"{SOURCE_PREFIX}{header['event_id']}",
                "path": relative,
                "context": "\n".join(context),
                "keys": list(dict.fromkeys(keys)),
                "fingerprint": content_version((vault / relative).read_bytes()),
            }
        )
    return rows


def _occurrence(vault: Path, relative: str, header: Mapping) -> tuple[str, str, str] | None:
    """A series occurrence's series id, start, and title with description; none for a one-off.

    A cancelled occurrence gives an empty start and content: it is routine and never offered.
    Times, status, attendees and attachments differ from one occurrence to the next without
    the meeting's content changing, so they are left out.
    """
    series = SPLIT_SERIES.sub("", str(header.get("recurring_event_id") or ""))
    if not series:
        return None
    if header.get("status") == "cancelled":
        return series, "", ""
    text = (vault / relative).read_text(encoding="utf-8", errors="replace")
    body = text.split("\n---\n", 1)[-1].strip()
    description = body.split("\n\n", 1)[1] if "\n\n" in body else ""
    return series, str(header.get("start") or ""), f"{header.get('title')}\n{description}"


def offered_files(
    vault: Path, ids: Iterable[str], raw_tree: str, rewritten: Iterable[str] = (), seen: Iterable[str] = ()
) -> list[str]:
    """Select listed events and unseen rewrites, skipping routine series occurrences.

    An occurrence captured for the first time is not offered when an earlier one of its series
    holds the same title and description. Its raw file carries a rewrite across runs until the
    queue has seen its source id. A routine cancellation is offered only if already seen.
    `rewritten` also lets a dry run preview offers before its rewrites are on disk.
    """
    held = held_files(vault, raw_tree)
    again, queued = set(rewritten), set(seen)
    first: dict[tuple[str, str], str] = {}
    occurrences: dict[str, tuple[str, str, str]] = {}
    pending: list[str] = []
    for event_id, relative in held.items():
        header = read_header(vault / relative)
        occurrence = _occurrence(vault, relative, header)
        if occurrence is None:
            continue
        occurrences[event_id] = occurrence
        series, start, body = occurrence
        if not start:
            continue
        known = first.get((series, body))
        if known is None or start < known:
            first[(series, body)] = start
        if (
            header.get("rewritten")
            and f"{SOURCE_PREFIX}{event_id}" not in queued
            and header.get("event_type") not in UNOFFERED_TYPES
        ):
            pending.append(event_id)
            again.add(relative)
    files: list[str] = []
    for event_id in dict.fromkeys([*ids, *pending]):
        relative = held.get(event_id)
        if relative is None:
            continue
        occurrence = occurrences.get(event_id)
        if (
            occurrence is None
            or f"{SOURCE_PREFIX}{event_id}" in queued
            or (occurrence[1] and relative in again)
            or first.get((occurrence[0], occurrence[2])) == occurrence[1]
        ):
            files.append(relative)
    return files


def seen_sources(binary: Path, settings: Path, timeout_seconds: float = 120) -> list[str]:
    """The calendar source ids the hub's queue holds."""
    command = [str(binary), "--settings", str(settings), "seen", "--prefix", SOURCE_PREFIX]
    result = run_process(command, settings.parent, "", os.environ, timeout_seconds)
    if result.exit_code or result.timed_out:
        said = " ".join((result.stdout + " " + result.stderr).split())[-200:]
        raise ValueError(f"the hub's calendar sources could not be listed: {said or 'no answer'}")
    return list(json.loads(result.stdout))


def describe(result: Result, rows: list[dict]) -> str:
    head = ", ".join(result.written[:DRY_PATHS])
    return (
        f"hub-calendar dry run: listed {result.listed} events, would write "
        f"{len(result.written)}, {len(result.withheld)} with the description withheld, and would "
        f"offer {len(rows)} held files; first written: {head}"
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="hub-calendar", description=__doc__)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--settings", type=Path, default=os.environ.get("HUB_SETTINGS") or None)
    parser.add_argument(
        "--tokens",
        type=Path,
        help="override the configured Google authorized-user JSON path",
    )
    # A wider window than the daily one, for a catch-up: the first and last day, inclusive.
    parser.add_argument("--since", type=date.fromisoformat)
    parser.add_argument("--until", type=date.fromisoformat)
    args = parser.parse_args(argv)
    rows: list[dict] = []
    try:
        if args.settings is None:
            raise SettingsError("no settings file; pass --settings or set HUB_SETTINGS")
        settings_path = args.settings.resolve()
        binary = Path(sys.executable).with_name("hub")
        hub = load(settings_path)
        config = read_calendar_settings(hub, args.tokens)
        vault, zone = hub.root, hub.timezone
        people = owner_frame(hub)
        writer = dry_writer if args.dry_run else locked_writer(hub.state / "publish.lock", bin_dir=config.bin_dir)
        today = datetime.now(zone).date()
        start, end = window(today, zone, config.days_back, config.days_ahead)
        if args.since:
            start = datetime.combine(args.since, datetime.min.time(), zone)
        if args.until:
            end = datetime.combine(args.until + timedelta(days=1), datetime.min.time(), zone)
        if start >= end:
            raise SettingsError("the calendar window must end after it starts")
        with google_session(config.credentials) as session:
            listed = list_events(
                lambda url: json.loads(get_bytes(url, session, timeout=HTTP_TIMEOUT)), start, end, config.calendar_id
            )
        result = capture(vault, listed, zone, writer, config)
        if not args.dry_run:
            headers = {relative: event.header for relative, event in result.filed.items()}
            resources = {address for event in result.filed.values() for address in event.resource_addresses}
            if problem := offer_calendar_people(hub, headers, resources):
                result.problems.append(f"people were not all offered: {one_line(problem)}")
        rows = calendar_rows(
            vault,
            offered_files(
                vault,
                result.ids,
                config.raw_tree,
                result.rewritten if args.dry_run else (),
                seen_sources(binary, settings_path),
            ),
            people,
            (scope for scope in hub.scopes if scope != "shared"),
            today,
            zone,
        )
        problem = "" if args.dry_run else offer(binary, settings_path, rows)
        if problem:
            result.problems.append(f"events were not queued for the hub: {problem}")
    except (OSError, ValueError, KeyError, RuntimeError, OverflowError) as error:
        result = Result(problems=[" ".join(str(error).split())[-200:]])
    for problem in result.problems:
        print(f"hub-calendar: {problem}")
    if args.dry_run and not result.problems:
        print(describe(result, rows))
    # A failing exit opens one scheduler incident, which repeats its alert only after the cooldown.
    return 1 if result.problems else 0


if __name__ == "__main__":
    sys.exit(main())
