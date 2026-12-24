from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from datetime import date, datetime
from pathlib import Path

import yaml
from test_meeting_identity import FixturePeople

from hubhost.hub_meetings import (
    SUMMARY_LEAD,
    SUMMARY_LEAD_UNNAMED,
    CalendarEvent,
    Signals,
    meeting_rows,
    meeting_status,
    offer_meetings,
    title_keys,
)
from hubhost.mail_keys import People, meeting_keys
from hubhost.wispr_meetings import Meeting, render

OWNER = "Dana Owner"
THEIRS, OURS = "01AAAAAAAAAAAAAAAAAAAAAAAA", "01BBBBBBBBBBBBBBBBBBBBBBBB"
PEOPLE = People(
    {"pat-reed": THEIRS, "sam-staff": OURS},
    {"pat-reed": "orchard", "sam-staff": "fernhill"},
    "fernhill",
    frozenset({"fernhill.example"}),
)


def test_meeting_status_reports_only_meeting_work(tmp_path: Path) -> None:
    with closing(sqlite3.connect(tmp_path / "queue.sqlite")) as db, db:
        db.executescript("""
            CREATE TABLE source_versions (family, source_id, version, path, state, seen_at);
            INSERT INTO source_versions VALUES
                ('document', 'report', 'v1', 'report.md', 'due', '2026-10-01'),
                ('meeting', 'meeting:call', 'v2', 'call.md', 'retrying', '2026-10-01'),
                ('meeting', 'meeting:prior', 'v1', 'prior.md', 'landed', '2026-09-30');
        """)
    status = meeting_status(tmp_path, [])
    assert status["due"] == 0
    assert status["retrying"] == 1
    assert status["receipts"] == []
    [receipt] = meeting_status(tmp_path, ["meeting:prior"])["receipts"]
    assert (receipt["source_id"], receipt["state"]) == ("meeting:prior", "landed")


def attendee(label: str, mail: str = "", slug: str = "") -> dict:
    return {
        "label": label,
        **({"emails": [mail]} if mail else {}),
        **({"slug": slug} if slug else {}),
    }


def write_meeting(
    vault: Path,
    day: str,
    stem: str,
    attendees: list[dict],
    transcript: bool = True,
    extra: dict | None = None,
) -> None:
    folder = vault / "raw/notes" / day
    folder.mkdir(parents=True, exist_ok=True)
    header = {
        "meeting_id": f"id-{stem}",
        "title": stem.title(),
        "type": "meeting",
        "attendees": attendees,
        **(extra or {}),
    }
    (folder / f"09-00-00-{stem}.md").write_text(f"---\n{yaml.safe_dump(header)}---\n# Summary\n", encoding="utf-8")
    if transcript:
        (folder / f"09-00-00-{stem}-transcript.md").write_text(
            "---\ntype: transcript\n---\n### A\nHello.\n", encoding="utf-8"
        )


def test_only_people_and_domains_outside_the_owners_organization_name_a_party() -> None:
    owner = attendee(OWNER, "dana@fernhill.example")
    staff = attendee("Sam Staff", "sam@fernhill.example", "sam-staff")
    orchard = attendee("Pat Reed", "pat@orchard.example", "pat-reed")
    assert meeting_keys([owner, staff], PEOPLE) == []
    assert meeting_keys([owner, staff, orchard], PEOPLE) == ["domain:orchard.example=orchard", THEIRS]
    # A public mailbox names no organization, and a known orchard visitor still does.
    assert meeting_keys([owner, attendee("Pat Reed", "pat.fixture@gmail.com", "pat-reed")], PEOPLE) == [THEIRS]
    # Staff filed under an orchard on their page, with no address captured, still name no party.
    assert meeting_keys([owner, attendee("Sam Staff", slug="sam-staff")], PEOPLE) == []
    # An invitee who takes the owner's display name does not make their own domain the owner's.
    assert meeting_keys([attendee(OWNER, "dana@museum.example")], PEOPLE) == ["domain:museum.example=museum"]
    # A longer domain gives no name, so two organizations under one suffix never share a scope.
    odd = [attendee("A", "a@one.co.uk"), attendee("B", "b@bad host.com")]
    assert meeting_keys(odd, PEOPLE) == ["domain:one.co.uk"]
    # With no owner domains on record, no domain is offered as outside.
    assert meeting_keys([orchard], People(PEOPLE.ids, PEOPLE.orgs, "fernhill")) == [THEIRS]


