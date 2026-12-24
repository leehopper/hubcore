from __future__ import annotations

import json
import os
import sys
from contextlib import closing
from dataclasses import asdict, replace
from datetime import UTC, date, datetime
from pathlib import Path

import pytest
import yaml
from slack_fixtures import check, git

from hubcore import queue
from hubcore.layout import Subject, scopes, subjects
from hubcore.people import Offer, Offered, offer_people, same_names
from hubcore.records import Record, record_path, render
from hubcore.scope import Key, add_subject, add_subject_aliases, retire_identifier, settle
from hubcore.settings import Settings, load
from hubhost import people_pass
from hubhost.cli import main
from hubhost.filed_people import FiledOffer, meeting_offers, people_snapshot, slack_offers
from hubhost.people_settings import read_people_settings
from hubhost.roster import Profile
from hubhost.slack_author_cache import SlackAuthor
from hubhost.slack_settings import read_slack_settings

OWNER_SLACK_ID = "UOWNERDANA1"
MEETING_TREES = ("raw/krisp", "raw/wispr")


@pytest.fixture
def job_settings(tmp_path: Path) -> Settings:
    path = tmp_path / "people.toml"
    path.write_text(
        f"""[hub]
name = "fixture"
root = "{tmp_path / "hub"}"
state = "{tmp_path / "state"}"
branch = "main"
timezone = "Etc/UTC"
[owner]
name = "Dana Owner"
agent = "Fixture"
[scopes]
names = ["orchard"]
[mail]
own_org = "fernhill"
own_domains = [" FERNHILL.example "]
own_addresses = ["Dana@Fernhill.example", "Dana@Orchard.example"]
[capture]
make_people = true
[people]
meeting_trees = {json.dumps(MEETING_TREES)}
roster_path = "{tmp_path / "roster.json"}"
roster_command = {json.dumps([sys.executable, str(tmp_path / "list.py")])}
[slack]
workspace_url = "https://fixture.slack.com"
token_env = "FIXTURE_SLACK_TOKEN"
pins = []
owner_user_id = "{OWNER_SLACK_ID}"
users_cache = "{tmp_path / "slack/users.json"}"
author_cache = "{tmp_path / "slack/authors.json"}"
""",
        encoding="utf-8",
    )
    assert main(["--settings", str(path), "init"]) == 0
    settings = load(path)
    save_roster(settings, {})
    return settings


def save_roster(settings: Settings, people: dict[str, str]) -> Path:
    roster = read_people_settings(settings).roster_path
    assert roster is not None
    roster.write_text(json.dumps({"people": {key: {"name": name, "role": ""} for key, name in people.items()}}))
    return roster


def pass_people(settings: Settings, *args: str, quiet: bool = True) -> int:
    argv = [
        "--settings",
        str(settings.state.parent / "people.toml"),
        "people",
        "pass",
        "--family",
        "meetings",
        "--family",
        "slack",
        *args,
    ]
    return main([*argv, "--quiet"] if quiet else argv)


def profiles(roster: dict[str, dict[str, str]]) -> dict[str, Profile]:
    return {key: {"name": value["name"], "role": value.get("role", "")} for key, value in roster.items()}


def meeting_batch(settings: Settings, roster: dict[str, dict[str, str]]) -> list[Offer]:
    offered = meeting_offers(people_snapshot(settings), profiles(roster), MEETING_TREES)
    return [item.offer for item in (*offered.addresses, *offered.names)]


def slack_batch(
    settings: Settings, roster: dict[str, dict[str, str]], cache: Path, users: Path, earlier: tuple[Offer, ...] = ()
) -> list[Offer]:
    config = replace(read_slack_settings(settings), author_cache=cache, users_cache=users)
    addresses = [FiledOffer(offer, Path(), "meeting_attendee") for offer in earlier]
    return [item.offer for item in slack_offers(people_snapshot(settings), profiles(roster), config, addresses).offers]


def write_slack_cache(settings: Settings, rows: dict[str, SlackAuthor]) -> Path:
    path = read_slack_settings(settings).author_cache
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({sid: asdict(row) for sid, row in rows.items()}))
    return path


def write_slack_users(settings: Settings, *users: dict) -> Path:
    path = read_slack_settings(settings).users_cache
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(users))
    return path


def slack_page(settings: Settings, *ids: str) -> None:
    path = settings.root / "raw/slack/channel/thread.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n\n".join(f"**someone ({sid}) — 2026-01-01T00:00:00Z**\n\nA message." for sid in ids))


def meeting(settings: Settings, path: str, *attendees: dict | str, meeting_id: str = "") -> None:
    page = settings.root / path
    page.parent.mkdir(parents=True, exist_ok=True)
    header = {"attendees": list(attendees), "meeting_id": meeting_id}
    page.write_text(
        "---\n" + yaml.safe_dump(header) + "---\n\n### Prose Person\nprose@fernhill.example\n",
        encoding="utf-8",
    )


def queue_meeting(settings: Settings, path: str, slug: str, scope: str, second: int = 0) -> None:
    seen = datetime(2026, 1, 1, 0, 0, second, tzinfo=UTC)
    source = queue.Source(f"meeting:{slug}", f"{second:016x}", "meeting", path, scope, seen)
    with closing(queue.open_db(settings)) as db:
        queue.enqueue(db, source)


def file_record(settings: Settings, subject: str, slug: str) -> None:
    record = Record(subject, date(2026, 1, 1), "status", "A fact", "The fact", f"meeting:{slug}", "0" * 16)
    path = record_path(settings, record)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as stream:
        stream.write(render(record) + "\n")


def people(settings: Settings) -> dict[str, Subject]:
    return {person.title: person for person in subjects(settings).values() if person.type == "person"}


