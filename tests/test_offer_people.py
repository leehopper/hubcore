from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest
from test_hub import call, commit_path, run_git

from hubcore.layout import subjects, update_subject_header
from hubcore.people import Offer, Offered, normalize_full_name, offer_people
from hubcore.people_holds import STATE
from hubcore.scope import Key, add_subject, add_subject_aliases, retire_identifier, settle
from hubcore.settings import Settings
from hubcore.topics import merge_people


def test_key_join_extends_once_without_restoring_retired_identifiers_or_overwriting_org(hub: Settings) -> None:
    stable = "email:Original@Example.Test"
    uid = add_subject(hub, "Ada Park", "person", "scope-a", (stable,))
    assert retire_identifier(hub, uid, "key", "email:Retired@example.test").code == "retired"
    assert retire_identifier(hub, uid, "alias", "Retired Name").code == "retired"
    head = run_git(hub, "rev-parse", "HEAD")
    offer = Offer(
        "Ada Jones",
        (stable.lower(), "email:retired@example.test", "contact:Card", "slug:ada-park"),
        "scope-b",
        "contacts",
        org="example",
        aliases=(" ADA  PARK ", "Retired  Name", "ada@example.test", "slug:ada", "ada-park", "Ada  J"),
    )
    assert offer_people(hub, [offer]) == [Offered("extended", uid)]
    assert run_git(hub, "rev-parse", "HEAD^") == head
    assert run_git(hub, "log", "-1", "--format=%s") == f"subject: {uid} keys aliases org from contacts"
    person = subjects(hub)[uid]
    assert person.keys == (stable, "contact:Card", "slug:ada-park")
    assert person.aliases == ("Ada Jones", "Ada J")
    assert (person.org, person.scope) == ("example", "scope-a")
    head = run_git(hub, "rev-parse", "HEAD")
    assert offer_people(hub, [Offer("", ("slug:ada-park",), "scope-b", "mail", org="other")]) == [
        Offered("joined", uid)
    ]
    assert run_git(hub, "rev-parse", "HEAD") == head
    assert subjects(hub)[uid] == person


def test_reoffering_a_colleague_repairs_scope_without_new_identifiers(hub: Settings) -> None:
    hub = replace(hub, extra={"mail": {"own_org": "Fernhill"}})
    key = "contact:ada"
    uid = add_subject(hub, "Ada Park", "person", "scope-a", (key,), org="fernhill")
    offer = Offer("Ada Park", (key,), "scope-a", "meetings", org="scope-a")
    head = run_git(hub, "rev-parse", "HEAD")

    assert offer_people(hub, [offer], dry_run=True) == [Offered("extended", uid)]
    assert subjects(hub)[uid].scope == "scope-a"
    assert run_git(hub, "rev-parse", "HEAD") == head
    assert offer_people(hub, [offer]) == [Offered("extended", uid)]
    person = subjects(hub)[uid]
    assert (person.scope, person.org, person.keys) == ("shared", "fernhill", (key,))
    assert f"- {uid} | person | shared | Ada Park\n" in (hub.root / "map.md").read_text()
    assert run_git(hub, "rev-parse", "HEAD^") == head

    head = run_git(hub, "rev-parse", "HEAD")
    assert offer_people(hub, [offer]) == [Offered("joined", uid)]
    assert run_git(hub, "rev-parse", "HEAD") == head


def test_orchard_org_sets_scope_on_existing_and_new_people(hub: Settings) -> None:
    key = "contact:ada"
    uid = add_subject(hub, "Ada Park", "person", "scope-a", (key,))
    updated, made = offer_people(
        hub,
        [
            Offer("Ada Park", (key,), "scope-a", "meetings", org="SCOPE-B", aliases=("Ada P",)),
            Offer("Casey Lane", ("contact:casey",), "scope-a", "meetings", org="scope-b"),
        ],
    )

    assert updated == Offered("extended", uid)
    assert made.code == "made"
    known = subjects(hub)
    assert (known[uid].scope, known[uid].org, known[uid].aliases) == ("scope-b", "SCOPE-B", ("Ada P",))
    assert known[made.uid].scope == "scope-b"


def test_folded_keys_join_the_survivor_and_conflicts_name_distinct_people(hub: Settings) -> None:
    key = "contact:donor"
    donor = add_subject(hub, "Ada Jones", "person", "shared", (key,))
    survivor = add_subject(hub, "Ada Park", "person", "shared", ("phone:123",))
    other = add_subject(hub, "Casey Lane", "person", "shared", ("contact:other",))
    assert merge_people(hub, donor, survivor).code == "merged"
    page = subjects(hub)[donor]
    legacy_key = "email:legacy@example.test"
    page.path.write_bytes(update_subject_header(page, keys=(key, legacy_key)))
    commit_path(hub, page.path)
    assert offer_people(hub, [Offer("", (key, "phone:123", legacy_key), "shared", "mail")]) == [
        Offered("extended", survivor)
    ]
    assert subjects(hub)[survivor].keys == ("phone:123", key, legacy_key)
    head = run_git(hub, "rev-parse", "HEAD")
    assert offer_people(hub, [Offer("Ada Park", (key, "contact:other"), "shared", "mail")]) == [
        Offered("key_held_elsewhere", others=tuple(sorted((survivor, other))))
    ]
    assert run_git(hub, "rev-parse", "HEAD") == head


