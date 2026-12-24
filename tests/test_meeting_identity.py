from __future__ import annotations

import json
from pathlib import Path

import yaml

from hubhost.mail_keys import People
from hubhost.meeting_identity import match_label
from hubhost.wispr_meetings import Meeting, render

SAMPLES = Path(__file__).parent / "fixtures/wispr"


RAW = "custom/wispr"


class FixturePeople:
    def __init__(self, digest: str = "") -> None:
        self.digest = digest

    def resolve_email(self, address: str) -> str | None:
        return {"avery@example.com": "avery-example", "cedar.demo@example.com": "cedar-demo"}.get(address)

    def resolve_label(self, label: str) -> dict:
        return match_label(
            label,
            {
                "avery-example": ("Avery Example",),
                "cedar-demo": ("Cedar Demo", "Shared Name"),
                "dorian-fixture": ("Dorian Fixture", "Shared Name"),
            },
        )

    def person_id(self, person: str) -> str | None:
        return self.key_people().ids.get(person)

    def key_people(self) -> People:
        return People({}, {}, "")

    def identity_digest(self) -> str:
        return self.digest


def test_wispr_uses_email_keys_before_names_and_counts_only_named_speakers() -> None:
    data = json.loads((SAMPLES / "sample-meeting.json").read_text())
    data["attendees"] = [{"name": "Calendar Only"}]
    data["transcript"] = (
        "Typed Name: Email owns the identity.\nCedar Demo: Known name.\n"
        "Shared Name: Ambiguous.\nAvery Example: Unknown email.\n"
        "Speaker 5: Unassigned.\nDorian Fixture: Speaker missing from participants.\n"
    )
    people = {
        "user": {"name": "Owner Example", "email": "avery@example.com"},
        "participants": [
            {"name": "Typed Name", "emails": ["AVERY@EXAMPLE.COM"]},
            {"name": "Cedar Demo"},
            {"name": "Shared Name"},
            {"name": "Avery Example", "emails": ["unknown@example.com"]},
        ],
    }
    meeting = Meeting.parse(data, people)
    note, transcript = render(meeting, "2026/10/28/call", RAW, FixturePeople())
    for page in (note, transcript):
        fm = yaml.safe_load(page.split("---", 2)[1])
        entries = {row["label"]: row for row in fm["attendees"]}
        assert entries["Typed Name"]["slug"] == "avery-example"
        assert entries["Typed Name"]["emails"] == ["avery@example.com"]
        assert entries["Owner Example"]["slug"] == "avery-example"
        assert entries["Cedar Demo"]["slug"] == "cedar-demo"
        assert entries["Dorian Fixture"]["slug"] == "dorian-fixture"
        assert entries["Shared Name"]["tier"] == "unresolved"
        assert entries["Avery Example"]["tier"] == "unresolved"
        assert entries["Calendar Only"]["tier"] == "unresolved"
        assert fm["speaker_resolution"] == "3/5"
        assert fm["speakers_assigned"] == 5
        assert fm["speakers_total"] == 6


def test_multiple_participant_emails_do_not_pick_between_people() -> None:
    data = json.loads((SAMPLES / "sample-meeting.json").read_text())
    data["transcript"] = "Typed Name: A fact."
    people = {"participants": [{"name": "Typed Name", "emails": ["avery@example.com", "cedar.demo@example.com"]}]}
    note, _ = render(Meeting.parse(data, people), "2026/10/28/call", RAW, FixturePeople())
    fm = yaml.safe_load(note.split("---", 2)[1])
    assert next(row for row in fm["attendees"] if row["label"] == "Typed Name")["tier"] == "unresolved"


def test_one_registered_email_resolves_even_when_another_address_is_unknown() -> None:
    data = json.loads((SAMPLES / "sample-meeting.json").read_text())
    data["transcript"] = "Typed Name: A fact."
    people = {"participants": [{"name": "Typed Name", "emails": ["missing@example.com", "avery@example.com"]}]}
    note, _ = render(Meeting.parse(data, people), "2026/10/28/call", RAW, FixturePeople())
    fm = yaml.safe_load(note.split("---", 2)[1])
    assert next(row for row in fm["attendees"] if row["label"] == "Typed Name")["slug"] == "avery-example"


def test_email_overrides_a_name_key_owned_by_another_record() -> None:
    data = json.loads((SAMPLES / "sample-meeting.json").read_text())
    data["transcript"] = "Cedar Demo: A fact."
    people = {"participants": [{"name": "Cedar Demo", "emails": ["avery@example.com"]}]}
    note, _ = render(Meeting.parse(data, people), "2026/10/28/call", RAW, FixturePeople())
    fm = yaml.safe_load(note.split("---", 2)[1])
    assert next(row for row in fm["attendees"] if row["label"] == "Cedar Demo")["slug"] == "avery-example"