def test_only_meeting_headers_supply_people_and_owner_is_excluded(job_settings: Settings) -> None:
    settings = job_settings
    owner = add_subject(settings, "Dana Owner", "person", "shared", ("email:dana@fernhill.example",))
    add_subject_aliases(settings, owner, ["Dani Owner"])
    meeting(
        settings,
        "raw/krisp/nested/call.md",
        {"label": "Dana Owner", "emails": ["not-the-owner-address@fernhill.example"]},
        {"label": "Someone Else", "emails": ["DANA@ORCHARD.EXAMPLE"]},
        {"label": "Dana", "emails": ["different-dana@fernhill.example"]},
        {"label": "Dani Owner", "emails": ["different-dani@fernhill.example"]},
        {"label": "Dana O.", "emails": ["dana@fernhill.example"]},
        {"label": "Dana O.", "emails": ["dana.o@fernhill.example"]},
        {"label": "Guest", "emails": ["danaowner@orchard.example"]},
        {"label": "Sam Staff", "emails": [" SAM@FERNHILL.EXAMPLE "]},
    )
    meeting(
        settings,
        "raw/wispr/nested/call.md",
        {"label": "Jamie Staff", "emails": ["jamie@fernhill.example"]},
    )
    for path in (
        "raw/krisp/nested/call-transcript.md",
        "raw/notes/call.md",
        "raw/slack/call.md",
        "raw/calendar/call.md",
    ):
        meeting(settings, path, {"label": "Other Caller", "emails": ["other@fernhill.example"]})

    check(
        {offer.name: offer.keys for offer in meeting_batch(settings, {"dana-owner": {"name": "Dana Owner"}})},
        {
            "Sam Staff": ("email:sam@fernhill.example",),
            "Jamie Staff": ("email:jamie@fernhill.example",),
        },
    )


def test_address_party_uses_fernhill_roster_or_core_scope_settlement(job_settings: Settings) -> None:
    settings = job_settings
    settle(settings, [Key("domain:mail.museum.example", "east-museum")])
    roster = {
        "pat-c": {"name": "Pat Workshop"},
        "robin-blake": {"name": "Robin Blake"},
        "taylor-ray": {"name": "Taylor Ray"},
        "taylor-dane": {"name": "Taylor Dane"},
    }
    meeting(
        settings,
        "raw/wispr/call.md",
        {"label": "Sam Staff", "emails": ["sam@fernhill.example"]},
        {"label": "Pat Workshop", "emails": ["unrelated@orchard.example"]},
        {"label": "robinblake@orchard.example", "emails": ["robinblake@orchard.example"]},
        {"label": "Cameron Field", "emails": ["cameron@orchard-ops.example"]},
        {"label": "Jordan Field", "emails": ["jordan@mail.museum.example"]},
        {"label": "Other Caller", "emails": ["other@unknown.example"]},
        {"label": "Unmatched Caller", "emails": ["anyone.fixture@gmail.com"]},
        {"label": "Taylor", "emails": ["taylor@unknown.example"]},
    )

    check(
        {offer.name: (offer.keys, offer.scope, offer.org) for offer in meeting_batch(settings, roster)},
        {
            "Sam Staff": (("email:sam@fernhill.example",), "shared", "fernhill"),
            "Pat Workshop": (("email:unrelated@orchard.example",), "shared", "fernhill"),
            "Robin Blake": (("email:robinblake@orchard.example",), "shared", "fernhill"),
            "Cameron Field": (("email:cameron@orchard-ops.example",), "orchard", "orchard-ops"),
            "Jordan Field": (
                ("email:jordan@mail.museum.example",),
                "east-museum",
                "east-museum",
            ),
        },
    )
    check("unknown" in scopes(settings), False)


def test_orchard_attendee_with_a_conflicting_name_is_not_filed_as_a_colleague(job_settings: Settings) -> None:
    roster = {"sarah-smith": {"name": "Sarah Smith"}}
    meeting(
        job_settings,
        "raw/wispr/call.md",
        {"label": "Sam Smith", "emails": ["ssmith@orchard.example"]},
        {"label": "S. Smith", "emails": ["sarah.smith@orchard.example"]},
        {"label": "Guest 3", "emails": ["sarah_smith@orchard.example"]},
    )

    check(
        {key: (offer.scope, offer.org) for offer in meeting_batch(job_settings, roster) for key in offer.keys},
        {
            "email:ssmith@orchard.example": ("orchard", "orchard"),
            "email:sarah.smith@orchard.example": ("shared", "fernhill"),
            "email:sarah_smith@orchard.example": ("shared", "fernhill"),
        },
    )


def test_outside_addresses_cannot_use_the_roster_to_join_a_colleague(
    job_settings: Settings, capsys: pytest.CaptureFixture[str]
) -> None:
    settings = job_settings
    person = add_subject(
        settings,
        "Corin Fairbanks",
        "person",
        "orchard",
        ("email:corin.fairbanks@fernhill.example",),
        org="fernhill",
    )
    save_roster(settings, {"corin-fairbanks": "Corin Fairbanks"})
    roster = {"corin-fairbanks": {"name": "Corin Fairbanks"}}
    meeting(
        settings,
        "raw/wispr/invite.md",
        {"label": "Corin Fairbanks", "emails": ["cfairbanks@outside.example"]},
    )
    slack_page(settings, "UOUTSIDER01")
    author_cache = write_slack_cache(
        settings,
        {"UOUTSIDER01": SlackAuthor("Cfairbanks", True, "corin.fairbanks@outside.example", "TOUT", True, "")},
    )
    before = subjects(settings)[person]
    head = git(settings.root, "rev-parse", "HEAD")
    capsys.readouterr()

    check(pass_people(job_settings), 0)
    check(capsys.readouterr().out, "")
    check(subjects(settings)[person], before)
    check(git(settings.root, "rev-parse", "HEAD"), head)
    check(meeting_batch(settings, roster), [])
    check(slack_batch(settings, roster, author_cache, write_slack_users(settings)), [])