def test_retired_identity_leaves_its_former_holders_keys_out_of_an_extension(hub: Settings) -> None:
    card, phone, email = "contact:ada", "phone:123", "email:ada@example.test"
    former = add_subject(hub, "Other Person", "person", "shared", (card, phone))
    target = add_subject(hub, "Ada Park", "person", "shared", (email,))
    assert retire_identifier(hub, former, "key", card).code == "retired"
    before = subjects(hub)[former]

    assert offer_people(hub, [Offer("Ada Jones", (card, phone, email), "shared", "contacts")]) == [
        Offered("extended", target)
    ]
    known = subjects(hub)
    assert known[former] == before
    assert known[target].keys == (email, card)
    assert known[target].aliases == ("Ada Jones",)


def test_inactive_contact_blocks_offer_with_another_persons_phone_and_new_email(hub: Settings) -> None:
    key = "contact:inactive"
    uid = add_subject(hub, "Ada Jones", "person", "shared", (key,))
    person = subjects(hub)[uid]
    person.path.write_text(person.path.read_text().replace('status: "active"', 'status: "inactive"'))
    commit_path(hub, person.path)
    target = add_subject(hub, "Ada Park", "person", "shared", ("phone:123",))
    head = run_git(hub, "rev-parse", "HEAD")
    before = subjects(hub)[target]
    content = before.path.read_bytes()
    offer = Offer("Ada Jones", (key, "phone:123", "email:ada.fixture@gmail.com"), "shared", "contacts")
    assert offer_people(hub, [offer]) == [Offered("inactive")]
    assert offer_people(hub, [replace(offer, name=before.title)], lookup_only=True) == [Offered("inactive")]
    assert before.path.read_bytes() == content
    assert run_git(hub, "rev-parse", "HEAD") == head


def test_retired_key_blocks_a_new_same_name_person_across_scopes(hub: Settings) -> None:
    key = "email:retired@example.test"
    uid = add_subject(hub, "Ada Park", "person", "scope-a", (key,))
    add_subject_aliases(hub, uid, ["Ada  Jones"])
    assert retire_identifier(hub, uid, "key", key).code == "retired"
    assert subjects(hub)[uid].keys == ()
    head = run_git(hub, "rev-parse", "HEAD")
    offer = Offer("  ADA Jones  ", (key.upper(), "contact:ada"), "scope-b", "mail")
    assert offer_people(hub, [offer]) == [Offered("retired")]
    assert run_git(hub, "rev-parse", "HEAD") == head


def test_same_name_extends_for_disjoint_first_party_kinds_in_scope(hub: Settings) -> None:
    name = "Ada Jones"
    add_subject(hub, name, "person", "scope-b", ("contact:other",))
    here = add_subject(hub, "Ada Park", "person", "scope-a", ("slug:ada-park", "phone:123"))
    add_subject_aliases(hub, here, ["Ada  Jones"])
    assert offer_people(hub, [Offer("ADA JONES", ("slug:ada-jones", "contact:ada"), "scope-a", "contacts")]) == [
        Offered("extended", here)
    ]
    assert subjects(hub)[here].keys == ("slug:ada-park", "phone:123", "slug:ada-jones", "contact:ada")


@pytest.mark.parametrize("lookup_only", [False, True])
@pytest.mark.parametrize("name", ["Sam", "Guest 12", "Unknown Attendee", "A| B", "A@ B", "1 2", "Sam\nPark"])
def test_invalid_names_cannot_make_or_extend(hub: Settings, lookup_only: bool, name: str) -> None:
    if name == "Sam":
        add_subject(hub, name, "person", "shared", ("phone:123",))
    head = run_git(hub, "rev-parse", "HEAD")
    offer = Offer(name, ("contact:sam",), "shared", "contacts")
    assert offer_people(hub, [offer], lookup_only=lookup_only, require_full_name=True) == [Offered("bad_name")]
    assert run_git(hub, "rev-parse", "HEAD") == head


def test_capture_full_name_refuses_names_with_digits(hub: Settings) -> None:
    names = ("2F-West - Ferns, W (8)", "100: Seed Room 4")
    offers = [Offer(name, (f"contact:room-{index}",), "shared", "calendar") for index, name in enumerate(names)]
    head = run_git(hub, "rev-parse", "HEAD")
    assert offer_people(hub, offers, require_full_name=True) == [Offered("bad_name"), Offered("bad_name")]
    assert run_git(hub, "rev-parse", "HEAD") == head


