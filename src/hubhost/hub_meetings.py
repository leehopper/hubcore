"""Offers captured meetings to the hub's queue, each with its context lines and first-party keys.

No model. A meeting's transcript is its source, because a record must quote what was said; the
vendor's note is the source when no transcript with speech was captured.
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Iterable, Mapping
from contextlib import closing
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta, tzinfo
from pathlib import Path
from typing import NamedTuple

from hubcore.scope import unaccented
from hubhost import hub_thread, mail_keys, offers
from hubhost.meeting_identity import MeetingPeople

# Scopes of the owner and their own organization, which no meeting title can name as an outside party.
OWN_SCOPES = frozenset({"owner", "shared"})
# How far a meeting's start may sit from its calendar event's.
MATCH_WITHIN = timedelta(minutes=10)
SUMMARY_CHARS = 6000
SUMMARY_LEAD = (
    "automatic summary of this meeting, written by the note-taking tool. It is not the source and "
    "can be wrong about who said what. Use it to see which commitments and decisions mattered, then "
    "find each in the transcript below: record only what the transcript shows, in the speaker's name "
    "the transcript gives, and quote only the transcript."
)
# With no named label the transcript has no speaker name to give, so this lead says nothing about
# attribution; each hub's writer brief holds that rule.
SUMMARY_LEAD_UNNAMED = (
    "automatic summary of this meeting, written by the note-taking tool. It is not the source and "
    "can be wrong about who said what. Use it to see which commitments and decisions mattered, then "
    "find each in the transcript below: record only what the transcript shows, and quote only the transcript."
)
SUMMARY_END = "end of the automatic summary"


@dataclass(frozen=True)
class Signals:
    # Calendar events and the scope names a title can mention.
    calendar: Mapping[tuple[str, str], list[CalendarEvent]] = field(default_factory=dict)
    scopes: tuple[str, ...] = ()


class CalendarEvent(NamedTuple):
    start: datetime | None
    emails: tuple[str, ...]


def instant(value: object) -> datetime | None:
    """A timestamp as an aware datetime (a naive one is taken as UTC), or none when unreadable."""
    try:
        moment = value if isinstance(value, datetime) else datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


def calendar_events(vault: Path, tree: str | None, zone: tzinfo) -> dict[tuple[str, str], list[CalendarEvent]]:
    """Index captured events by local start day and casefolded title."""
    events: dict[tuple[str, str], list[CalendarEvent]] = {}
    if tree is None:
        return events
    for file in sorted((vault / tree).rglob("*.md")):
        try:
            header = hub_thread.read_header(file)
        except OSError:
            continue
        if header.get("status") == "cancelled" or header.get("event_type") in ("workingLocation", "outOfOffice"):
            continue
        start = instant(header.get("start"))
        title = str(header.get("title") or "")
        if start is None or not title:
            continue
        # All-day starts are already local dates, and rescheduled events can stay in their old folders.
        day = start.date() if header.get("all_day") else start.astimezone(zone).date()
        attendees = header.get("attendees")
        parties = [header.get("organizer"), *(attendees if isinstance(attendees, list) else [])]
        addresses = (party.get("email") for party in parties if isinstance(party, dict))
        mails = tuple(
            dict.fromkeys(
                address
                for address in addresses
                if isinstance(address, str)
                and address
                and not mail_keys.mail_domain(address).endswith("calendar.google.com")
            )
        )
        events.setdefault((day.isoformat(), title.casefold()), []).append(CalendarEvent(start, mails))
    return events


def event_emails(events: list[CalendarEvent], created: object, tolerance: timedelta = MATCH_WITHIN) -> list[str]:
    """Addresses of the event the meeting is, or none when there is no single match.

    Several events with one title on one day may be different meetings, so the meeting's own
    start picks one; no single match gives nothing, since a wrong scope key is never undone.
    """
    if len(events) > 1:
        start = instant(created)
        events = [e for e in events if start and e.start and abs(e.start - start) <= tolerance]
    return list(events[0].emails) if len(events) == 1 else []


def title_keys(title: str, scopes: Iterable[str], labels: Iterable[str] = ()) -> list[str]:
    """A `name:` key for each outside scope the title names as a whole word.

    A hyphenated name also matches with spaces. A scope with a word in an attendee's label is
    skipped: a scope name can also be a surname, and a wrong scope key is never undone.
    The title is read twice: with an apostrophe splitting words, so a possessive still names
    its party, and with apostrophes dropped, so a name that holds one reads as one word.
    """
    folded = unaccented(title)
    readings = [" ".join(re.findall(r"[a-z0-9]+", text)) for text in (folded, re.sub(r"['\u2019]", "", folded))]
    people = set(re.findall(r"[a-z0-9]+", unaccented(" ".join(labels))))
    return [
        f"name:{scope}={scope}"
        for scope in scopes
        if scope not in OWN_SCOPES
        and not people & set(scope.split("-"))
        and any(
            re.search(rf"(?<![a-z0-9]){re.escape(' '.join(scope.split('-')))}(?![a-z0-9])", words) for words in readings
        )
    ]


def _summary(note: Path) -> str:
    """The note's own text: the vendor's automatic summary, without its header or a transcript section."""
    text = note.read_text(encoding="utf-8", errors="replace")
    end = text.find("\n---", 3) if text.startswith("---") else -1
    body = text[text.find("\n", end + 1) + 1 :] if end >= 0 else text
    cut = body.find("\n## Transcript")
    return (body[:cut] if cut >= 0 else body).strip()[:SUMMARY_CHARS]


def meeting_day(tree: Path, note: Path) -> date | None:
    """The day a captured note is filed under, or none for a transcript or a file outside a day folder."""
    if note.name.endswith("-transcript.md"):
        return None
    try:
        return date(*(int(part) for part in note.relative_to(tree).parts[:3]))
    except ValueError:
        return None


def meeting_id(note: Path) -> str:
    """The id the note's header gives its meeting, empty when it gives none."""
    header = hub_thread.read_header(note)
    return str(header.get("meeting_id") or "")