def test_address_names_prefer_label_then_roster_then_same_meeting_match(
    job_settings: Settings,
) -> None:
    settings = job_settings
    roster = {"erin-reed": {"name": "Erin Reed"}, "robin-blake": {"name": "Robin Blake"}}
    meeting(
        settings,
        "raw/krisp/call.md",
        {"label": "Eryn Reed", "emails": ["erin.reed@fernhill.example"]},
        {"label": "Guest  User", "emails": ["robinblake@fernhill.example"]},
        {"label": "Speaker_2", "emails": ["nicholas.decker@orchard.example"]},
        "Nico Decker",
        {"label": "Unattributed", "emails": ["sam.smith@fernhill.example"]},
        {"label": "Sam Smith", "emails": ["other@unknown.example"]},
        {"label": "Guest", "emails": ["jules.wright@fernhill.example"]},
        {"label": "Speaker 3", "emails": ["lane@fernhill.example"]},
        "Avery Lane",
        "Rory Lane",
    )
    meeting(settings, "raw/krisp/another.md", "Jules Wright")

    offers = meeting_batch(settings, roster)
    check(
        {offer.keys: offer.name for offer in offers},
        {
            ("email:erin.reed@fernhill.example",): "Eryn Reed",
            ("email:robinblake@fernhill.example",): "Robin Blake",
            ("email:nicholas.decker@orchard.example",): "Nico Decker",
        },
    )


def test_fuzzy_roster_matches_keep_orchard_attendees_in_the_orchard_scope(
    job_settings: Settings,
) -> None:
    settings = job_settings
    roster = {
        "sarah-smith": {"name": "Sarah Smith"},
        "daniel-brown": {"name": "Daniel Brown"},
    }
    meeting(
        settings,
        "raw/krisp/call.md",
        {"label": "Sarah Jones", "emails": ["sarah@orchard.example"]},
        {"label": "Guest", "emails": ["sarah@fernhill.example"]},
        "Dan Brown",
    )
    queue_meeting(settings, "raw/krisp/call.md", "call", "orchard")
    check(
        {offer.name: (offer.scope, offer.org) for offer in meeting_batch(settings, roster)},
        {"Sarah Jones": ("orchard", "orchard"), "Dan Brown": ("orchard", "")},
    )


def test_name_in_another_scope_is_held_instead_of_making_another_person(
    job_settings: Settings, capsys: pytest.CaptureFixture[str]
) -> None:
    settings = job_settings
    settle(settings, [Key("domain:other.example", "other")])
    for scope in ("orchard", "other"):
        path = f"raw/krisp/{scope}.md"
        meeting(settings, path, "Casey Lane")
        queue_meeting(settings, path, scope, scope)
    capsys.readouterr()

    check(pass_people(job_settings), 0)
    holder = people(settings)["Casey Lane"]
    check(capsys.readouterr().out, "")
    check(
        {person.scope: person.keys for person in subjects(settings).values() if person.type == "person"},
        {"orchard": ("slug:casey-lane-orchard",)},
    )
    [held] = same_names(settings).held
    check((held.name, held.scope, held.namesakes), ("Casey Lane", "other", (holder.uid,)))


def test_role_mailbox_is_skipped_quietly_without_making_a_person(
    job_settings: Settings, capsys: pytest.CaptureFixture[str]
) -> None:
    meeting(
        job_settings,
        "raw/krisp/call.md",
        {"label": "Garden Contact", "emails": ["info+events@fernhill.example"]},
    )
    capsys.readouterr()

    check(pass_people(job_settings), 0)
    check(capsys.readouterr().out, "")
    check(people(job_settings), {})


def test_one_word_address_labels_fall_back_and_never_become_aliases(
    job_settings: Settings, capsys: pytest.CaptureFixture[str]
) -> None:
    settings = job_settings
    corin = add_subject(settings, "Corin Fairbanks", "person", "shared", ("email:corin.fairbanks@fernhill.example",))
    morgan = add_subject(
        settings, "Morgan Sterne", "person", "shared", ("email:msterne@fernhill.example",), org="fernhill"
    )
    save_roster(settings, {"corin-fairbanks": "Corin Fairbanks", "morgan-sterne": "Morgan Sterne"})
    meeting(
        settings,
        "raw/krisp/call.md",
        {"label": "Cfairbanks", "emails": ["cfairbanks@orchard.example"]},
        {"label": "Msterne", "emails": ["msterne@fernhill.example"]},
        {"label": "Ndecker", "emails": ["ndecker@orchard.example"]},
        {"label": "Xnobody", "emails": ["xnobody@fernhill.example"]},
        "Nico Decker",
    )
    capsys.readouterr()

    check(pass_people(job_settings), 0)
    check(capsys.readouterr().out, "")
    found = people(settings)
    check(set(found), {"Corin Fairbanks", "Morgan Sterne", "Nico Decker"})
    check(found["Corin Fairbanks"].uid, corin)
    check(
        found["Corin Fairbanks"].keys,
        ("email:corin.fairbanks@fernhill.example", "email:cfairbanks@orchard.example"),
    )
    check(found["Morgan Sterne"].uid, morgan)
    check(found["Morgan Sterne"].aliases, ())
    check(found["Nico Decker"].keys, ("email:ndecker@orchard.example",))


