from __future__ import annotations

import json
from pathlib import Path

import pytest

from hubcore.layout import subjects
from hubcore.people_holds import STATE
from hubcore.publish import git
from hubcore.scope import add_subject
from hubcore.settings import Settings
from hubhost.capture_documents import render_extract
from hubhost.cli import main
from hubhost.mail import message_link


def configure(path: Path, *, create: bool, org: str = "Fernhill") -> None:
    with path.open("a", encoding="utf-8") as stream:
        stream.write(
            f'\n[mail]\nown_org = {json.dumps(org)}\nown_domains = ["fernhill.example"]\n'
            'own_addresses = ["owner@fernhill.example"]\n'
            f"\n[capture]\nmake_people = {str(create).lower()}\n"
        )


def file(hub: Settings, relative: str, fields: dict) -> str:
    path = Path(hub.layout.sources) / relative
    (hub.root / path).parent.mkdir(parents=True, exist_ok=True)
    (hub.root / path).write_text(
        render_extract(fields, "participants:\n- name: Body Person\n  email: body@fernhill.example\n"), encoding="utf-8"
    )
    return path.as_posix()


def contact(name: str, email: str, **fields: object) -> dict:
    return {"name": name, "email": email, **fields}


def mail(
    hub: Settings,
    thread: str,
    participants: list,
    *,
    folder: str = "gmail/2013",
    mailbox: str = "owner@fernhill.example",
) -> str:
    return file(
        hub,
        f"{folder}/{thread}.md",
        {
            "type": "gmail-thread",
            "gmail_thread_id": thread,
            "participants": participants,
            "messages": [{"id": "abbadead", "sent": "2013-06-02T10:00:00Z", "link": message_link(mailbox, "abbadead")}],
        },
    )


def pass_cli(settings: Path, capsys: pytest.CaptureFixture[str], *args: str) -> dict:
    assert main(["people", "pass", "--settings", str(settings), *args]) == 0
    result = capsys.readouterr()
    assert not result.err
    return json.loads(result.out)


def read_report(report: Path) -> list[dict]:
    return [json.loads(line) for line in report.read_text(encoding="utf-8").splitlines()]


def snapshot(root: Path, *, ignore_suffixes: tuple[str, ...] = ()) -> dict[Path, tuple[bytes, int]]:
    return {
        path.relative_to(root): (path.read_bytes(), path.stat().st_mtime_ns)
        for path in root.rglob("*")
        if ".git" not in path.relative_to(root).parts and path.is_file() and not path.name.endswith(ignore_suffixes)
    }


