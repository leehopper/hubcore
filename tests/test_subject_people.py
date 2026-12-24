from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from dataclasses import replace
from pathlib import Path

import pytest
from test_host_texts_file import NOW, message, seed
from test_hub import call, run_git

from hubcore.layout import subjects
from hubcore.scope import Key, add_subject, add_subject_aliases, set_subject_org, settle
from hubcore.settings import Settings
from hubcore.topics import merge_people
from hubhost import texts
from hubhost.mail_keys import People, meeting_keys
from hubhost.people import SubjectPeople, address_party
from hubhost.texts_people import Contact, people_options, sync_people
from hubhost.wispr_meetings import Participant, resolve_participant

OWN = People({}, {}, "fernhill", frozenset({"fernhill.example"}), frozenset({"owner@fernhill.example"}))


def test_address_party_uses_owner_and_existing_orchard_scopes(hub: Settings) -> None:
    hub = replace(hub, extra={"mail": {"own_org": "Fernhill", "own_domains": ["fernhill.example"]}})
    settle(hub, [Key("domain:dept.example.co", "museum")])

    assert address_party(hub, "person@FERNHILL.EXAMPLE") == ("shared", "Fernhill")
    assert address_party(hub, "person@scope-a.example") == ("scope-a", "scope-a")
    assert address_party(hub, "person@dept.example.co") == ("museum", "museum")
    assert address_party(hub, "person.fixture@gmail.com") is None
    assert address_party(hub, "person@unknown.example") is None
    assert address_party(hub, "not-an-address") is None


def test_synced_contact_card_resolves_meeting_participants_by_email_and_name(hub: Settings) -> None:
    address = "avery@example.test"
    card = Contact("avery", "Avery", "Example", "", "", (), (address,))
    assert not SubjectPeople(hub, OWN).people
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(texts.SCHEMA)
        seed(db, message("avery", participants=[address], sender="", is_from_me=True))
        assert sync_people(hub, db, [card], people_options(hub), as_of=NOW.timestamp()) == []

    (person,) = (subject for subject in subjects(hub).values() if f"contact:{card.uid}" in subject.keys)
    people = SubjectPeople(hub, OWN)
    attendees = (Participant("Typed Name", (address,)), Participant("Avery Example", ()))
    assert resolve_participant("Typed Name", attendees, people)["slug"] == person.uid
    assert resolve_participant("Avery Example", attendees, people)["slug"] == person.uid


def test_addresses_resolve_by_key_without_falling_back_to_names(hub: Settings) -> None:
    uid = add_subject(hub, "Avery Example", "person", "shared", ("email:avery@example.test",))
    project = add_subject(hub, "A project", "project", "shared", ("email:project@example.test",))
    add_subject_aliases(hub, uid, ["Unknown Example Test"])
    people = SubjectPeople(hub, OWN)

    assert people.resolve_email("AVERY@EXAMPLE.TEST") == uid
    assert people.resolve_label(" AVERY@EXAMPLE.TEST ")["slug"] == uid
    assert people.resolve_email("unknown@example.test") is None
    assert people.resolve_label("Unknown Example Test")["slug"] == uid
    assert people.resolve_label("unknown@example.test")["tier"] == "unresolved"
    assert people.resolve_email("project@example.test") is None
    assert people.person_id(project) is None

    attendees = (
        Participant("Typed Name", ("avery@example.test",)),
        Participant("Avery Example", ("unknown@example.test",)),
    )
    assert resolve_participant("Typed Name", attendees, people)["slug"] == uid
    assert resolve_participant("Avery Example", attendees, people)["tier"] == "unresolved"


def test_an_address_held_by_two_active_people_is_unresolved(hub: Settings) -> None:
    shared = "email:shared@example.test"
    add_subject(hub, "Avery Example", "person", "shared", (shared,))
    key = "contact:cedar"
    other = add_subject(hub, "Cedar Example", "person", "shared", (key,))
    assert (
        add_subject(hub, "Cedar Example", "person", "shared", (key, shared), extend_keys=True, preferred_key=key)
        == other
    )

    people = SubjectPeople(hub, OWN)
    assert people.resolve_email("shared@example.test") is None
    assert people.resolve_label("shared@example.test")["tier"] == "unresolved"


def test_email_keys_resolve_case_insensitively_and_case_variants_are_shared(hub: Settings) -> None:
    uid = add_subject(hub, "Avery Example", "person", "shared", ("email:Shared@Example.Test",))
    people = SubjectPeople(hub, OWN)
    assert people.resolve_email("shared@example.test") == uid
    assert people.resolve_label("Shared@example.test")["slug"] == uid

    add_subject(hub, "Cedar Example", "person", "shared", ("email:shared@example.test",))
    people = SubjectPeople(hub, OWN)
    assert people.resolve_email("shared@example.test") is None
    assert people.resolve_label("Shared@example.test")["tier"] == "unresolved"