def test_each_recent_meeting_is_one_row_that_cites_its_transcript(tmp_path: Path) -> None:
    people = [
        attendee(OWNER, "dana@fernhill.example"),
        attendee("Pat Reed", "pat@orchard.example", "pat-reed"),
    ]
    write_meeting(tmp_path, "2026/01/05", "old", people)
    write_meeting(tmp_path, "2026/01/09", "kickoff", people)
    write_meeting(tmp_path, "2026/01/10", "notes-only", [], transcript=False)
    rows = meeting_rows(tmp_path, ["raw/notes"], date(2026, 1, 8), PEOPLE, summary=False)
    assert [row["source_id"] for row in rows] == ["meeting:id-kickoff", "meeting:id-notes-only"]
    assert rows[0]["path"] == "raw/notes/2026/01/09/09-00-00-kickoff-transcript.md"
    assert (
        rows[0]["context"]
        == f"kind: meeting transcript\ndate: 2026-01-09\ntitle: Kickoff\nattendees: {OWNER}, Pat Reed"
    )
    assert rows[0]["keys"] == ["domain:orchard.example=orchard", THEIRS]
    assert rows[1]["path"] == "raw/notes/2026/01/10/09-00-00-notes-only.md"
    assert rows[1]["context"].splitlines()[0] == "kind: meeting notes"
    # With the summary, a transcript's context carries the note's text as a guide; a note stands alone.
    guided = meeting_rows(tmp_path, ["raw/notes"], date(2026, 1, 8), PEOPLE)
    assert "# Summary" in guided[0]["context"] and guided[0]["path"].endswith("-transcript.md")
    assert "# Summary" not in guided[1]["context"]


def test_a_wispr_transcript_with_no_spoken_turns_falls_back_to_its_note(tmp_path: Path) -> None:
    stem = "2026/01/09/09-00-00-kickoff"
    created = "2026-01-09T09:00:00Z"
    meeting = Meeting("empty", "Planting", created, created, True, "Decided to ship.", "", "Speaker 1:", ())
    note, transcript = render(meeting, stem, "raw/notes")
    path = tmp_path / "raw/notes" / stem
    path.parent.mkdir(parents=True)
    path.with_suffix(".md").write_text(note)
    path.with_name(path.name + "-transcript.md").write_text(transcript)

    [row] = meeting_rows(tmp_path, ["raw/notes"], date(2026, 1, 8), PEOPLE)
    assert row["path"] == f"raw/notes/{stem}.md"
    assert row["context"].splitlines()[0] == "kind: meeting notes"


def test_a_transcript_context_says_how_many_speaker_labels_carry_a_name(tmp_path: Path) -> None:
    counts = {"speakers_assigned": 4, "speakers_total": 6}
    write_meeting(tmp_path, "2026/01/09", "weekly", [], extra=counts)
    write_meeting(tmp_path, "2026/01/09", "notes-only", [], transcript=False, extra=counts)
    rows = meeting_rows(tmp_path, ["raw/notes"], date(2026, 1, 8), PEOPLE, summary=False)
    lines = {row["source_id"]: row["context"].splitlines() for row in rows}
    assert "speaker labels: 4 of 6 carry a name" in lines["meeting:id-weekly"]
    assert not any(line.startswith("speaker labels") for line in lines["meeting:id-notes-only"])


def write_wispr(vault: Path, stem: str, transcript: str) -> None:
    created = "2026-01-09T09:00:00Z"
    meeting = Meeting(
        f"id-{stem}", stem.title(), created, created, True, "Dana sends the garden map.", "", transcript, ()
    )
    note, text = render(meeting, f"2026/01/09/09-00-00-{stem}", "raw/notes")
    path = vault / "raw/notes/2026/01/09" / f"09-00-00-{stem}"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.with_name(path.name + ".md").write_text(note)
    path.with_name(path.name + "-transcript.md").write_text(text)


def test_only_a_transcript_with_no_named_label_gets_the_lead_without_a_speaker_name(tmp_path: Path) -> None:
    write_wispr(tmp_path, "unnamed", "Speaker 1: I'll send the garden map tomorrow.\nSpeaker 1: Thanks, that works.")
    write_wispr(tmp_path, "named", "Dana Owner: I'll send the garden map tomorrow.\nPat Vale: Thanks, that works.")
    rows = meeting_rows(tmp_path, ["raw/notes"], date(2026, 1, 8), PEOPLE)
    context = {row["source_id"]: row["context"] for row in rows}
    assert SUMMARY_LEAD_UNNAMED in context["meeting:id-unnamed"]
    assert SUMMARY_LEAD not in context["meeting:id-unnamed"]
    # A transcript whose labels carry names keeps the lead that sends the writer to those names.
    assert SUMMARY_LEAD in context["meeting:id-named"]
    assert SUMMARY_LEAD_UNNAMED not in context["meeting:id-named"]