def test_capture_full_name_normalizes_exchange_names_for_creation_and_matching(hub: Settings) -> None:
    dev = add_subject(hub, "Dev K. Rao", "person", "shared", ())
    make = Offer("Ito, Ben M.", ("contact:ben",), "shared", "mail")
    extend = Offer("Rao, Dev K.", ("contact:dev",), "shared", "mail")

    (made,) = offer_people(hub, [make], require_full_name=True)
    assert made.code == "made"
    assert offer_people(hub, [extend], lookup_only=True, require_full_name=True) == [Offered("extended", dev)]
    known = subjects(hub)
    assert known[made.uid].title == "Ben M. Ito"
    assert known[dev].keys == extend.keys


def test_normalize_full_name_preserves_credentials_and_multiword_surnames() -> None:
    examples = {
        "Jane Smith, MD": "Jane Smith, MD",
        "Smith, MD": "Smith, MD",
        "Sam Rivers, PMP": "Sam Rivers, PMP",
        "Smith, MD PhD": "Smith, MD PhD",
        "Van Buren, Martin": "Van Buren, Martin",
        "Stone, Eli": "Eli Stone",
        "Ito, Ben M.": "Ben M. Ito",
        "Rao, Dev K.": "Dev K. Rao",
        "Park-Marsh, Cleo A.": "Cleo A. Park-Marsh",
        "O'Shea, Siobhán": "Siobhán O'Shea",
    }
    assert {name: normalize_full_name(name) for name in examples} == examples


@pytest.mark.parametrize("lookup_only", [False, True])
def test_role_mailboxes_cannot_make_or_extend_by_name(hub: Settings, lookup_only: bool) -> None:
    key = "email:ADA-NOTIFICATIONS@scope-a.example"
    person = add_subject(hub, "Ada Park", "person", "scope-a", ("phone:123",))
    head = run_git(hub, "rev-parse", "HEAD")
    offers = [
        Offer("Ada Park", (key,), "scope-a", "mail"),
        Offer("New Person", ("email:support+west@scope-a.example",), "scope-a", "mail"),
    ]
    assert offer_people(hub, offers, lookup_only=lookup_only) == [Offered("role_mailbox")] * 2
    assert subjects(hub)[person].keys == ("phone:123",)
    assert run_git(hub, "rev-parse", "HEAD") == head


def test_nameless_slack_offer_extends_by_held_email(hub: Settings) -> None:
    key = "email:casey@scope-a.example"
    uid = add_subject(hub, "Casey Field", "person", "scope-a", (key,))
    head = run_git(hub, "rev-parse", "HEAD")
    offer = Offer("", (key, "slack:UFIELD0001"), "scope-a", "slack")
    assert offer_people(hub, [offer], lookup_only=True) == [Offered("unmatched")]
    assert run_git(hub, "rev-parse", "HEAD") == head
    assert offer_people(hub, [offer]) == [Offered("extended", uid)]
    person = subjects(hub)[uid]
    assert (person.keys, person.aliases) == (offer.keys, ())
    assert offer_people(hub, [offer]) == [Offered("joined", uid)]
    assert offer_people(hub, [replace(offer, keys=("phone:123",))]) == [Offered("no_name")]


def test_role_mailbox_does_not_block_a_known_cards_personal_keys(hub: Settings) -> None:
    role = "email:info@scope-a.example"
    other = add_subject(hub, "Other Person", "person", "shared", (role,))
    card = "contact:ada"
    uid = add_subject(hub, "Ada Park", "person", "shared", (card,))
    phone, email = "phone:123", "email:ada.fixture@gmail.com"

    assert offer_people(hub, [Offer("Ada Park", (role, card, phone, email), "shared", "contacts")]) == [
        Offered("extended", uid)
    ]
    known = subjects(hub)
    assert known[uid].keys == (card, phone, email)
    assert known[other].keys == (role,)


@pytest.mark.parametrize("local", ["elodie.ng", "elodieng", "eng", "elodie_ng", "elodie-ng"])
def test_second_address_can_fit_first_and_last_words_without_case_or_accents(hub: Settings, local: str) -> None:
    title = "Élodie Marie Ng"
    uid = add_subject(hub, title, "person", "shared", ("email:existing@example.test",))
    key = f"EMAIL:{local.upper()}@EXAMPLE.TEST"
    assert offer_people(hub, [Offer(title, (key,), "shared", "mail")]) == [Offered("extended", uid)]
    assert subjects(hub)[uid].keys == ("email:existing@example.test", key)