def test_colleague_offers_reuse_the_unique_compatible_people_scope(
    job_settings: Settings, capsys: pytest.CaptureFixture[str]
) -> None:
    settings = job_settings
    joe = add_subject(
        settings, "Joseph Marsh", "person", "orchard", ("email:joe.marsh@fernhill.example",), org="FERNHILL"
    )
    add_subject_aliases(settings, joe, ["Joe Marsh"])
    sana = add_subject(settings, "Sana Staff", "person", "orchard", ("slug:sana-old",))
    # The meeting lookup folds accents, while the core's topic key distinguishes these titles.
    add_subject(settings, "Sána Staff", "person", "shared", ("email:sana@orchard.example",), org="orchard")
    save_roster(settings, {"joe-marsh": "Joe Marsh", "sana-staff": "Sana Staff"})
    meeting(
        settings,
        "raw/wispr/call.md",
        {"label": "JOE   Marsh", "emails": ["joe.marsh@orchard.example"]},
        {"label": "Sana Staff", "slug": "sana-staff"},
    )
    original = {person.uid for person in people(settings).values()}
    capsys.readouterr()

    check(pass_people(job_settings), 0)
    check(capsys.readouterr().out, "")
    found = {person.uid: person for person in subjects(settings).values() if person.type == "person"}
    check(set(found), original)
    check((found[joe].scope, found[joe].org), ("shared", "FERNHILL"))
    check(found[joe].keys, ("email:joe.marsh@fernhill.example", "email:joe.marsh@orchard.example"))
    check(
        (found[sana].scope, found[sana].org, found[sana].keys),
        ("orchard", "", ("slug:sana-old", "slug:sana-staff")),
    )


def test_name_only_people_use_roster_or_queue_scope_and_keep_renderer_slugs(
    job_settings: Settings,
) -> None:
    settings = job_settings
    roster = {"jo-staff": {"name": "Jo Staff"}}
    known = add_subject(settings, "Known Person", "person", "orchard", ("email:known@orchard.example",))
    meeting(
        settings,
        "raw/krisp/call.md",
        {"label": "Jo Staff", "slug": "joe-at-fernhill"},
        {"label": "Nia Field", "slug": "nia-at-museum"},
        {"label": "Élodie Marie Ng"},
        {"label": "Known Person", "slug": "new-known-slug"},
        "First",
        "Guest User",
        "Unknown Speaker",
        meeting_id="call",
    )
    queue_meeting(settings, "raw/krisp/call.md", "call", "shared")
    queue_meeting(settings, "raw/krisp/call-transcript.md", "call", "orchard", second=1)
    shared = next(
        subject.uid for subject in subjects(settings).values() if subject.type == "root" and subject.scope == "shared"
    )
    file_record(settings, shared, "call")

    check(
        {offer.name: (offer.keys, offer.scope, offer.org) for offer in meeting_batch(settings, roster)},
        {
            "Jo Staff": (("slug:joe-at-fernhill",), "shared", ""),
            "Nia Field": (("slug:nia-at-museum",), "orchard", ""),
            "Élodie Marie Ng": (("slug:elodie-ng-orchard",), "orchard", ""),
        },
    )
    check(subjects(settings)[known].keys, ("email:known@orchard.example",))


def test_name_only_record_fallback_requires_all_records_in_one_orchard(
    job_settings: Settings,
) -> None:
    settings = job_settings
    orchard = add_subject(settings, "Orchard project", "project", "orchard", ())
    settle(settings, [Key("domain:elsewhere.example", "elsewhere")])
    elsewhere = add_subject(settings, "Other project", "project", "elsewhere", ())
    add_subject(settings, "Own work", "root", "owner", ())
    for slug, label in (
        ("single", "Filed Person"),
        ("mixed", "Mixed Person"),
        ("no-queue", "Recovered Person"),
        ("no-record", "Unfiled Person"),
        ("own-work", "Owner Project"),
    ):
        path = f"raw/wispr/{slug}.md"
        meeting(settings, path, label, meeting_id=slug)
        if slug != "no-queue":
            queue_meeting(settings, path, slug, "owner" if slug == "own-work" else "shared")
    for slug in ("single", "mixed", "no-queue"):
        file_record(settings, orchard, slug)
    file_record(settings, elsewhere, "mixed")

    check(
        {offer.name: (offer.scope, offer.keys) for offer in meeting_batch(settings, {})},
        {
            "Filed Person": ("orchard", ("slug:filed-person-orchard",)),
            "Recovered Person": ("orchard", ("slug:recovered-person-orchard",)),
        },
    )