def test_offering_reports_a_hub_that_refuses(tmp_path: Path) -> None:
    hub = tmp_path / "hub"
    hub.write_text(
        "#!/bin/sh\n"
        'cp "$5" "$(dirname "$0")/seen.jsonl"\n'
        '[ -f "$(dirname "$0")/fail" ] && { echo "scope: unknown"; exit 2; }\n'
        "exit 0\n"
    )
    hub.chmod(0o755)

    class OfferPeople(FixturePeople):
        def key_people(self) -> People:
            return PEOPLE

    att = [attendee("Pat Reed", "pat@orchard.example", "pat-reed")]
    write_meeting(tmp_path, "2026/01/05", "old", att)
    write_meeting(tmp_path, "2026/01/09", "kickoff", att)
    signals = Signals(scopes=("kickoff",))
    args = (tmp_path, tmp_path / "hub.toml", hub, ["raw/notes"], date(2026, 1, 8), OfferPeople(), signals)
    assert offer_meetings(*args) == ""
    [row] = [json.loads(line) for line in (tmp_path / "seen.jsonl").read_text().splitlines()]
    assert row["family"] == "meeting"
    assert row["source_id"] == "meeting:id-kickoff"
    assert row["path"] == "raw/notes/2026/01/09/09-00-00-kickoff-transcript.md"
    assert row["keys"] == ["domain:orchard.example=orchard", THEIRS, "name:kickoff=kickoff"]
    (tmp_path / "fail").write_text("")
    assert offer_meetings(*args) == "scope: unknown"
    assert offer_meetings(tmp_path, tmp_path / "hub.toml", hub, [], date(2026, 1, 8), OfferPeople(), signals) == ""


def keys_of(tmp_path: Path, title: str, events: dict, scopes: list[str], created: str = "") -> list[str]:
    vault = tmp_path / "vault"
    vault.mkdir(exist_ok=True)
    for old in vault.glob("raw/notes/*/*/*/*"):
        old.unlink()
    write_meeting(
        vault,
        "2026/01/09",
        "m",
        [attendee(OWNER)],
        extra={"title": title, **({"created": created} if created else {})},
    )
    rows = meeting_rows(
        vault,
        ["raw/notes"],
        date(2026, 1, 8),
        PEOPLE,
        summary=False,
        signals=Signals(events, tuple(scopes)),
    )
    return rows[0]["keys"]


def test_a_title_naming_one_scope_gives_a_name_key_and_two_scopes_give_two(tmp_path: Path) -> None:
    scopes = ["orchard", "fern-bed", "museum"]
    assert keys_of(tmp_path, "ORCHARD seed fair", {}, scopes) == ["name:orchard=orchard"]
    assert keys_of(tmp_path, "Fern Bed tour", {}, scopes) == ["name:fern-bed=fern-bed"]
    assert keys_of(tmp_path, "Fern-Bed tour", {}, scopes) == ["name:fern-bed=fern-bed"]
    assert keys_of(tmp_path, "Orchard and Museum", {}, scopes) == ["name:orchard=orchard", "name:museum=museum"]
    # A scope name inside a longer word is not a mention.
    assert keys_of(tmp_path, "Orchardville planting, amuseum", {}, scopes) == []


def test_a_title_never_names_the_owner_or_shared_scope(tmp_path: Path) -> None:
    scopes = ["orchard", "owner", "shared"]
    assert keys_of(tmp_path, "Owner and shared review with Orchard", {}, scopes) == ["name:orchard=orchard"]


def test_a_scope_word_in_an_attendees_name_is_not_an_orchard(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    write_meeting(
        vault,
        "2026/01/09",
        "m",
        [attendee("Pat Reed"), attendee(OWNER)],
        extra={"title": "Casey/Reed 1:1"},
    )
    write_meeting(vault, "2026/01/09", "n", [attendee(OWNER)], extra={"title": "Reed seed list"})
    rows = meeting_rows(
        vault,
        ["raw/notes"],
        date(2026, 1, 8),
        PEOPLE,
        summary=False,
        signals=Signals({}, ("reed",)),
    )
    assert [row["keys"] for row in rows] == [[], ["name:reed=reed"]]


def test_a_title_with_an_apostrophe_in_a_name_keys_the_scope() -> None:
    scopes = ["ohara-seed-bank"]
    for title in ("O'Hara Seed Bank kickoff", "O\u2019Hara Seed Bank kickoff"):
        assert title_keys(title, scopes) == ["name:ohara-seed-bank=ohara-seed-bank"]


def test_a_possessive_orchard_name_still_keys_the_scope() -> None:
    for title in ("Orchard's weekly review", "Orchard\u2019s weekly review"):
        assert title_keys(title, ["orchard"]) == ["name:orchard=orchard"]


def test_simultaneous_calendar_titles_need_a_unique_start(tmp_path: Path) -> None:
    events = {
        ("2026-01-09", "weekly sync"): [
            CalendarEvent(datetime.fromisoformat("2026-01-09T15:00:00Z"), ("pat@orchard.example",)),
            CalendarEvent(datetime.fromisoformat("2026-01-09T19:00:00Z"), ("morgan@museum.example",)),
        ],
    }
    assert keys_of(tmp_path, "Weekly Sync", events, [], "2026-01-09T15:03:00Z") == ["domain:orchard.example=orchard"]
    assert keys_of(tmp_path, "Weekly Sync", events, [], "2026-01-09T17:00:00Z") == []