def test_resolve_key_uses_exact_non_email_keys_and_rejects_duplicate_active_holders(hub: Settings) -> None:
    key = "contact:CaseSensitive"
    uid = add_subject(hub, "Avery Example", "person", "shared", (key, "phone:123", "email:Avery@Example.Test"))
    add_subject(hub, "A project", "project", "shared", (key,))
    people = SubjectPeople(hub, OWN)
    assert people.resolve_key(key) == uid
    assert people.resolve_key("phone:123") == uid
    assert people.resolve_key("EMAIL:avery@example.test") == uid
    assert people.resolve_key(key.lower()) is None
    add_subject(hub, "Cedar Example", "person", "shared", (key.lower(),))
    assert SubjectPeople(hub, OWN).resolve_key(key) == uid
    add_subject(hub, "Other Person", "person", "shared", ("contact:other",))
    add_subject(
        hub, "Other Person", "person", "shared", ("contact:other", key), extend_keys=True, preferred_key="contact:other"
    )
    assert SubjectPeople(hub, OWN).resolve_key(key) is None


def test_names_and_aliases_resolve_unless_ambiguous(hub: Settings) -> None:
    first = add_subject(hub, "Avery Example", "person", "shared", ())
    second = add_subject(hub, "Cedar Example", "person", "shared", ())
    add_subject_aliases(hub, first, ["Ave", "Shared Name"])
    add_subject_aliases(hub, second, ["Shared Name"])
    people = SubjectPeople(hub, OWN)

    assert people.resolve_label("avery example")["slug"] == first
    assert people.resolve_label("Ave")["slug"] == first
    assert people.resolve_label("Shared Name")["tier"] == "unresolved"
    assert people.resolve_label("Unlisted Attendee")["tier"] == "unresolved"
    assert {uid for uid, subject in subjects(hub).items() if subject.type == "person"} == {first, second}


def test_name_token_resolves_only_when_listed_as_an_exact_alias(hub: Settings) -> None:
    uid = add_subject(hub, "Sam Park", "person", "scope-a", ())
    people = SubjectPeople(hub, OWN)
    assert people.resolve_label("Sam")["tier"] == "unresolved"
    assert people.resolve_label("Sam Park")["slug"] == uid

    add_subject_aliases(hub, uid, ["Sam"])
    match = SubjectPeople(hub, OWN).resolve_label("Sam")
    assert (match["slug"], match["tier"]) == (uid, "exact")


def test_handle_titles_are_excluded_from_name_matching_but_aliases_resolve(hub: Settings) -> None:
    uid = add_subject(hub, "avery@example.test", "person", "shared", ())
    add_subject_aliases(hub, uid, ["Avery Example"])
    add_subject(hub, "+1 (202) 555-0100", "person", "shared", ())
    people = SubjectPeople(hub, OWN)

    assert people.resolve_label("avery example test")["tier"] == "unresolved"
    assert people.resolve_label("+1 (202) 555-0100")["tier"] == "unresolved"
    assert people.resolve_label("Avery Example")["slug"] == uid


def test_merged_address_and_folded_id_resolve_to_survivor(hub: Settings) -> None:
    key = "email:avery@example.test"
    folded = add_subject(hub, "Avery Example", "person", "shared", (key,))
    survivor = add_subject(hub, "Avery Sample", "person", "shared", ())
    before = SubjectPeople(hub, OWN)
    assert merge_people(hub, folded, survivor).code == "merged"
    people = SubjectPeople(hub, OWN)

    assert before.resolve_email("avery@example.test") == folded
    assert people.resolve_email("avery@example.test") == survivor
    assert people.person_id(folded) == people.person_id(survivor) == survivor
    assert people.person_id("unknown") is None
    assert set(before.people) == {folded, survivor}
    assert before.people[survivor].keys == ()
    assert set(people.people) == {survivor}
    assert people.people[survivor].keys == (key,)
    with pytest.raises(TypeError):
        people.people[survivor] = before.people[folded]  # type: ignore[index]


def test_meeting_keys_use_the_survivor_for_an_attendee_captured_before_merge(hub: Settings) -> None:
    folded = add_subject(hub, "Avery Example", "person", "shared", (), org=OWN.own_org)
    survivor = add_subject(hub, "Avery Sample", "person", "shared", (), org="outside")
    attendee = SubjectPeople(hub, OWN).resolve_label("Avery Example")
    assert attendee["slug"] == folded
    assert merge_people(hub, folded, survivor).code == "merged"

    projection = SubjectPeople(hub, OWN).key_people()
    assert meeting_keys([attendee], projection) == [survivor]
    assert projection.ids == {folded: survivor, survivor: survivor}
    assert projection.orgs == {folded: "outside", survivor: "outside"}