def test_address_founds_person_before_name_is_joined_and_second_tick_is_silent(
    job_settings: Settings, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    settings = job_settings
    meeting(
        settings,
        "raw/krisp/call.md",
        {"label": "Speaker 2", "emails": ["nfield@orchard.example"]},
        {"label": "Nia Field", "slug": "nia-at-museum"},
        meeting_id="call",
    )
    queue_meeting(settings, "raw/krisp/call-transcript.md", "call", "orchard")
    batches: list[list[Offered]] = []

    def land(
        settings: Settings, offers: list[Offer], *, dry_run: bool, require_full_name: bool, lookup_only: bool
    ) -> list[Offered]:
        result = offer_people(
            settings, offers, dry_run=dry_run, require_full_name=require_full_name, lookup_only=lookup_only
        )
        batches.append(result)
        return result

    monkeypatch.setattr(people_pass, "offer_people", land)
    capsys.readouterr()
    check(pass_people(job_settings), 0)
    check(capsys.readouterr().out, "")
    [(address, name)] = batches
    person = people(settings)["Nia Field"]
    check(address, Offered("made", person.uid))
    check(name, Offered("extended", person.uid))
    check(person.keys, ("email:nfield@orchard.example", "slug:nia-at-museum"))
    head = git(settings.root, "rev-parse", "HEAD")

    check(pass_people(job_settings), 0)
    check(capsys.readouterr().out, "")
    check(git(settings.root, "rev-parse", "HEAD"), head)


def test_same_meeting_name_joins_a_colleague_on_an_orchard_call(
    job_settings: Settings, capsys: pytest.CaptureFixture[str]
) -> None:
    settings = job_settings
    meeting(
        settings,
        "raw/krisp/call.md",
        {"label": "Speaker 2", "emails": ["sstaff@fernhill.example"]},
        {"label": "Sam Staff", "slug": "sam-on-orchard-call"},
    )
    queue_meeting(settings, "raw/krisp/call.md", "call", "orchard")
    capsys.readouterr()

    check(pass_people(job_settings), 0)
    check(capsys.readouterr().out, "")
    check(
        {
            (person.title, person.scope, person.org): person.keys
            for person in subjects(settings).values()
            if person.type == "person"
        },
        {("Sam Staff", "shared", "fernhill"): ("email:sstaff@fernhill.example", "slug:sam-on-orchard-call")},
    )


def test_dry_run_previews_once_per_person_and_writes_nothing(
    job_settings: Settings, capsys: pytest.CaptureFixture[str]
) -> None:
    settings = job_settings
    add_subject(settings, "Sam Staff", "person", "shared", ("slug:sam-staff",))
    meeting(
        settings,
        "raw/wispr/call.md",
        {"label": "Sam Staff", "emails": ["sam@fernhill.example"]},
        {"label": "Speaker 2", "emails": ["nfield@orchard.example"]},
        {"label": "Nia Field", "slug": "nia-at-museum"},
    )
    queue_meeting(settings, "raw/wispr/call.md", "call", "orchard")
    head = git(settings.root, "rev-parse", "HEAD")
    before = people(settings)
    roster = save_roster(settings, {})
    roster.unlink()
    lock = settings.state / "publish.lock"
    lock.unlink()
    database = settings.state / "queue.sqlite"
    queue_before = database.read_bytes()
    capsys.readouterr()
    assert pass_people(settings, "--dry-run") == 0
    captured = capsys.readouterr()
    check(captured.err, "")
    check(
        sorted(captured.out.splitlines()),
        ["hub-people: Nia Field would be made", "hub-people: Sam Staff would be extended"],
    )
    check(git(settings.root, "rev-parse", "HEAD"), head)
    check(people(settings), before)
    check(database.read_bytes(), queue_before)
    check(lock.exists(), False)
    check(roster.exists(), False)


def test_key_conflict_names_both_people_once_and_leaves_their_keys(
    job_settings: Settings, capsys: pytest.CaptureFixture[str]
) -> None:
    settings = job_settings
    add_subject(settings, "Sam Staff", "person", "shared", ("email:sam@fernhill.example",), org="fernhill")
    add_subject(settings, "Jamie Staff", "person", "shared", ("email:jamie@fernhill.example",))
    for path in ("raw/krisp/call.md", "raw/wispr/call.md"):
        meeting(
            settings,
            path,
            {"label": "Sam Staff", "emails": ["sam@fernhill.example", "jamie@fernhill.example"]},
        )
    before = people(settings)
    capsys.readouterr()

    check(pass_people(job_settings), 1)
    [line] = capsys.readouterr().out.splitlines()
    check(line.startswith("hub-people: ") and "keys on multiple people" in line, True)
    for name, person in before.items():
        check(f"{name} ({person.uid})" in line, True)
    check(people(settings), before)
    sam = before["Sam Staff"].uid
    check(retire_identifier(settings, sam, "key", "email:jamie@fernhill.example").code, "retired")
    head = git(settings.root, "rev-parse", "HEAD")
    check(pass_people(job_settings), 0)
    check(capsys.readouterr().out, "")
    check(git(settings.root, "rev-parse", "HEAD"), head)


def test_refused_person_is_named_once_and_other_offers_land(
    job_settings: Settings, capsys: pytest.CaptureFixture[str]
) -> None:
    settings = job_settings
    meeting(
        settings,
        "raw/krisp/call.md",
        {"label": "Avery Example", "slug": "invalid slug"},
        {"label": "Sam Staff", "emails": ["sam@fernhill.example"]},
    )
    queue_meeting(settings, "raw/krisp/call.md", "call", "orchard")
    capsys.readouterr()

    check(pass_people(job_settings), 1)
    [line] = capsys.readouterr().out.splitlines()
    check(line.startswith("hub-people: the hub refused Avery Example:"), True)
    check(
        {name: person.keys for name, person in people(settings).items()},
        {"Sam Staff": ("email:sam@fernhill.example",)},
    )


def test_invalid_hub_titles_are_skipped_without_an_alert(
    job_settings: Settings, capsys: pytest.CaptureFixture[str]
) -> None:
    settings = job_settings
    meeting(
        settings,
        "raw/krisp/call.md",
        {"label": "Avery | Example", "emails": ["avery@fernhill.example"]},
        "Casey | Field",
        "Nonprintable\x00 Name",
    )
    queue_meeting(settings, "raw/krisp/call.md", "call", "orchard")
    slack_page(settings, "UINVALID001")
    write_slack_cache(
        settings, {"UINVALID001": SlackAuthor("Sam | Staff", True, "sam@fernhill.example", "", False, "")}
    )
    head = git(settings.root, "rev-parse", "HEAD")
    capsys.readouterr()

    check(pass_people(job_settings), 0)
    check(capsys.readouterr().out, "")
    check(git(settings.root, "rev-parse", "HEAD"), head)


def test_same_meeting_slug_cannot_overrule_its_paired_address(
    job_settings: Settings, capsys: pytest.CaptureFixture[str]
) -> None:
    settings = job_settings
    address = add_subject(settings, "W. West", "person", "orchard", ("email:wwest@orchard.example",))
    slug = add_subject(settings, "Another Caller", "person", "orchard", ("slug:wanda-west",))
    meeting(
        settings,
        "raw/krisp/call.md",
        {"label": "Speaker 2", "emails": ["wwest@orchard.example"]},
        {"label": "Wanda West", "slug": "wanda-west"},
    )
    queue_meeting(settings, "raw/krisp/call.md", "call", "orchard")
    capsys.readouterr()

    check(pass_people(job_settings), 1)
    [line] = capsys.readouterr().out.splitlines()
    check("W. West" in line and "Another Caller" in line, True)
    people_by_id = subjects(settings)
    check(people_by_id[address].keys, ("email:wwest@orchard.example",))
    check(people_by_id[slug].keys, ("slug:wanda-west",))
    check(people_by_id[slug].aliases, ())


def test_ambiguous_name_alert_names_both_candidates(job_settings: Settings, capsys: pytest.CaptureFixture[str]) -> None:
    settings = job_settings
    first = add_subject(settings, "Avery Example", "person", "orchard", ("email:avery@orchard.example",))
    second = add_subject(settings, "Avery Other", "person", "orchard", ("email:other@orchard.example",))
    add_subject_aliases(settings, second, ["Avery Example"])
    meeting(settings, "raw/krisp/call.md", "Avery Example")
    queue_meeting(settings, "raw/krisp/call.md", "call", "orchard")
    before = people(settings)
    capsys.readouterr()

    check(pass_people(job_settings), 1)
    [line] = capsys.readouterr().out.splitlines()
    check("ambiguous name Avery Example" in line and first in line and second in line, True)
    check(people(settings), before)


@pytest.mark.parametrize("failure", ["subject", "branch", "queue"])
def test_run_failure_reports_one_line_without_writing(
    failure: str, job_settings: Settings, capsys: pytest.CaptureFixture[str]
) -> None:
    settings = job_settings
    meeting(
        settings,
        "raw/krisp/call.md",
        {"label": "Sam Staff", "emails": ["sam@fernhill.example"]},
        "Another Caller",
    )
    if failure == "subject":
        (settings.root / settings.layout.subjects[0] / "unreadable.md").write_bytes(b"\xff")
    elif failure == "branch":
        git(settings.root, "switch", "-c", "other")
    else:
        (settings.state / "queue.sqlite").write_bytes(b"not a sqlite database")
    head = git(settings.root, "rev-parse", "HEAD")
    capsys.readouterr()

    check(pass_people(job_settings), 1)
    [line] = capsys.readouterr().out.splitlines()
    check(line.startswith("hub-people: run failed:"), True)
    check(git(settings.root, "rev-parse", "HEAD"), head)


@pytest.mark.parametrize("refreshes", [True, False])
def test_roster_refresh_is_kept_and_a_stale_roster_still_allows_offers(
    refreshes: bool,
    job_settings: Settings,
    capsys: pytest.CaptureFixture[str],
) -> None:
    settings = job_settings
    roster = save_roster(settings, {"avery-fernhill": "Avery Fernhill"})
    if refreshes:
        roster.unlink()
    else:
        os.utime(roster, (1, 1))
    meeting(
        settings,
        "raw/krisp/call.md",
        {"label": "Sam Staff", "emails": ["sam@fernhill.example"]},
        {"label": "Guest", "emails": ["robinblake@orchard.example"]},
        {"label": "Guest", "emails": ["averyfernhill@orchard.example"]},
    )

    if refreshes:
        data = {"people": {"robin-blake": {"name": "Robin Blake"}}}
        (roster.parent / "list.py").write_text(f"print({json.dumps(data)!r})")
    capsys.readouterr()
    check(pass_people(job_settings), 0 if refreshes else 1)
    check("Sam Staff" in people(settings), True)
    check("Robin Blake" in people(settings), refreshes)
    check("Avery Fernhill" in people(settings), not refreshes)
    output = capsys.readouterr().out
    if refreshes:
        check(output, "")
    else:
        [line] = output.splitlines()
        check("roster is" in line and line.startswith("hub-people: "), True)


def test_slack_email_offers_survive_an_unreadable_workspace_cache(
    job_settings: Settings,
) -> None:
    settings = job_settings
    cache = write_slack_cache(
        settings,
        {
            "UFIELD0001": SlackAuthor("Casey Field", True, " Casey@ORCHARD.example ", "TORCH", True, ""),
            "UUNVERIFIED": SlackAuthor("Unverified Person", False, "person@fernhill.example", "TFERN01", False, ""),
            "UNOMAIL0001": SlackAuthor("Hidden Mail", True, "", "TFERN01", False, ""),
            "UUNSEEN0001": SlackAuthor("Unseen Author", True, "unseen@fernhill.example", "TFERN01", False, ""),
            "USTRANGER01": SlackAuthor("Outside Guest", True, "guest@unknown.example", "TOUT", True, ""),
            "ULOCALPART1": SlackAuthor("Cuna", True, "cuna@orchard.example", "TORCH", True, ""),
            "UOWNER00001": SlackAuthor("Other Label", True, "dana@fernhill.example", "TFERN01", False, ""),
        },
    )
    slack_page(
        settings,
        "UFIELD0001",
        "UUNVERIFIED",
        "UNOMAIL0001",
        "USTRANGER01",
        "ULOCALPART1",
        "UOWNER00001",
    )
    users = write_slack_users(settings, {"id": "UNOMAIL0001", "real_name": "Hidden Mail"})
    users.write_text("[")

    check(
        slack_batch(settings, {"hidden-mail": {"name": "Hidden Mail"}}, cache, users),
        [
            Offer(
                "Casey Field",
                ("email:casey@orchard.example", "slack:UFIELD0001"),
                "orchard",
                "slack",
                "orchard",
            )
        ],
    )


def test_slack_roster_offer_uses_member_real_name_and_colleague_scope(job_settings: Settings, tmp_path: Path) -> None:
    settings = job_settings
    add_subject(settings, "Jamie Staff", "person", "orchard", ("email:jamie@fernhill.example",), org="fernhill")
    slack_page(settings, "UCOLLEAGUE1")
    users = write_slack_users(
        settings,
        {"id": "UCOLLEAGUE1", "team_id": "TFERN01", "real_name": "jamie staff"},
        {"id": "UUNSEEN0001", "team_id": "TFERN01", "real_name": "Jamie Staff"},
    )
    roster = {"jamie-staff": {"name": "Jamie Staff"}}

    check(
        slack_batch(settings, roster, tmp_path / "missing-authors.json", users),
        [Offer("Jamie Staff", ("slack:UCOLLEAGUE1",), "orchard", "slack", "fernhill")],
    )


def test_slack_roster_offers_skip_ineligible_names_and_held_keys(job_settings: Settings, tmp_path: Path) -> None:
    settings = job_settings
    excluded = (
        "deleted",
        "is_bot",
        "is_app_user",
        "is_restricted",
        "is_ultra_restricted",
        "is_stranger",
    )
    users = [{"id": f"UEXCLUDED{i}", "real_name": "Jamie Staff", flag: True} for i, flag in enumerate(excluded)]
    users.extend(
        [
            {"id": "UAMBIGUOUS1", "real_name": "Taylor Staff"},
            {"id": "UONEWORD001", "real_name": "Cher"},
            {"id": OWNER_SLACK_ID, "real_name": "Jamie Staff"},
            {"id": "UOWNERALIAS", "real_name": "Dana Owner"},
            {"id": "UHELDHUB001", "real_name": "Jamie Staff"},
            {"id": "UHELDBATCH1", "real_name": "Jamie Staff"},
        ]
    )
    add_subject(settings, "Jamie Staff", "person", "shared", ("slack:UHELDHUB001",), org="fernhill")
    slack_page(settings, *(user["id"] for user in users))
    roster = {
        "jamie-staff": {"name": "Jamie Staff"},
        "taylor-a": {"name": "Taylor Staff"},
        "taylor-b": {"name": "Taylor Staff"},
        "cher": {"name": "Cher"},
        "dana-owner": {"name": "Dana Owner"},
    }
    earlier = Offer("Jamie Staff", ("slack:UHELDBATCH1",), "shared", "meetings", "fernhill")

    check(
        slack_batch(
            settings,
            roster,
            tmp_path / "missing-authors.json",
            write_slack_users(settings, *users),
            (earlier,),
        ),
        [],
    )


def test_slack_colleague_extends_the_existing_page_and_previews_without_writing(
    job_settings: Settings, capsys: pytest.CaptureFixture[str]
) -> None:
    settings = job_settings
    person = add_subject(
        settings,
        "Joe Marsh",
        "person",
        "orchard",
        ("email:joe.marsh@fernhill.example",),
        org="fernhill",
    )
    save_roster(settings, {"joe-marsh": "Joe Marsh"})
    slack_page(settings, "UCOLLEAGUE1")
    write_slack_users(settings, {"id": "UCOLLEAGUE1", "team_id": "TFERN01", "real_name": "Joe Marsh"})
    cache = write_slack_cache(
        settings,
        {
            OWNER_SLACK_ID: SlackAuthor("Dana Owner", True, "", "", False, ""),
            "UCOLLEAGUE1": SlackAuthor("Jmarsh", True, "joe.marsh@orchard.example", "TFERN01", False, ""),
        },
    )
    before = cache.read_bytes()
    head = git(settings.root, "rev-parse", "HEAD")
    capsys.readouterr()

    check(pass_people(settings, "--dry-run"), 0)
    check(capsys.readouterr().out, "hub-people: Joe Marsh would be extended\n")
    check(git(settings.root, "rev-parse", "HEAD"), head)
    check(cache.read_bytes(), before)

    check(pass_people(job_settings), 0)
    check(capsys.readouterr().out, "")
    [found] = (subject for subject in subjects(settings).values() if subject.type == "person")
    check((found.uid, found.scope, found.org), (person, "shared", "fernhill"))
    check(
        found.keys,
        ("email:joe.marsh@fernhill.example", "email:joe.marsh@orchard.example", "slack:UCOLLEAGUE1"),
    )
    check(cache.read_bytes(), before)


@pytest.mark.parametrize(("team", "stranger"), [("TFERN01", True), ("TOTHER", False)])
def test_external_slack_names_cannot_classify_colleagues_or_attach_aliases(
    job_settings: Settings, capsys: pytest.CaptureFixture[str], team: str, stranger: bool
) -> None:
    settings = job_settings
    orchard = add_subject(settings, "Casey Field", "person", "orchard", ("email:casey@orchard.example",), org="orchard")
    meeting(
        settings,
        "raw/krisp/call.md",
        {"label": "Avery Field", "emails": ["avery@orchard.example"]},
    )
    save_roster(settings, {"jamie-staff": "Jamie Staff"})
    slack_page(settings, "UFIELD0001", "UFIELD0002", "UFIELD0003", "UFERN000001")
    if stranger:
        write_slack_users(
            settings,
            *(
                {"id": sid, "team_id": team, "real_name": "Jamie Staff", "is_stranger": True}
                for sid in ("UFIELD0001", "UFIELD0002", "UFIELD0003")
            ),
        )
    write_slack_cache(
        settings,
        {
            OWNER_SLACK_ID: SlackAuthor("Dana Owner", True, "", "TFERN01", False, ""),
            "UFIELD0001": SlackAuthor("Jamie Staff", True, "casey@orchard.example", team, stranger, ""),
            "UFIELD0002": SlackAuthor("Jamie Staff", True, "jstaff@orchard.example", team, stranger, ""),
            "UFIELD0003": SlackAuthor("Jamie Staff", True, "avery@orchard.example", team, stranger, ""),
            "UFERN000001": SlackAuthor("Sam Staff", True, "sam@fernhill.example", team, stranger, ""),
        },
    )
    capsys.readouterr()

    check(pass_people(job_settings), 0)
    check(capsys.readouterr().out, "")
    found = people(settings)
    check((found["Casey Field"].uid, found["Casey Field"].aliases), (orchard, ()))
    check(found["Avery Field"].aliases, ())
    check((found["Jamie Staff"].scope, found["Jamie Staff"].org), ("orchard", "orchard"))
    check((found["Sam Staff"].scope, found["Sam Staff"].org), ("shared", "fernhill"))
    check(
        {name: [key for key in person.keys if key.startswith("slack:")] for name, person in found.items()},
        {
            "Casey Field": ["slack:UFIELD0001"],
            "Jamie Staff": ["slack:UFIELD0002"],
            "Avery Field": ["slack:UFIELD0003"],
            "Sam Staff": ["slack:UFERN000001"],
        },
    )


def test_slack_offers_land_between_meeting_addresses_and_names_in_one_batch(
    job_settings: Settings, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    settings = job_settings
    meeting(
        settings,
        "raw/krisp/call.md",
        {"label": "Speaker 2", "emails": ["nfield@orchard.example"]},
        {"label": "Nia Field", "slug": "nia-at-museum"},
    )
    queue_meeting(settings, "raw/krisp/call.md", "call", "orchard")
    slack_page(settings, "UNIAFIELD")
    write_slack_cache(
        settings, {"UNIAFIELD": SlackAuthor("Nia Field", True, "nfield@orchard.example", "TORCH", False, "")}
    )
    batches: list[list[Offer]] = []

    def land(
        settings: Settings, offers: list[Offer], *, dry_run: bool, require_full_name: bool, lookup_only: bool
    ) -> list[Offered]:
        batches.append(offers)
        return offer_people(
            settings, offers, dry_run=dry_run, require_full_name=require_full_name, lookup_only=lookup_only
        )

    monkeypatch.setattr(people_pass, "offer_people", land)
    capsys.readouterr()
    check(pass_people(job_settings), 0)
    check(capsys.readouterr().out, "")
    [batch] = batches
    check(
        [offer.keys for offer in batch],
        [
            ("email:nfield@orchard.example",),
            ("email:nfield@orchard.example", "slack:UNIAFIELD"),
            ("email:nfield@orchard.example", "slug:nia-at-museum"),
        ],
    )
    check(
        people(settings)["Nia Field"].keys,
        ("email:nfield@orchard.example", "slack:UNIAFIELD", "slug:nia-at-museum"),
    )


def test_people_job_skips_slack_authors_when_the_cache_is_missing(
    job_settings: Settings, capsys: pytest.CaptureFixture[str]
) -> None:
    settings = job_settings
    slack_page(settings, "UCACHEMISS1")
    cache = read_slack_settings(settings).author_cache
    capsys.readouterr()

    check(pass_people(job_settings), 0)
    check(capsys.readouterr().out, "")
    check(cache.exists(), False)
    check(cache.with_suffix(".lock").exists(), False)
    check(people(settings), {})


def test_default_pass_offers_filed_slack_authors_with_provenance(
    job_settings: Settings, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    settings = job_settings
    slack_page(settings, "UFILEDSLACK")
    write_slack_cache(settings, {"UFILEDSLACK": SlackAuthor("Sam Staff", True, "sam@fernhill.example", "", False, "")})
    report = tmp_path / "review.jsonl"
    capsys.readouterr()
    assert main(["--settings", str(tmp_path / "people.toml"), "people", "pass", "--report", str(report)]) == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["by_family"]["slack"] == {"pages": 1, "offers": 1, "made": 1}
    row = json.loads(report.read_text())
    assert row["family"] == "slack"
    assert row["path"] == "raw/slack/channel/thread.md"
    assert row["keys"] == ["email:sam@fernhill.example", "slack:UFILEDSLACK"]
    assert row["evidence"] == "slack_verified_email"


def test_full_pass_previews_shared_keys_in_batch_order(
    job_settings: Settings, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    settings = job_settings
    slack_page(settings, "UFILEDSLACK")
    write_slack_cache(settings, {"UFILEDSLACK": SlackAuthor("Sam Staff", True, "sam@fernhill.example", "", False, "")})
    path = settings.root / settings.layout.sources / "listing.md"
    path.write_text("---\ntype: contact-list\npeople:\n- name: Samuel Staff\n  email: sam@fernhill.example\n---\n")
    capsys.readouterr()
    for dry_run in (True, False):
        assert people_pass.run(settings, dry_run=dry_run) == 0
        summary = json.loads(capsys.readouterr().out)
        assert summary["by_family"]["slack"]["made"] == 1
        assert summary["by_family"]["files"]["joined"] == 1
        assert bool(people(settings)) is not dry_run
    assert not people(settings)["Sam Staff"].aliases