@pytest.mark.parametrize(
    ("title", "alias", "offered_name", "local", "joins"),
    [
        ("Ben Harrow :wave:", "", "Ben Harrow :wave:", "bharrow", True),
        ("Oscar Vance - Seed Keeper", "", "Oscar Vance - Seed Keeper", "ovance", True),
        ("Gabi Holt", "Gabriela Holt", "Gabi Holt", "gabriela.holt", True),
        ("Gabriela Holt", "Gabi Holt", "Gabi Holt", "gabriela.holt", True),
        ("Ben Harrow :wave:", "", "Ben Harrow :wave:", "bwave", False),
    ],
)
def test_second_address_fits_alphabetic_words_from_the_offer_title_or_alias(
    hub: Settings, title: str, alias: str, offered_name: str, local: str, joins: bool
) -> None:
    original = "email:existing@example.test"
    uid = add_subject(hub, title, "person", "shared", (original,))
    if alias:
        add_subject_aliases(hub, uid, [alias])
    key = f"email:{local}@example.test"

    (result,) = offer_people(hub, [Offer(offered_name, (key,), "shared", "mail")])

    known = subjects(hub)
    if joins:
        assert result == Offered("extended", uid)
        assert known[uid].keys == (original, key)
    else:
        assert result == Offered("name_held", others=(uid,))
        assert known[uid].keys == (original,)


def test_unmatched_keyed_offer_makes_a_person_and_requires_a_name(hub: Settings) -> None:
    old = add_subject(hub, "Ada Park", "person", "scope-a", ("email:old@example.test",))
    head = run_git(hub, "rev-parse", "HEAD")
    result, missing = offer_people(
        hub,
        [
            Offer("Ari Park", ("email:unrelated@example.test",), "scope-a", "mail", "example", ("AP",)),
            Offer("  ", ("phone:123",), "scope-a", "mail"),
        ],
    )
    assert result.code == "made" and result.uid != old
    assert missing == Offered("no_name")
    person = subjects(hub)[result.uid]
    assert (person.title, person.scope, person.org, person.aliases) == ("Ari Park", "scope-a", "example", ("AP",))
    assert person.keys == ("email:unrelated@example.test",)
    assert result.uid in (hub.root / "map.md").read_text()
    assert run_git(hub, "rev-parse", "HEAD^") == head
    assert run_git(hub, "log", "-1", "--format=%s") == f"subject: {result.uid} made keys aliases org from mail"


def test_name_only_offers_validate_then_make_or_join_in_scope(hub: Settings) -> None:
    offers = [
        Offer("Ada", ("slug:ada",), "scope-a", "notes"),
        Offer("Ada Park", ("slug:ada-park",), "scope-a", "notes", org="example"),
        Offer("Ada Park", ("slug:ada-park",), "scope-a", "notes"),
        Offer("Ada  Park", ("slug:ap",), "scope-a", "notes"),
        Offer("ada park", ("slug:ada-park",), "scope-a", "notes"),
        Offer("Ada Park", ("slug:ada-park-scope-b",), "scope-b", "notes"),
    ]
    bad, with_org, made, extended, joined, other_scope = offer_people(hub, offers)
    assert (bad, with_org) == (Offered("bad_name"), Offered("name_only_with_org"))
    assert made.code == "made"
    assert other_scope == Offered("name_held", others=(made.uid,))
    assert extended == Offered("extended", made.uid)
    assert joined == Offered("joined", made.uid)
    assert subjects(hub)[made.uid].keys == ("slug:ada-park", "slug:ap")


def test_name_only_offer_is_held_when_same_name_person_has_no_keys(hub: Settings) -> None:
    uid = add_subject(hub, "Ada Park", "person", "scope-a", ())
    (result,) = offer_people(hub, [Offer("Ada Park", ("slug:ada-park",), "scope-a", "notes")])
    assert result == Offered("name_held", others=(uid,))
    assert subjects(hub)[uid].keys == ()


def test_lookup_only_requires_a_unique_full_title_or_alias(hub: Settings) -> None:
    hub = replace(hub, extra={"mail": {"own_domains": ["example.test"]}})
    uid = add_subject(hub, "Ada Park", "person", "shared", ())
    add_subject_aliases(hub, uid, ["Ada", "Ada Jones", "Ada Hill"])
    other = add_subject(hub, "Ada Hill", "person", "shared", ())
    offers = [
        Offer(name, (f"email:{address}@example.test",), "", "mail")
        for name, address in (
            ("Ada", "short"),
            ("Ada Hill", "ambiguous"),
            (" ada  jones ", "alias"),
            ("Ada Park", "alias"),
        )
    ]
    unmatched, ambiguous, extended, joined = offer_people(hub, offers, lookup_only=True)
    assert unmatched == Offered("unmatched")
    assert ambiguous == Offered("ambiguous_name", others=tuple(sorted((uid, other))))
    assert (extended, joined) == (Offered("extended", uid), Offered("joined", uid))
    assert subjects(hub)[uid].keys == ("email:alias@example.test",)


@pytest.mark.parametrize(
    ("held", "offered", "outcome"),
    [
        ("email:existing@example.test", "email:unrelated@example.test", "unmatched"),
        ("email:existing@example.test", "email:ada.park@example.test", "extended"),
        ("phone:+12025550101", "email:ada.park@example.test", "unmatched"),
    ],
)
def test_lookup_only_checks_the_name_fit_for_a_second_email(
    hub: Settings, held: str, offered: str, outcome: str
) -> None:
    uid = add_subject(hub, "Ada Park", "person", "scope-a", (held,))
    results = offer_people(hub, [Offer("Ada Park", (offered,), "", "mail")], lookup_only=True)
    if outcome == "extended":
        assert results == [Offered("extended", uid)]
        assert subjects(hub)[uid].keys == (held, offered)
    else:
        assert results == [Offered("unmatched")]
        assert subjects(hub)[uid].keys == (held,)