def test_projected_org_uses_header_then_unambiguous_mail_domains(hub: Settings) -> None:
    explicit = add_subject(
        hub, "Explicit Person", "person", "shared", ("email:explicit@fernhill.example",), org="orchard"
    )
    own = add_subject(hub, "Own Person", "person", "scope-a", ("email:own@fernhill.example", "email:own@other.example"))
    outside = add_subject(
        hub, "Outside Person", "person", "shared", ("email:first@outside.example", "email:second@outside.example")
    )
    public = add_subject(hub, "Personal Mail", "person", "shared", ("email:personal.fixture@gmail.com",))
    multiple = add_subject(
        hub, "Several Domains", "person", "shared", ("email:one@one.example", "email:two@two.example")
    )
    longer = add_subject(hub, "Longer Domain", "person", "shared", ("email:longer@sub.outside.example",))
    none = add_subject(hub, "No Mail", "person", "scope-a", ("contact:no-mail",))

    projection = SubjectPeople(hub, OWN).key_people()
    assert projection.orgs == {
        explicit: "orchard",
        own: OWN.own_org,
        outside: "outside",
        public: "",
        multiple: "",
        longer: "",
        none: "",
    }
    assert (projection.own_org, projection.own_domains, projection.own_mail) == (
        OWN.own_org,
        OWN.own_domains,
        OWN.own_mail,
    )


def test_meeting_keys_use_org_for_people_without_attendee_addresses(hub: Settings) -> None:
    orchard = add_subject(hub, "Field Contact", "person", "scope-a", (), org="scope-a")
    unknown = add_subject(hub, "Other Contact", "person", "scope-a", ())
    colleague = add_subject(hub, "A Colleague", "person", "scope-a", ("email:colleague@fernhill.example",))
    people = SubjectPeople(hub, OWN)
    keys = people.key_people()

    assert meeting_keys([people.resolve_label("Field Contact")], keys) == [orchard]
    assert keys.ids[unknown] == unknown and meeting_keys([people.resolve_label("Other Contact")], keys) == []
    assert keys.ids[colleague] == colleague and meeting_keys([people.resolve_label("A Colleague")], keys) == []


def test_org_header_matches_the_owners_org_regardless_of_case(hub: Settings) -> None:
    uid = add_subject(hub, "A Colleague", "person", "scope-a", (), org="FernHill")
    people = SubjectPeople(hub, OWN)
    projection = people.key_people()

    assert projection.orgs[uid] == OWN.own_org
    assert meeting_keys([people.resolve_label("A Colleague")], projection) == []


def test_person_mail_domains_supply_no_org_without_owners_domains(hub: Settings) -> None:
    uid = add_subject(hub, "A Colleague", "person", "scope-a", ("email:colleague@fernhill.example",))
    people = SubjectPeople(hub, People({}, {}, OWN.own_org))
    projection = people.key_people()

    assert projection.orgs[uid] == ""
    assert meeting_keys([people.resolve_label("A Colleague")], projection) == []


def test_digest_tracks_person_fields_and_ignores_projects(hub: Settings) -> None:
    key = "contact:avery"
    uid = add_subject(hub, "Avery Example", "person", "shared", (key,))
    initial = SubjectPeople(hub, OWN).identity_digest()
    project = add_subject(hub, "A Project", "project", "shared", ("project:example",))
    page = subjects(hub)[project].path
    page.write_text(page.read_text().replace("A Project", "Project Revised"), encoding="utf-8")
    assert SubjectPeople(hub, OWN).identity_digest() == initial

    assert (
        add_subject(hub, "Avery Example", "person", "shared", (key, "email:avery@example.test"), extend_keys=True)
        == uid
    )
    with_key = SubjectPeople(hub, OWN).identity_digest()
    add_subject_aliases(hub, uid, ["Ave"])
    with_alias = SubjectPeople(hub, OWN).identity_digest()
    assert set_subject_org(hub, uid, "example").code == "org_set"
    with_org = SubjectPeople(hub, OWN).identity_digest()
    page = subjects(hub)[uid].path
    page.write_text(page.read_text().replace("Avery Example", "Avery Sample"), encoding="utf-8")
    with_title = SubjectPeople(hub, OWN).identity_digest()
    assert len({initial, with_key, with_alias, with_org, with_title}) == 5
    assert SubjectPeople(hub, OWN).identity_digest() == with_title