def test_people_pass_skips_room_names_on_an_accepted_event(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    configure(settings_path, create=True)
    file(
        hub,
        "calendar/event.md",
        {
            "type": "calendar-event",
            "organizer": contact("Calendar Host", "host@fernhill.example"),
            "attendees": [
                contact("Owner Name", "owner@fernhill.example", self=True, response="accepted"),
                contact("2F-West - Ferns, W (8)", "2f-west-ferns-w8@fernhill.example"),
                contact("100: Seed Room 4", "room4@fernhill.example"),
            ],
        },
    )
    assert pass_cli(settings_path, capsys)["outcomes"] == {"made": 1, "skipped_no_full_name": 2, "skipped_owner": 1}
    assert [p.title for p in subjects(hub).values() if p.type == "person"] == ["Calendar Host"]


def test_people_pass_coalesces_exchange_and_usual_name_order(
    hub: Settings, settings_path: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    configure(settings_path, create=True)
    uid = add_subject(hub, "Eli Stone", "person", "shared", ())
    mail(hub, "abba1234", [contact("Stone, Eli", "eli@fernhill.example", sent_to=True)])
    file(
        hub,
        "files/item.md",
        {"type": "contact-list", "people": [contact("Eli Stone", "eli@fernhill.example")]},
    )
    report = tmp_path / "review.jsonl"
    assert pass_cli(settings_path, capsys, "--report", str(report))["outcomes"] == {"extended": 1}
    assert subjects(hub)[uid].keys == ("email:eli@fernhill.example",)
    (row,) = read_report(report)
    assert (row["name"], row["uid"]) == ("Eli Stone", uid)


def test_quiet_dry_run_previews_mail_creations_and_extensions(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    configure(settings_path, create=True)
    add_subject(hub, "Drew Contact", "person", "shared", ())
    mail(
        hub,
        "abba1234",
        [
            contact("Drew Contact", "drew@fernhill.example", sent_to=True),
            contact("New Contact", "new@fernhill.example", sent_to=True),
        ],
    )
    before = (git(hub, "rev-parse", "HEAD"), snapshot(hub.root), snapshot(hub.state))

    assert main(["people", "pass", "--settings", str(settings_path), "--quiet", "--dry-run"]) == 0
    result = capsys.readouterr()
    assert not result.err
    assert result.out.splitlines() == [
        "hub-people: Drew Contact would be extended",
        "hub-people: New Contact would be made",
    ]
    assert (git(hub, "rev-parse", "HEAD"), snapshot(hub.root), snapshot(hub.state)) == before


def test_people_pass_summary_omits_slack_without_settings(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    configure(settings_path, create=False)

    assert set(pass_cli(settings_path, capsys, "--dry-run")["by_family"]) == {"mail", "calendar", "meetings", "files"}
    assert pass_cli(settings_path, capsys, "--dry-run", "--family", "slack")["by_family"] == {}


def test_people_pass_skips_unanswered_calendar_invitations(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    configure(settings_path, create=True)
    for index, response in enumerate(({"response": "needsAction"}, {})):
        file(
            hub,
            f"calendar/invitation-{index}.md",
            {
                "type": "calendar-event",
                "organizer": contact("Calendar Host", f"host{index}@fernhill.example"),
                "attendees": [contact("Owner Name", "owner@fernhill.example", self=True, **response)],
            },
        )
    assert pass_cli(settings_path, capsys)["outcomes"] == {"skipped_owner": 1, "skipped_weak": 2}
    assert all(p.type != "person" for p in subjects(hub).values())


def test_people_pass_reads_all_families_and_repeats_without_changes(
    hub: Settings, settings_path: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    configure(settings_path, create=True)
    mail_page = mail(
        hub,
        "dabbadad",
        [
            contact("Sent Person", "Sent@fernhill.example", sent_to=True, trusted=True),
            contact("Verified Sender", "verified@fernhill.example", sent_to=False, trusted=True),
            contact("Unverified Sender", "weak@fernhill.example", sent_to=False, trusted=False),
            contact("Owner Name", "OWNER@fernhill.example", sent_to=True, trusted=True),
        ],
    )
    mail(hub, "cadacada", ["Legacy Name <legacy@fernhill.example>"], folder="gmail/accounts/side/1998")
    mail(
        hub,
        "daddaadd",
        [contact("Side Contact", "side@fernhill.example", sent_to=True)],
        folder="gmail/accounts/side/1999",
        mailbox="owner-alternate@fernhill.example",
    )
    # The owner's calendar alias is learned from a later page and excluded even from other families.
    calendar_page = file(
        hub,
        "calendar/1997/event.md",
        {
            "type": "calendar-event",
            "organizer": contact("Owner Name", "calendar-alias@fernhill.example"),
            "attendees": [
                contact("Calendar Guest", "guest@fernhill.example"),
                contact("Conference Room", "room@resource.calendar.google.com"),
            ],
        },
    )
    file(
        hub,
        "calendar/2001/accepted.md",
        {
            "type": "calendar-event",
            "organizer": contact("Field Organizer", "organizer@scope-a.example"),
            "attendees": [contact("Owner Name", "calendar-alias@fernhill.example", self=True, response="tentative")],
        },
    )
    file(
        hub,
        "calendar/2004/declined.md",
        {
            "type": "calendar-event",
            "organizer": contact("Declined Organizer", "declined@fernhill.example"),
            "attendees": [contact("Owner Name", "owner@fernhill.example", self=True, response="declined")],
        },
    )
    wispr_page = file(
        hub,
        "wispr/transcript.md",
        {
            "type": "transcript",
            "source": "wispr",
            "meeting_id": "wispr-one",
            "participants": [
                contact("Wispr Participant", "wispr@fernhill.example"),
                contact("Blocked Participant", "blocked@fernhill.example", trusted=False),
            ],
            "attendees": [{"label": "Wispr Participant", "emails": ["wispr@fernhill.example"]}],
        },
    )
    krisp_page = file(
        hub,
        "krisp/meeting.md",
        {
            "type": "meeting",
            "source": "krisp",
            "meeting_id": "krisp-one",
            "attendees": [
                {"label": "Krisp Participant", "emails": ["krisp@fernhill.example"]},
                {"label": "address-only@fernhill.example", "slug": "not-a-name"},
            ],
        },
    )
    file(
        hub,
        "notes/no-id.md",
        {"type": "note", "attendees": ["plain@fernhill.example"]},
    )
    listed_page = file(
        hub,
        "files/item.md",
        {
            "type": "contact-list",
            "people": [
                contact("Listed Person", "listed@fernhill.example"),
                contact("Owner Name", "calendar-alias@fernhill.example"),
                contact("Owner Name", "owner-alternate@fernhill.example"),
                contact("Listed", "short@fernhill.example"),
            ],
        },
    )
    file(
        hub,
        "slack/thread.md",
        {"type": "slack-thread", "participants": [contact("Slack Author", "slack@fernhill.example")]},
    )

    report = tmp_path / "people.jsonl"
    summary = pass_cli(settings_path, capsys, "--report", str(report))
    assert summary["outcomes"] == {
        "made": 8,
        "skipped_no_full_name": 3,
        "skipped_owner": 3,
        "skipped_resource": 1,
        "skipped_weak": 4,
    }
    assert summary["by_scope"]["scope-a"] == {"made": 1}
    assert {family: (counts["pages"], counts["made"]) for family, counts in summary["by_family"].items()} == {
        "mail": (3, 3),
        "calendar": (3, 2),
        "meetings": (3, 2),
        "files": (1, 1),
    }
    assert summary["by_family"]["mail"]["legacy_threads"] == summary["by_family"]["mail"]["missing_metadata"] == 1
    people = {person.title: person for person in subjects(hub).values() if person.type == "person"}
    assert {name: person.keys for name, person in people.items()} == {
        "Calendar Guest": ("email:guest@fernhill.example",),
        "Field Organizer": ("email:organizer@scope-a.example",),
        "Listed Person": ("email:listed@fernhill.example",),
        "Krisp Participant": ("email:krisp@fernhill.example",),
        "Sent Person": ("email:sent@fernhill.example",),
        "Side Contact": ("email:side@fernhill.example",),
        "Verified Sender": ("email:verified@fernhill.example",),
        "Wispr Participant": ("email:wispr@fernhill.example",),
    }
    assert people["Field Organizer"].org == "scope-a"
    assert people["Sent Person"].org == "Fernhill"

    rows = {row["name"]: row for row in read_report(report)}
    assert set(rows) == set(people)
    for row in rows.values():
        assert row["outcome"] == "made"
        assert row["uid"] == people[row["name"]].uid
        assert row["others"] == []
        assert (hub.root / row["path"]).is_file()
    assert rows["Sent Person"]["path"] == mail_page
    assert rows["Calendar Guest"]["path"] == calendar_page
    assert rows["Listed Person"]["path"] == listed_page
    assert rows["Wispr Participant"]["path"] == wispr_page
    assert rows["Krisp Participant"]["path"] == krisp_page

    before = (git(hub, "rev-parse", "HEAD"), snapshot(hub.root), snapshot(hub.state))
    assert pass_cli(settings_path, capsys)["outcomes"]["joined"] == 8
    assert (git(hub, "rev-parse", "HEAD"), snapshot(hub.root), snapshot(hub.state)) == before


def test_people_pass_dry_run_and_cross_scope_hold(
    hub: Settings, settings_path: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    configure(settings_path, create=True)
    uid = add_subject(hub, "Alex Same", "person", "scope-b", ())
    page = file(
        hub,
        "files/item.md",
        {
            "type": "contact-list",
            "people": [contact("Alex Same", "alex@scope-a.example"), contact("Make Person", "make@fernhill.example")],
        },
    )
    preview_settings = tmp_path / "preview.toml"
    missing_state = tmp_path / "absent-state"
    preview_settings.write_text(
        settings_path.read_text(encoding="utf-8").replace(str(hub.state), str(missing_state)), encoding="utf-8"
    )
    before = (git(hub, "rev-parse", "HEAD"), snapshot(hub.root), snapshot(hub.state))
    assert pass_cli(preview_settings, capsys, "--dry-run")["outcomes"] == {"made": 1, "name_held": 1}
    assert not missing_state.exists()

    report = tmp_path / "review.jsonl"
    assert pass_cli(preview_settings, capsys, "--dry-run", "--report", str(report))["outcomes"] == {
        "made": 1,
        "name_held": 1,
    }
    assert not missing_state.exists()
    assert (git(hub, "rev-parse", "HEAD"), snapshot(hub.root), snapshot(hub.state)) == before
    made, held = read_report(report)
    assert made["uid"]
    assert held == {
        "name": "Alex Same",
        "keys": ["email:alex@scope-a.example"],
        "scope": "scope-a",
        "org": "scope-a",
        "family": "files",
        "path": page,
        "evidence": "listed_person",
        "outcome": "name_held",
        "uid": "",
        "others": [uid],
    }

    assert pass_cli(settings_path, capsys)["outcomes"] == {"made": 1, "name_held": 1}
    assert not subjects(hub)[uid].keys
    saved = hub.state / STATE
    assert len(json.loads(saved.read_text(encoding="utf-8"))) == 1
    before = (git(hub, "rev-parse", "HEAD"), snapshot(hub.root), snapshot(hub.state))
    assert pass_cli(settings_path, capsys)["outcomes"] == {"joined": 1, "name_held": 1}
    assert (git(hub, "rev-parse", "HEAD"), snapshot(hub.root), snapshot(hub.state)) == before


def test_people_pass_attach_only_uses_one_eligible_pair_per_address(
    hub: Settings, settings_path: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    configure(settings_path, create=False)
    attached = add_subject(hub, "Paige Attach", "person", "shared", ())
    held = add_subject(hub, "Known Person", "person", "shared", ("email:known@fernhill.example",))
    mailed = mail(
        hub,
        "dabbadad",
        [
            contact("Paige", "PAIGE@fernhill.example", sent_to=True),
            contact("Weak Borrowed", "borrow@fernhill.example", sent_to=False, trusted=False),
            contact("Weak Spoof", "known@fernhill.example", sent_to=False, trusted=False),
            contact("Conflict One", "conflict@fernhill.example", sent_to=True),
        ],
    )
    listing = file(
        hub,
        "files/item.md",
        {
            "type": "contact-list",
            "people": [
                contact("Paige Attach", "paige@fernhill.example"),
                contact("PAIGE ATTACH", "PAIGE@fernhill.example"),
                contact("", "borrow@fernhill.example"),
                contact("Conflict Two", "CONFLICT@fernhill.example"),
                contact("Absent Person", "absent@fernhill.example"),
                contact("Support Person", "support@fernhill.example"),
            ],
        },
    )
    report = tmp_path / "review.jsonl"
    summary = pass_cli(settings_path, capsys, "--report", str(report))
    assert summary["outcomes"] == {
        "extended": 1,
        "name_conflict": 1,
        "role_mailbox": 1,
        "skipped_no_full_name": 1,
        "skipped_weak": 1,
        "unmatched": 1,
    }
    assert summary["by_family"]["files"]["offers"] == 3
    people = subjects(hub)
    assert {person.title for person in people.values() if person.type == "person"} == {"Paige Attach", "Known Person"}
    assert people[attached].keys == ("email:paige@fernhill.example",)
    assert not people[attached].org
    assert not people[held].aliases

    rows = {row["outcome"]: row for row in read_report(report)}
    assert rows["extended"]["path"] == listing
    assert rows["extended"]["uid"] == attached
    assert rows["unmatched"]["path"] == listing
    assert rows["unmatched"]["uid"] == ""
    assert rows["role_mailbox"]["keys"] == ["email:support@fernhill.example"]
    assert rows["name_conflict"]["name"] == ""
    assert {item["name"]: item["path"] for item in rows["name_conflict"]["names"]} == {
        "Conflict One": mailed,
        "Conflict Two": listing,
    }


def test_people_pass_lands_scoped_key_before_unscoped_key(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    configure(settings_path, create=True, org="")
    file(
        hub,
        "files/item.md",
        {
            "type": "contact-list",
            "people": [
                contact("Ada Fixture", "ada.fixture@gmail.com"),
                contact("Ada Fixture", "ada.fixture@scope-a.example"),
                contact("Ada Fixture", "afixture@fernhill.example"),
            ],
        },
    )
    assert pass_cli(settings_path, capsys)["outcomes"] == {"made": 1, "extended": 2}
    (ada,) = [person for person in subjects(hub).values() if person.type == "person"]
    assert ada.keys == (
        "email:afixture@fernhill.example",
        "email:ada.fixture@scope-a.example",
        "email:ada.fixture@gmail.com",
    )
    assert pass_cli(settings_path, capsys)["outcomes"] == {"joined": 3}
    assert subjects(hub)[ada.uid] == ada