@pytest.mark.parametrize("lookup_only", [False, True])
def test_orchard_namesakes_never_take_each_others_email(hub: Settings, lookup_only: bool) -> None:
    first = add_subject(hub, "Ada Park", "person", "scope-a", ("phone:123",))
    second = add_subject(hub, "Ada Park", "person", "scope-b", ("phone:456",))
    head = run_git(hub, "rev-parse", "HEAD")
    offer = Offer("Ada Park", ("email:ada.park@scope-b.example",), "scope-a", "mail")

    assert offer_people(hub, [offer], lookup_only=lookup_only) == [
        Offered("ambiguous_name" if lookup_only else "name_held", others=tuple(sorted((first, second))))
    ]
    assert run_git(hub, "rev-parse", "HEAD") == head
    assert subjects(hub)[first].keys == ("phone:123",)
    assert subjects(hub)[second].keys == ("phone:456",)


@pytest.mark.parametrize("lookup_only", [False, True])
def test_first_email_from_unrelated_domain_cannot_attach(hub: Settings, lookup_only: bool) -> None:
    person = add_subject(hub, "Ada Park", "person", "scope-a", ("phone:123",))
    head = run_git(hub, "rev-parse", "HEAD")
    offer = Offer("Ada Park", ("email:ada.park@outside.test",), "scope-a", "mail")

    expected = Offered("unmatched") if lookup_only else Offered("name_held", others=(person,))
    assert offer_people(hub, [offer], lookup_only=lookup_only) == [expected]
    assert run_git(hub, "rev-parse", "HEAD") == head
    assert subjects(hub)[person].keys == ("phone:123",)
    scoped = replace(offer, keys=("email:legacy-id@scope-a.example",))
    assert offer_people(hub, [scoped], lookup_only=lookup_only) == [Offered("extended", person)]
    assert subjects(hub)[person].keys == ("phone:123", *scoped.keys)


@pytest.mark.parametrize("lookup_only", [False, True])
def test_colleague_can_attach_orchard_address_in_that_orchards_scope(hub: Settings, lookup_only: bool) -> None:
    hub = replace(hub, extra={"mail": {"own_org": "Fernhill", "own_domains": ["fernhill.example"]}})
    own_key = "email:ada.park@fernhill.example"
    orchard_key = "email:apark@scope-a.example"
    person = add_subject(hub, "Ada Park", "person", "shared", (own_key,))
    offer = Offer("Ada Park", (orchard_key,), "scope-b", "meetings", "scope-a")
    head = run_git(hub, "rev-parse", "HEAD")

    expected = Offered("unmatched") if lookup_only else Offered("name_held", others=(person,))
    assert offer_people(hub, [offer], lookup_only=lookup_only) == [expected]
    assert run_git(hub, "rev-parse", "HEAD") == head
    assert offer_people(hub, [replace(offer, scope="scope-a")], lookup_only=lookup_only) == [
        Offered("extended", person)
    ]
    saved = subjects(hub)[person]
    assert saved.keys == (own_key, orchard_key)
    assert saved.scope == "shared"
    assert saved.org == ("" if lookup_only else "Fernhill")


def test_roster_colleague_takes_orchard_address_offered_in_colleagues_scope(hub: Settings) -> None:
    hub = replace(hub, extra={"mail": {"own_org": "fernhill", "own_domains": ["fernhill.example"]}})
    settle(hub, [Key("domain:orchard.example", "orchard")])
    own = "email:corin.fairbanks@fernhill.example"
    orchard = "email:cfairbanks@orchard.example"
    uid = add_subject(hub, "Corin Fairbanks", "person", "shared", (own,))
    offer = Offer("Corin Fairbanks", (orchard,), "shared", "meetings", "FERNHILL")

    assert offer_people(hub, [offer]) == [Offered("extended", uid)]
    found = subjects(hub)[uid]
    assert (found.scope, found.org, found.keys) == ("shared", "fernhill", (own, orchard))


def test_public_address_needs_a_unique_full_name_and_additional_email_name_fit(hub: Settings) -> None:
    uid = add_subject(hub, "Ada Jones", "person", "scope-a", ("phone:123",))
    first = Offer("Ada Jones", ("email:something.fixture@gmail.com",), "scope-a", "mail")
    second = replace(first, keys=("email:unrelated@outlook.com",))
    fitting = replace(first, keys=("email:ajones@outlook.com",))
    assert offer_people(hub, [first, second, fitting], lookup_only=True) == [
        Offered("extended", uid),
        Offered("unmatched"),
        Offered("extended", uid),
    ]
    assert subjects(hub)[uid].keys == ("phone:123", *first.keys, *fitting.keys)
    other = add_subject(hub, "Ada Jones", "person", "scope-b", ("phone:456",))
    ambiguous = replace(first, keys=("email:ada.jones@outlook.com",))
    others = tuple(sorted((uid, other)))
    assert offer_people(hub, [ambiguous]) == [Offered("name_held", others=others)]
    assert offer_people(hub, [ambiguous], lookup_only=True) == [Offered("ambiguous_name", others=others)]