def test_add_can_fill_a_missing_org_and_extend_keys_in_one_commit(hub: Settings) -> None:
    key = "contact:avery"
    uid = add_subject(hub, "Avery Example", "person", "shared", (key,))
    extra = "email:avery@example.test"
    head = run_git(hub, "rev-parse", "HEAD")
    assert add_subject(hub, "Avery Example", "person", "shared", (key, extra), extend_keys=True, org="example") == uid
    assert run_git(hub, "rev-parse", "HEAD^") == head
    assert run_git(hub, "log", "-1", "--format=%s") == f"subject: {uid} keys org"
    person = subjects(hub)[uid]
    assert (person.org, person.keys) == ("example", (key, extra))

    head = run_git(hub, "rev-parse", "HEAD")
    assert add_subject(hub, "Avery Example", "person", "shared", (key,), org="other") == uid
    assert subjects(hub)[uid].org == "example"
    assert run_git(hub, "rev-parse", "HEAD") == head


def test_subject_commits_name_the_feed_when_given(hub: Settings) -> None:
    key = "contact:avery"
    uid = add_subject(hub, "Avery Example", "person", "shared", (key,), source="Contacts")
    assert run_git(hub, "log", "-1", "--format=%s") == f"subject: {uid} from Contacts"

    extra = "email:avery@example.test"
    assert add_subject(hub, "Avery Example", "person", "shared", (key, extra), extend_keys=True, source="Mail") == uid
    assert run_git(hub, "log", "-1", "--format=%s") == f"subject: {uid} keys from Mail"

    assert add_subject(hub, "Avery Example", "person", "shared", (key, extra), extend_keys=True, org="example") == uid
    assert run_git(hub, "log", "-1", "--format=%s") == f"subject: {uid} org"

    add_subject_aliases(hub, uid, ["Ave"], source="contact cards")
    assert run_git(hub, "log", "-1", "--format=%s") == f"subject: {uid} aliases from contact cards"


@pytest.mark.parametrize("source", ["Mail\nContacts", "Mail\x00", " Mail"])
def test_subject_commits_refuse_a_source_that_is_not_one_printable_label(hub: Settings, source: str) -> None:
    uid = add_subject(hub, "Avery Example", "person", "shared", ())
    head = run_git(hub, "rev-parse", "HEAD")
    with pytest.raises(ValueError, match="source"):
        add_subject(hub, "Other Person", "person", "shared", (), source=source)
    with pytest.raises(ValueError, match="source"):
        add_subject_aliases(hub, uid, ["Ave"], source=source)
    assert run_git(hub, "rev-parse", "HEAD") == head


def test_subject_org_cli_add_set_clear_and_list(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert (
        call(
            settings_path,
            "subject",
            "add",
            "--title",
            "Avery Example",
            "--type",
            "person",
            "--scope",
            "shared",
            "--org",
            "first",
        )
        == 0
    )
    uid = capsys.readouterr().out.strip()
    assert subjects(hub)[uid].org == "first"

    for argument, org, code in (("second", "second", "org_set"), ("--clear", "", "org_cleared")):
        head = run_git(hub, "rev-parse", "HEAD")
        assert call(settings_path, "subject", "org", uid, argument) == 0
        assert json.loads(capsys.readouterr().out) == {"code": code}
        assert run_git(hub, "rev-parse", "HEAD^") == head
        assert call(settings_path, "subjects", "--type", "person") == 0
        (person,) = json.loads(capsys.readouterr().out)["subjects"]
        assert person["uid"] == uid and person["org"] == org


def test_subject_org_cli_refuses_invalid_values_and_nonactive_people(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    person = add_subject(hub, "Avery Example", "person", "shared", ())
    folded = add_subject(hub, "Avery Sample", "person", "shared", ())
    project = add_subject(hub, "A Project", "project", "shared", ())
    assert merge_people(hub, folded, person).code == "merged"
    head = run_git(hub, "rev-parse", "HEAD")
    for uid, arg, result in (
        (person, "two words", {"code": "bad_org"}),
        (person, "", {"code": "bad_org"}),
        (project, "example", {"code": "unknown_subject"}),
        (folded, "--clear", {"code": "folded_subject", "into": person}),
    ):
        assert call(settings_path, "subject", "org", uid, arg) == 1
        assert json.loads(capsys.readouterr().out) == result
    assert run_git(hub, "rev-parse", "HEAD") == head


@pytest.mark.parametrize("surviving_org", ["", "survivor-org"])
def test_merge_keeps_surviving_org_or_inherits_from_folded_person(hub: Settings, surviving_org: str) -> None:
    folded = add_subject(hub, "Avery Example", "person", "shared", (), org="folded-org")
    survivor = add_subject(hub, "Avery Sample", "person", "shared", (), org=surviving_org)
    assert merge_people(hub, folded, survivor).code == "merged"
    assert subjects(hub)[survivor].org == (surviving_org or "folded-org")