def _wispr_has_speech(transcript: Path) -> bool:
    body = transcript.read_text(encoding="utf-8", errors="replace").partition("\n---\n")[2]
    # Each rendered turn has a speaker heading, even if no words follow it.
    turns = re.split(r"\n\n### [^\n]+\n\n", body)[1:]
    return any(turn.strip() for turn in turns)


def meeting_row(
    vault: Path,
    note: Path,
    day: date,
    people: mail_keys.People,
    *,
    summary: bool = True,
    signals: Signals = Signals(),  # Frozen, so a shared default is safe.
) -> dict | None:
    """The queue row for one captured meeting note, or none when its header names no meeting."""
    header = hub_thread.read_header(note)
    meeting = str(header.get("meeting_id") or "")
    if not meeting:
        return None
    transcript = note.with_name(note.stem + "-transcript.md")
    has_transcript = transcript.exists() and (header.get("source") != "wispr" or _wispr_has_speech(transcript))
    source = transcript if has_transcript else note
    attendees = [a for a in header.get("attendees") or [] if isinstance(a, dict)]
    names = list(dict.fromkeys(str(a["label"]) for a in attendees if a.get("label")))
    title = str(header.get("title") or "")
    found = signals.calendar.get((day.isoformat(), title.casefold()), [])
    event = [{"emails": [m]} for m in event_emails(found, header.get("created"))]
    keys = [
        *mail_keys.meeting_keys(attendees + event, people),
        *title_keys(title, signals.scopes, names),
    ]
    kind = "transcript" if source is transcript else "notes"
    context = [f"kind: meeting {kind}", f"date: {day.isoformat()}"]
    if header.get("title"):
        context.append(f"title: {header['title']}")
    if names:
        context.append("attendees: " + ", ".join(names))
    labels = header.get("speakers_assigned"), header.get("speakers_total")
    unnamed = False
    if kind == "transcript" and all(isinstance(n, int) for n in labels):
        unnamed = labels[0] == 0
        line = f"speaker labels: {labels[0]} of {labels[1]} carry a name"
        context.append(line + (", so the transcript does not show who spoke" if unnamed else ""))
    guide = _summary(note) if summary and source is transcript else ""
    if guide:
        context.append((SUMMARY_LEAD_UNNAMED if unnamed else SUMMARY_LEAD) + "\n" + guide + "\n" + SUMMARY_END)
    return {
        "family": "meeting",
        "source_id": f"meeting:{meeting}",
        "path": str(source.relative_to(vault)),
        "context": "\n".join(context),
        "keys": list(dict.fromkeys(keys)),
    }


def meeting_rows(
    vault: Path,
    trees: Iterable[str],
    since: date,
    people: mail_keys.People,
    *,
    until: date | None = None,
    captured: Iterable[tuple[Path, date]] = (),
    summary: bool = True,
    signals: Signals = Signals(),  # Frozen, so a shared default is safe.
) -> list[dict]:
    """One queue row per recent meeting or newly committed capture.

    With `summary`, a transcript's context carries the vendor's summary as a guide to what
    mattered. The transcript alone can miss commitments a summary lists;
    the summary alone drops most detail and gets speakers wrong.

    `signals.calendar` adds the outside domains of the event with the meeting's date and title;
    `signals.scopes` adds a key for each scope name the title holds.
    """
    notes: dict[Path, date] = {}
    for tree in trees:
        for note in sorted((vault / tree).glob("*/*/*/*.md")):
            day = meeting_day(vault / tree, note)
            if day is None or day < since or (until is not None and day > until):
                continue
            notes[note] = day
    notes.update(captured)
    return [
        row
        for note, day in notes.items()
        if (row := meeting_row(vault, note, day, people, summary=summary, signals=signals))
    ]


def offer_meetings(
    vault: Path,
    settings: Path,
    binary: Path,
    trees: Iterable[str],
    since: date,
    people: MeetingPeople,
    signals: Signals,
    *,
    until: date | None = None,
    captured: Iterable[tuple[Path, date]] = (),
) -> str:
    """Queue recent meetings with all key signals. Return any offer failure."""
    rows = meeting_rows(vault, trees, since, people.key_people(), until=until, captured=captured, signals=signals)
    return offers.offer(binary, settings, rows)


def meeting_status(state: Path, sources: list[str]) -> dict:
    """Read meeting receipts from the core's queue without touching its state."""
    database = (state.resolve() / "queue.sqlite").as_uri() + "?mode=ro"
    counts = dict.fromkeys(("due", "retrying", "attention", "landed", "skipped"), 0)
    with closing(sqlite3.connect(database, uri=True)) as db:
        db.execute("BEGIN")
        counts.update(db.execute("SELECT state, count(*) FROM source_versions WHERE family = 'meeting' GROUP BY state"))
        rows = db.execute(
            """SELECT source_id, version, path, state FROM source_versions
               WHERE family = 'meeting' AND source_id IN (SELECT value FROM json_each(?))
               ORDER BY seen_at, source_id, version""",
            (json.dumps(sources),),
        ).fetchall()
    return {
        **counts,
        "receipts": [
            {"source_id": source, "version": version, "path": path, "state": status}
            for source, version, path, status in rows
        ],
    }