def test_first_gmail_address_is_ambiguous_for_two_phone_only_namesakes(hub: Settings) -> None:
    first = add_subject(hub, "Ada Jones", "person", "scope-a", ("phone:123",))
    second = add_subject(hub, "Ada Jones", "person", "scope-b", ("phone:456",))
    head = run_git(hub, "rev-parse", "HEAD")
    offer = Offer("Ada Jones", ("email:ada.jones.fixture@gmail.com",), "scope-a", "mail")

    assert offer_people(hub, [offer], lookup_only=True, require_full_name=True) == [
        Offered("ambiguous_name", others=tuple(sorted((first, second))))
    ]
    known = subjects(hub)
    assert known[first].keys == ("phone:123",)
    assert known[second].keys == ("phone:456",)
    assert run_git(hub, "rev-parse", "HEAD") == head


def test_same_names_lists_unique_holds_and_clears_landed_offers(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    uid = add_subject(hub, "Ada Park", "person", "scope-a", ("slack:existing",))
    offer = Offer("Ada Park", ("contact:new", "phone:123"), "scope-b", "meetings")
    preview = Offered("name_held", others=(uid,))
    head = run_git(hub, "rev-parse", "HEAD")
    state = hub.state / STATE
    assert offer_people(hub, [offer], dry_run=True) == [preview]
    assert not state.exists()
    assert offer_people(hub, [offer, replace(offer, name=" ADA PARK ", keys=offer.keys[::-1])]) == [preview, preview]
    assert run_git(hub, "rev-parse", "HEAD") == head
    assert capsys.readouterr().out == ""

    assert call(settings_path, "subject", "same-names", "--scope", "scope-b") == 0
    assert json.loads(capsys.readouterr().out) == {
        "code": "listed",
        "groups": [],
        "held": [
            {"name": "Ada Park", "keys": list(offer.keys), "source": "meetings", "scope": "scope-b", "namesakes": [uid]}
        ],
    }
    assert call(settings_path, "subject", "same-names", "--scope", "scope-a") == 0
    assert json.loads(capsys.readouterr().out) == {"code": "listed", "groups": []}
    assert offer_people(hub, [replace(offer, scope="scope-a")]) == [Offered("extended", uid)]
    assert not state.exists()


def test_same_names_clears_holds_when_active_person_holds_all_keys(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    uid = add_subject(hub, "Ada Park", "person", "scope-a", ("slack:existing",))
    offer = Offer("Ada Park", ("email:ada@scope-b.example", "phone:123"), "scope-b", "mail")
    assert offer_people(hub, [offer]) == [Offered("name_held", others=(uid,))]
    assert call(settings_path, "subject", "attach", uid, "--key", "email:ADA@SCOPE-B.EXAMPLE") == 0
    assert (hub.state / STATE).exists()
    assert call(settings_path, "subject", "attach", uid, "--key", "phone:123") == 0
    assert not (hub.state / STATE).exists()
    capsys.readouterr()
    assert call(settings_path, "subject", "same-names") == 0
    assert json.loads(capsys.readouterr().out) == {"code": "listed", "groups": []}


def test_health_reports_pending_person_offers_in_one_line(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    uid = add_subject(hub, "Ada Park", "person", "scope-a", ("contact:ada",))
    assert call(settings_path, "health") == 0
    assert capsys.readouterr().out == ""

    first = Offer("Ada Park", ("phone:123",), "scope-b", "texts")
    second = Offer("Ada Park", ("email:ada@scope-b.example",), "scope-b", "mail")
    assert offer_people(hub, [first, first, second]) == [Offered("name_held", others=(uid,))] * 3
    state = hub.state / STATE
    before = state.read_bytes()
    assert call(settings_path, "health") == 0
    assert capsys.readouterr().out == (
        f"hub {hub.name}: 2 held person offers. Run hub subject same-names for details.\n"
    )
    assert state.read_bytes() == before

    for offer in (first, second):
        assert call(settings_path, "subject", "attach", uid, "--key", offer.keys[0]) == 0
    capsys.readouterr()
    assert call(settings_path, "health") == 0
    assert capsys.readouterr().out == ""


def test_adding_or_merging_people_clears_resolved_holds(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    uid = add_subject(hub, "Ada Park", "person", "scope-a", ("phone:123",))
    offer = Offer("Ada Park", ("slack:ada", "contact:ada"), "shared", "meetings")
    assert offer_people(hub, [offer]) == [Offered("name_held", others=(uid,))]
    donor = add_subject(hub, "Ada Donor", "person", "shared", (offer.keys[0],))
    target = add_subject(hub, "Ada Target", "person", "shared", (offer.keys[1],))
    assert (hub.state / STATE).exists()
    assert call(settings_path, "subject", "merge", donor, "--into", target) == 0
    assert not (hub.state / STATE).exists()
    other = replace(offer, keys=("slack:new",))
    assert offer_people(hub, [other]) == [Offered("name_held", others=(uid,))]
    assert (
        call(
            settings_path,
            "subject",
            "add",
            "--title",
            "New Person",
            "--type",
            "person",
            "--scope",
            "shared",
            "--key",
            "slack:new",
        )
        == 0
    )
    assert not (hub.state / STATE).exists()
    capsys.readouterr()


def test_name_only_offer_without_a_key_is_refused(hub: Settings) -> None:
    head = run_git(hub, "rev-parse", "HEAD")
    assert offer_people(hub, [Offer("Ada Park", (), "shared", "notes")]) == [Offered("no_key")]
    assert run_git(hub, "rev-parse", "HEAD") == head


def test_name_only_ambiguity_lists_each_candidate_and_keyed_offer_is_held(hub: Settings) -> None:
    first = add_subject(hub, "Ada Park", "person", "shared", ("slug:ada-park",))
    second = add_subject(hub, "Ada Jones", "person", "shared", ("slug:ada-jones",))
    add_subject_aliases(hub, second, ["Ada Park"])
    ambiguous, keyed = offer_people(
        hub,
        [Offer("Ada Park", ("slug:ap",), "shared", "notes"), Offer("Ada Park", ("contact:ada",), "shared", "contacts")],
    )
    assert ambiguous == Offered("ambiguous_name", others=tuple(sorted((first, second))))
    assert keyed == Offered("name_held", others=ambiguous.others)


def test_offer_refuses_invalid_values_and_keeps_processing(hub: Settings) -> None:
    name = "Ada Park"
    results = offer_people(
        hub,
        [
            Offer(name, ("contact:two words",), "shared", "contacts"),
            Offer(name, ("contact:ada",), "shared", "contacts", org="two words"),
            Offer(name, ("contact:ada",), "shared", "two words"),
            Offer(name, ("contact:ada",), "missing", "contacts"),
            Offer(name, ("contact:ada",), "shared", "contacts"),
        ],
    )
    for offer, word in zip(results, ("key", "org", "source", "scope"), strict=False):
        assert offer.code == "refused" and word in offer.detail
    assert results[-1].code == "made"
    assert [p.uid for p in subjects(hub).values() if p.type == "person"] == [results[-1].uid]


def test_nonprintable_aliases_are_skipped_when_extending_a_person(hub: Settings) -> None:
    card, phone = "contact:ada", "phone:123"
    uid = add_subject(hub, "Ada Park", "person", "shared", (card,))
    offer = Offer("Ada Park", (card, phone), "shared", "contacts", aliases=("Odd\x07Nickname", "Ada\nP", "AP"))

    assert offer_people(hub, [offer]) == [Offered("extended", uid)]

    person = subjects(hub)[uid]
    assert person.keys == (card, phone)
    assert person.aliases == ("AP",)


def test_malformed_alias_header_refuses_one_offer_and_allows_the_next(hub: Settings) -> None:
    uid = add_subject(hub, "Ada Park", "person", "shared", ("contact:ada",))
    person = subjects(hub)[uid]
    before = person.path.read_bytes().replace(b"\n---\n", b"\naliases: invalid\n---\n", 1)
    person.path.write_bytes(before)
    commit_path(hub, person.path)
    head = run_git(hub, "rev-parse", "HEAD")

    refused, made = offer_people(
        hub,
        [
            Offer("Ada Jones", ("contact:ada", "phone:123"), "shared", "contacts"),
            Offer("Casey Lane", ("contact:casey",), "shared", "contacts"),
        ],
    )

    assert refused == Offered("refused", detail="subject: aliases must be a list")
    assert made.code == "made" and subjects(hub)[made.uid].title == "Casey Lane"
    assert person.path.read_bytes() == before
    assert run_git(hub, "rev-parse", "HEAD^") == head
    assert run_git(hub, "status", "--porcelain") == ""


def test_dry_run_and_live_batch_use_earlier_keys_and_aliases_in_order(hub: Settings) -> None:
    head = run_git(hub, "rev-parse", "HEAD")
    map_path = hub.root / "map.md"
    saved_map = map_path.read_bytes()
    lock = hub.state / "publish.lock"
    lock.unlink()
    offers = [
        Offer("Ada Park", ("contact:ada",), "scope-a", "contacts"),
        Offer("Ada Jones", ("contact:ada", "phone:123"), "scope-a", "contacts"),
        Offer("ADA JONES", ("email:ada@scope-a.example",), "scope-a", "mail"),
        Offer("", ("phone:123", "email:ADA@scope-a.example"), "scope-b", "mail"),
    ]
    dry = offer_people(hub, offers, dry_run=True)
    assert [item.code for item in dry] == ["made", "extended", "extended", "joined"]
    assert dry[0].uid and {item.uid for item in dry} == {dry[0].uid}
    assert run_git(hub, "rev-parse", "HEAD") == head
    assert not lock.exists() and map_path.read_bytes() == saved_map
    assert all(person.type != "person" for person in subjects(hub).values())
    assert run_git(hub, "status", "--porcelain") == ""

    live = offer_people(hub, offers)
    assert [item.code for item in live] == [item.code for item in dry]
    assert {item.uid for item in live} == {live[0].uid}
    assert subjects(hub)[live[0].uid].aliases == ("Ada Jones",)
    assert run_git(hub, "rev-parse", "HEAD~3") == head


def test_write_failure_restores_the_attempt_and_stops_the_batch(hub: Settings) -> None:
    hook = hub.root / ".git" / "hooks" / "pre-commit"
    hook.write_text(
        "#!/bin/sh\n"
        "if git grep --cached --quiet 'Fail Person' -- subjects; then\n"
        "    echo 'test hook declined the commit' >&2\n"
        "    exit 1\n"
        "fi\n"
    )
    hook.chmod(0o755)
    head = run_git(hub, "rev-parse", "HEAD")
    made, failed, skipped = offer_people(
        hub,
        [
            Offer("Ada Park", ("contact:ada",), "shared", "contacts"),
            Offer("Fail Person", ("contact:fail",), "shared", "contacts"),
            Offer("Casey Lane", ("contact:casey",), "shared", "contacts"),
        ],
    )
    assert made.code == "made"
    assert failed == Offered("write_failed", detail="test hook declined the commit")
    assert skipped == Offered("not_tried")
    assert [p.uid for p in subjects(hub).values() if p.type == "person"] == [made.uid]
    assert "Fail Person" not in (hub.root / "map.md").read_text()
    assert run_git(hub, "rev-parse", "HEAD^") == head
    assert run_git(hub, "status", "--porcelain") == ""


def test_attach_cli_reports_holders_and_reattaches_a_retired_key_in_one_commit(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    key = "email:shared@example.test"
    uid = add_subject(hub, "Ada Park", "person", "shared", (key,))
    other = add_subject(hub, "Casey Lane", "person", "scope-a", ())
    capsys.readouterr()
    head = run_git(hub, "rev-parse", "HEAD")
    assert call(settings_path, "subject", "attach", other, "--key", key.upper()) == 1
    assert json.loads(capsys.readouterr().out) == {"code": "key_held_elsewhere", "others": [uid]}
    assert call(settings_path, "subject", "attach", uid, "--key", "no-kind") == 1
    assert json.loads(capsys.readouterr().out) == {"code": "bad_key"}
    assert run_git(hub, "rev-parse", "HEAD") == head

    assert retire_identifier(hub, uid, "key", key.upper()).code == "retired"
    head = run_git(hub, "rev-parse", "HEAD")
    assert call(settings_path, "subject", "attach", uid, "--key", key) == 0
    assert json.loads(capsys.readouterr().out) == {"code": "attached"}
    assert run_git(hub, "rev-parse", "HEAD^") == head
    person = subjects(hub)[uid]
    assert person.keys == (key,) and person.retired == ()


def test_same_names_cli_groups_normalized_full_names_within_and_across_scopes(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    first = add_subject(hub, "Ada  Park", "person", "scope-a", ())
    second = add_subject(hub, "Ada Jones", "person", "scope-a", ())
    across = add_subject(hub, "ADA PARK", "person", "scope-b", ())
    folded = add_subject(hub, "Ada Park", "person", "shared", ())
    assert merge_people(hub, folded, first).code == "merged"
    add_subject(hub, "Ada Park", "project", "shared", ())
    add_subject_aliases(hub, first, ["Ada"])
    add_subject_aliases(hub, second, ["Ada", "Ada Park"])
    capsys.readouterr()
    head = run_git(hub, "rev-parse", "HEAD")

    assert call(settings_path, "subject", "same-names") == 0
    result = json.loads(capsys.readouterr().out)
    assert result["code"] == "listed"
    (group,) = result["groups"]
    assert group["name"] == "ada park"
    assert {p["uid"]: p["scope"] for p in group["people"]} == {first: "scope-a", second: "scope-a", across: "scope-b"}
    assert call(settings_path, "subject", "same-names", "--scope", "scope-a") == 0
    (group,) = json.loads(capsys.readouterr().out)["groups"]
    assert {p["uid"] for p in group["people"]} == {first, second}
    assert call(settings_path, "subject", "same-names", "--scope", "scope-b") == 0
    assert json.loads(capsys.readouterr().out) == {"code": "listed", "groups": []}
    assert run_git(hub, "rev-parse", "HEAD") == head
    assert run_git(hub, "status", "--porcelain") == ""
