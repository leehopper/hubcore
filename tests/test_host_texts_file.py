from __future__ import annotations

import json
import re
import sqlite3
import sys
from base64 import b64decode
from contextlib import closing
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta, tzinfo
from pathlib import Path

import pytest
import test_openlist
from test_host_texts import GUEST, FakeGuest, card, page
from test_librarian import call, handles, model, prompts

from hubcore import health, librarian, queue, versions
from hubcore.layout import filing_refusal, subjects
from hubcore.publish import git, published_writers, skip
from hubcore.reader import timeline
from hubcore.records import record_files
from hubcore.scope import Key, add_subject, retire_identifier, settle
from hubcore.settings import Settings
from hubcore.topics import merge_people
from hubhost import cli, texts, texts_file
from hubhost.texts_people import Contact, handle_key, people_options, sync_people

NOW = datetime(2026, 11, 25, 5, 10, tzinfo=UTC)
DAY = NOW - timedelta(days=1)
HANDLE = "+15550101337"
CHAT = f"iMessage;-;{HANDLE}"


def message(guid: str, at: datetime = DAY, **fields: object) -> dict:
    return {
        "guid": guid,
        "chat_id": 42,
        "chat_guid": CHAT,
        "chat_name": "Weekend plans",
        "created_at": at.isoformat(),
        "participants": [HANDLE],
        "sender": HANDLE,
        "sender_name": "Alice",
        "text": "Let's meet at the station.",
        "attachments": [],
        **fields,
    }


@pytest.fixture
def store(hub: Settings):
    folder = hub.state / "texts"
    folder.mkdir()
    with closing(sqlite3.connect(folder / texts.DATABASE)) as db:
        db.executescript(texts.SCHEMA)
        yield db


def seed(db: sqlite3.Connection, *rows: dict) -> None:
    with db:
        db.executemany(
            "INSERT INTO messages VALUES (?, ?, ?, ?)",
            [(row["guid"], row["chat_id"], texts.timestamp(row["created_at"]), json.dumps(row)) for row in rows],
        )


def update(db: sqlite3.Connection, row: dict, at: datetime, *, unsent: bool = False, **fields: object) -> None:
    edited_stamp, unsent_stamp = ("", at.isoformat()) if unsent else (at.isoformat(), "")
    payload = {**row, **fields, "edited_at": edited_stamp, "unsent_at": unsent_stamp}
    with db:
        db.execute(
            "INSERT INTO updates VALUES (?, ?, ?, ?, ?)",
            (row["guid"], edited_stamp, unsent_stamp, at.timestamp(), json.dumps(payload)),
        )


@pytest.fixture
def file_texts(settings_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]):
    clock = NOW

    class Clock(datetime):
        @classmethod
        def now(cls, tz: tzinfo | None = None) -> datetime:
            return clock.astimezone(tz)

    monkeypatch.setattr(texts, "datetime", Clock)

    def run(*args: str, now: datetime = NOW) -> None:
        nonlocal clock
        clock = now
        assert texts.main(["file", "--settings", str(settings_path), *args]) == 0
        assert capsys.readouterr() == ("", "")

    return run


def due(hub: Settings) -> list[queue.Source]:
    with closing(queue.open_db(hub, readonly=True)) as db:
        return queue.due(db, -1, family="texts")


def test_files_one_direct_conversation_day_in_hub_time(hub: Settings, settings_path: Path, store, file_texts) -> None:
    settings_path.write_text(settings_path.read_text().replace("Etc/UTC", "America/New_York"))
    question = "Please bring the printed choir tickets to the concert entrance."
    seed(
        store,
        message("earlier", DAY - timedelta(minutes=30), text="Let's coordinate the trip."),
        message("unrelated", DAY - timedelta(minutes=29), chat_guid="another chat", text="Unrelated conversation"),
        message(
            "arriving",
            NOW - timedelta(minutes=11),
            sender="owner@example.test",
            is_from_me=True,
            text="On my way.\nSee you there!",
        ),
        message("tickets", NOW - timedelta(minutes=18), text=question, attachments=[{"filename": "/guest/ticket.pdf"}]),
        message(
            "reaction", NOW - timedelta(minutes=15), is_reaction=True, reaction_emoji="👍", reacted_to_guid="tickets"
        ),
    )
    file_texts("--since", "2026-11-24")
    (source,) = due(hub)
    path = hub.root / source.path
    assert path.parent == hub.root / hub.layout.sources / "texts/2026/11-24"
    assert re.fullmatch(r"[0-9a-f]{24}", path.stem)
    assert source.source_id == f"texts:{path.stem}:2026-11-24"
    assert source.scope == "shared"
    assert source.keys == (f"phone:{HANDLE}",)
    content = path.read_text()
    assert 'title: "Weekend plans"\nkind: direct\ndate: 2026-11-24' in content
    assert f'{{"name": "Alice", "handle": "phone:{HANDLE}"}}' in content
    assert '{"name": "Owner Name", "handle": "email:owner@example.test"}' in content
    assert versions.body(content).splitlines() == [
        f"23:52 Alice: {question} [attachment: ticket.pdf]",
        f'23:55 Alice reacted 👍 to "{question[:60]}"',
        "23:59 Owner Name: On my way. See you there!",
    ]
    assert "never record or quote" in source.context
    before, _, after = source.context.partition("11-23 23:40 Alice: Let's coordinate the trip.")
    assert "EARLIER TALK" in before and after.strip() == "===== END EARLIER TALK ====="
    assert "Unrelated" not in source.context and "coordinate" not in content
    assert git(hub, "show", f"HEAD:{source.path}") == content.rstrip()


def test_group_uses_each_senders_name_or_handle(hub: Settings, store, file_texts) -> None:
    group = {"chat_guid": "iMessage;+;a-group", "chat_name": "Group plans", "is_group": True}
    seed(
        store,
        message("alice", **group, participants=[HANDLE, "bob@example.test", "cara@example.test"]),
        message("bob", DAY + timedelta(minutes=1), **group, sender="bob@example.test", sender_name="Bob"),
        message("cara", DAY + timedelta(minutes=2), **group, sender="cara@example.test", sender_name=None),
    )
    file_texts("--since", "2026-11-24")
    (source,) = due(hub)
    assert set(source.keys) == {f"phone:{HANDLE}", "email:bob@example.test", "email:cara@example.test"}
    content = (hub.root / source.path).read_text()
    assert 'title: "Group plans"\nkind: group' in content
    assert versions.body(content).splitlines() == [
        "05:10 Alice: Let's meet at the station.",
        "05:11 Bob: Let's meet at the station.",
        "05:12 cara@example.test: Let's meet at the station.",
    ]


@pytest.mark.parametrize(
    ("handle", "country_code", "key"),
    [
        (" (202) 555-0100 ", "1", "phone:+12025550100"),
        ("1-202-555-0100", "1", "phone:+12025550100"),
        ("+44 20 7946 0100", "1", "phone:+442079460100"),
        ("20 7946 0100", "44", "phone:+442079460100"),
        ("44 20 7946 0100", "44", "phone:+442079460100"),
        ("12-345", "1", "phone:12345"),
        (" ADA@Example.TEST ", "1", "email:ada@example.test"),
    ],
)
def test_normalizes_contact_and_message_handles(handle: str, country_code: str, key: str) -> None:
    assert handle_key(handle, country_code) == key


def test_file_adds_only_card_backed_people_from_authored_direct_chats(
    hub: Settings, store: sqlite3.Connection, file_texts, monkeypatch: pytest.MonkeyPatch
) -> None:
    guest = FakeGuest()
    monkeypatch.setattr(texts, "ssh", guest)
    guest.replies["after 0"] = page(0)
    direct = card(
        "ada",
        first="Ada",
        last="Jones",
        nickname="AJ",
        organization="Example",
        phones=["(555) 010-1337", "+44 20 7946 0100"],
        emails=["ADA@Example.TEST"],
    )
    group = card("group-only", phones=[], emails=["group@example.test"])
    incoming = card("incoming-only", phones=[], emails=["incoming@example.test"])
    guest.replies["contacts"] = json.dumps([direct, group, incoming]).encode()
    assert texts.pull(hub.state, "messages-guest", now=NOW) == ""
    seed(
        store,
        message("incoming", participants=[], sender="1 (555) 010-1337"),
        message("outgoing", participants=[], sender="Owner@example.test", is_from_me=True),
        message(
            "email", chat_guid="email", participants=["ada@example.test"], sender="owner@example.test", is_from_me=True
        ),
        message(
            "no-card",
            chat_guid="unknown",
            participants=["unknown@example.test"],
            sender="owner@example.test",
            is_from_me=True,
        ),
        message(
            "group",
            chat_guid="group",
            participants=["group@example.test", "ada@example.test"],
            sender="owner@example.test",
            is_group=True,
            is_from_me=True,
        ),
        message("incoming-only", chat_guid="incoming", participants=[], sender="incoming@example.test"),
    )
    file_texts("--since", "2026-11-24")
    (person,) = [subject for subject in subjects(hub).values() if subject.type == "person"]
    assert (person.title, person.scope, person.aliases) == ("Ada Jones", "shared", ("AJ",))
    original_keys = {"contact:ada", f"phone:{HANDLE}", "phone:+442079460100", "email:ada@example.test"}
    assert set(person.keys) == original_keys
    (direct_source,) = [source for source in due(hub) if f"phone:{HANDLE}" in source.keys]
    assert direct_source.scope == "shared"
    assert settle(hub, [Key(f"phone:{HANDLE}"), Key(person.uid)]).scope == "shared"
    for root in subjects(hub).values():
        if root.type == "root":
            assert filing_refusal(root, direct_source.scope) == ""

    guest.replies["contacts"] = json.dumps([direct, {**direct, "phones": ["202 555 0111"]}, group, incoming]).encode()
    assert texts.pull(hub.state, "messages-guest", now=NOW + timedelta(days=1)) == ""
    file_texts(now=NOW + timedelta(days=1))
    (updated,) = [subject for subject in subjects(hub).values() if subject.type == "person"]
    assert updated.uid == person.uid
    assert set(updated.keys) == original_keys | {"phone:+12025550111"}


def test_file_omits_shared_identity_keys_and_merges_same_name_copies(
    hub: Settings, store: sqlite3.Connection, file_texts, monkeypatch: pytest.MonkeyPatch
) -> None:
    guest = FakeGuest()
    monkeypatch.setattr(texts, "ssh", guest)
    guest.replies["after 0"] = page(0)
    guest.replies["contacts"] = json.dumps(
        [
            card("ada", first="Ada", phones=["(202) 555-0100"], emails=["ada@example.test", "work@example.test"]),
            card("cal", first="Cal", phones=["+1 202 555 0100"], emails=["cal@example.test"]),
            card("ada-copy", first="ADA", phones=[], emails=["WORK@Example.TEST", "other@example.test"]),
            card("jo", first="Jo", phones=["1 202 555 0100"], emails=[]),
        ]
    ).encode()
    assert texts.pull(hub.state, "messages-guest", now=NOW) == ""
    for handle in ("ada@example.test", "cal@example.test", "+12025550100"):
        seed(store, message(handle, chat_guid=handle, participants=[handle], sender="", is_from_me=True))
    file_texts()
    people = {subject.title: subject for subject in subjects(hub).values() if subject.type == "person"}
    assert set(people) == {"Ada Jones", "Cal Jones"}
    assert set(people["Ada Jones"].keys) == {
        "contact:ada",
        "contact:ada-copy",
        "email:ada@example.test",
        "email:work@example.test",
        "email:other@example.test",
    }
    assert set(people["Cal Jones"].keys) == {"contact:cal", "email:cal@example.test"}
    assert people["Ada Jones"].aliases == people["Cal Jones"].aliases == ()


@pytest.mark.parametrize("already_duplicated", [False, True])
def test_file_reports_card_and_handle_on_different_people_without_extending_either(
    hub: Settings,
    settings_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    already_duplicated: bool,
) -> None:
    former = add_subject(hub, "Cal Jones", "person", "shared", ("email:old@example.test",))
    keys = ("contact:ada", "email:ada@example.test")
    ada = add_subject(hub, "Ada Jones", "person", "shared", keys)
    if already_duplicated:
        keys += ("email:old@example.test",)
        add_subject(hub, "Ada Jones", "person", "shared", keys, extend_keys=True, preferred_key="contact:ada")
    guest = FakeGuest()
    monkeypatch.setattr(texts, "ssh", guest)
    guest.replies["after 0"] = page(0)
    guest.replies["contacts"] = json.dumps(
        [
            card(
                "ada",
                phones=[] if already_duplicated else ["2025550199"],
                emails=["ada@example.test", "old@example.test"],
                nickname="" if already_duplicated else "AJ",
            )
        ]
    ).encode()
    assert texts.pull(hub.state, "messages-guest", now=NOW) == ""
    capsys.readouterr()
    head = git(hub, "rev-parse", "HEAD")
    assert texts.main(["file", "--settings", str(settings_path), "--now", NOW.isoformat()]) == 1
    assert (
        capsys.readouterr().out == f"hub-texts: contact ada: key_held_elsewhere: {', '.join(sorted((ada, former)))}\n"
    )
    known = subjects(hub)
    assert known[ada].keys == keys and known[ada].aliases == ()
    assert known[former].keys == ("email:old@example.test",) and known[former].aliases == ()
    assert git(hub, "rev-parse", "HEAD") == head


def test_file_adds_the_cards_primary_name_to_a_preexisting_subject(
    hub: Settings, store: sqlite3.Connection, file_texts, monkeypatch: pytest.MonkeyPatch
) -> None:
    ada = add_subject(hub, "Ada Moore", "person", "shared", ("email:ada@example.test",))
    guest = FakeGuest()
    monkeypatch.setattr(texts, "ssh", guest)
    guest.replies["after 0"] = page(0)
    guest.replies["contacts"] = json.dumps([card("ada", nickname="AJ")]).encode()
    assert texts.pull(hub.state, "messages-guest", now=NOW) == ""
    seed(store, message("ada", participants=["ada@example.test"], sender="", is_from_me=True))
    file_texts()
    person = subjects(hub)[ada]
    assert person.title == "Ada Moore"
    assert set(person.aliases) == {"Ada Jones", "AJ"}
    assert "contact:ada" in person.keys


def test_contact_card_sync_respects_retirement_and_merge(hub: Settings, store: sqlite3.Connection) -> None:
    peer = "ada@example.test"
    handle = f"email:{peer}"
    contact = Contact("ada", "Ada", "Jones", "AJ", "", (), (peer,))
    seed(store, message("ada", participants=[peer], sender="", is_from_me=True))
    options = people_options(hub)
    assert sync_people(hub, store, [contact], options, as_of=NOW.timestamp()) == []
    (person,) = [subject for subject in subjects(hub).values() if subject.type == "person"]
    assert person.keys == ("contact:ada", handle) and person.aliases == ("AJ",)

    assert retire_identifier(hub, person.uid, "key", handle).code == "retired"
    assert retire_identifier(hub, person.uid, "alias", "aj").code == "retired"
    head = git(hub, "rev-parse", "HEAD")
    assert sync_people(hub, store, [contact], options, as_of=NOW.timestamp()) == []
    assert git(hub, "rev-parse", "HEAD") == head

    survivor = add_subject(hub, "Ada Park", "person", "shared", ("contact:survivor",))
    assert merge_people(hub, person.uid, survivor).code == "merged"
    head = git(hub, "rev-parse", "HEAD")
    assert sync_people(hub, store, [contact], options, as_of=NOW.timestamp()) == []
    assert git(hub, "rev-parse", "HEAD") == head
    people = {subject.uid: subject for subject in subjects(hub).values() if subject.type == "person"}
    assert set(people) == {person.uid, survivor}
    assert people[person.uid].status == "folded" and people[person.uid].keys == ()
    assert people[survivor].keys == ("contact:survivor", "contact:ada")
    assert people[survivor].aliases == ("Ada Jones",)
    assert people[survivor].retired == (f"key:{handle}", "alias:aj")


def test_contact_card_holds_a_name_already_used_by_an_unkeyed_person(hub: Settings, store: sqlite3.Connection) -> None:
    uid = add_subject(hub, "Ada Jones", "person", "shared", ())
    original = subjects(hub)[uid]
    before = original.path.read_bytes()
    peer = "ada@example.test"
    contact = Contact("ada", "Ada", "Jones", "", "", (), (peer,))
    seed(store, message("ada", participants=[peer], sender="", is_from_me=True))

    assert sync_people(hub, store, [contact], people_options(hub), as_of=NOW.timestamp()) == []

    people = {person.uid: person for person in subjects(hub).values() if person.type == "person"}
    assert people == {uid: original}
    assert original.path.read_bytes() == before


@pytest.mark.parametrize(
    ("first", "last", "nickname", "title", "aliases"),
    [("Ada", "Jones", "AJ", "Ada Jones", ("AJ",)), ("", "", "AJ", "AJ", ()), ("Ada", "", "", "Ada", ())],
)
def test_contact_card_with_company_uses_personal_names_only(
    hub: Settings, store: sqlite3.Connection, first: str, last: str, nickname: str, title: str, aliases: tuple[str, ...]
) -> None:
    peer = "ada@example.test"
    copies = [
        Contact("ada", "", "", "", "Other Company", (), (peer,)),
        Contact("ada", first, last, nickname, "Example Company", (), (peer,)),
    ]
    seed(store, message("ada", participants=[peer], sender="", is_from_me=True))

    assert sync_people(hub, store, copies, people_options(hub), as_of=NOW.timestamp()) == []

    (person,) = [person for person in subjects(hub).values() if person.type == "person"]
    assert (person.title, person.aliases, person.org) == (title, aliases, "")


@pytest.mark.parametrize("role", [False, True])
def test_company_only_contact_card_needs_a_personal_address(
    hub: Settings, store: sqlite3.Connection, role: bool
) -> None:
    peer = "office@example.test" if role else "ada@example.test"
    copies = [
        Contact("office", "", "", "", "Example Company", (), (peer,)),
        Contact("office", "", "", "", "Other Company", (), (peer,)),
    ]
    seed(store, message("office", participants=[peer], sender="", is_from_me=True))

    assert sync_people(hub, store, copies, people_options(hub), as_of=NOW.timestamp()) == []

    people = [person for person in subjects(hub).values() if person.type == "person"]
    if role:
        assert people == []
    else:
        (person,) = people
        assert (person.title, person.aliases, person.org) == ("Example Company", (), "")


def test_a_card_with_only_known_or_retired_identifiers_needs_no_publish_lock(
    hub: Settings, store: sqlite3.Connection
) -> None:
    peer = "ada@example.test"
    handle = f"email:{peer}"
    contact = Contact("ada", "Ada", "Jones", "AJ", "", (), (peer,))
    uid = add_subject(hub, "Ada Jones", "person", "shared", ("contact:ada", handle))
    assert retire_identifier(hub, uid, "key", handle).code == "retired"
    assert retire_identifier(hub, uid, "alias", "aj").code == "retired"
    publish_lock = hub.state / "publish.lock"
    publish_lock.unlink()
    publish_lock.mkdir()

    assert sync_people(hub, store, [contact], people_options(hub), as_of=NOW.timestamp()) == []


@pytest.mark.parametrize("code", ["refused", "write_failed"])
def test_contact_sync_reports_a_refusal_or_write_failure(hub: Settings, store: sqlite3.Connection, code: str) -> None:
    peer = "ada@example.test"
    contact = Contact("ada", "Ada", "Jones", "", "", (), (peer,))
    options = people_options(hub)
    if code == "refused":
        options = replace(options, scope="missing")
    seed(store, message("ada", participants=[peer], sender="", is_from_me=True))
    if code == "write_failed":
        lock = hub.state / "publish.lock"
        lock.unlink()
        lock.mkdir()
    head = git(hub, "rev-parse", "HEAD")
    (failure,) = sync_people(hub, store, [contact], options, as_of=NOW.timestamp())
    assert failure.card == "ada" and str(failure.error).startswith(f"{code}: ")
    assert git(hub, "rev-parse", "HEAD") == head


def test_retired_contact_key_detaches_the_card_without_duplicating_the_choir_phone(
    hub: Settings, store: sqlite3.Connection
) -> None:
    peer = "+12025550100"
    handle = f"phone:{peer}"
    card_key = "contact:ada"
    former = add_subject(hub, "Other Person", "person", "shared", (card_key, handle))
    assert retire_identifier(hub, former, "key", card_key).code == "retired"
    original = subjects(hub)[former]
    before = original.path.read_bytes()
    contact = Contact("ada", "Ada", "Jones", "AJ", "", (peer,), ())
    seed(store, message("ada", participants=[peer], sender="", is_from_me=True))
    options = people_options(hub)
    assert sync_people(hub, store, [contact], options, as_of=NOW.timestamp()) == []
    known = subjects(hub)
    assert original.path.read_bytes() == before
    (owner,) = [subject for subject in known.values() if card_key in subject.keys]
    assert owner.uid != former and owner.title == "Ada Jones"
    assert owner.keys == (card_key,) and owner.aliases == ("AJ",)
    assert [subject.uid for subject in known.values() if handle in subject.keys] == [former]
    head = git(hub, "rev-parse", "HEAD")
    assert sync_people(hub, store, [contact], options, as_of=NOW.timestamp()) == []
    assert git(hub, "rev-parse", "HEAD") == head


def test_retiring_secondary_handle_settles_card_conflict_and_allows_noop_skip(
    hub: Settings, store: sqlite3.Connection
) -> None:
    peer = "choir@example.test"
    card_key, handle = "contact:ada", f"email:{peer}"
    uid = add_subject(hub, "Ada Jones", "person", "shared", (card_key,))
    other = add_subject(hub, "Other Person", "person", "shared", (handle,))
    contact = Contact("ada", "Ada", "Jones", "AJ", "", (), (peer,))
    options = people_options(hub)
    (failure,) = sync_people(hub, store, [contact], options, as_of=NOW.timestamp())
    assert str(failure.error).startswith("key_held_elsewhere")

    assert retire_identifier(hub, uid, "key", handle).code == "retired"
    assert sync_people(hub, store, [contact], options, as_of=NOW.timestamp()) == []
    known = subjects(hub)
    assert known[uid].aliases == ("AJ",) and known[uid].keys == (card_key,)
    assert known[other].keys == (handle,)

    lock = hub.state / "publish.lock"
    lock.unlink()
    lock.mkdir()
    assert sync_people(hub, store, [contact], options, as_of=NOW.timestamp()) == []


def test_unnamed_contact_card_joins_by_phone_without_adding_phone_alias(
    hub: Settings, store: sqlite3.Connection
) -> None:
    phone = "(202) 555-0100"
    handle = "phone:+12025550100"
    uid = add_subject(hub, "Ada Jones", "person", "shared", (handle,))
    contact = Contact("ada", "", "", "", "", (phone,), ())
    seed(store, message("ada", participants=[phone], sender="", is_from_me=True))

    assert sync_people(hub, store, [contact], people_options(hub), as_of=NOW.timestamp()) == []

    person = subjects(hub)[uid]
    assert person.keys == (handle, "contact:ada")
    assert person.aliases == ()


def test_a_later_message_queues_a_version_and_the_core_marks_only_the_addition(
    hub: Settings, store, file_texts
) -> None:
    seed(store, message("original"))
    file_texts("--since", "2026-11-24")
    (first,) = due(hub)
    with closing(queue.open_db(hub)) as db:
        skip(hub, db, first, "read the first message", now=NOW)

    seed(store, message("late", DAY + timedelta(minutes=1), text="I booked us a table for dinner."))
    file_texts(now=NOW + timedelta(minutes=1))
    (latest,) = due(hub)
    assert (latest.source_id, latest.path) == (first.source_id, first.path)
    assert latest.version != first.version and latest.fingerprint != first.fingerprint
    with closing(queue.open_db(hub)) as db:
        (part,) = librarian._prompts(hub, db, latest, "{header}\n\n{text}", {}, [])
    assert part.prompt.text.split(versions.OPEN)[0].endswith("05:10 Alice: Let's meet at the station.\n")
    assert part.prompt.text.split(versions.OPEN)[1].split(versions.CLOSE)[0] == (
        "\n05:11 Alice: I booked us a table for dinner.\n"
    )


def test_name_only_replay_preserves_unread_source_then_rewrites_without_queueing(
    hub: Settings, store, file_texts
) -> None:
    row = message("original")
    seed(store, row)
    file_texts("--since", "2026-11-24")
    (first,) = due(hub)
    with store:
        store.execute(
            "UPDATE messages SET payload = ? WHERE guid = ?",
            (json.dumps({**row, "sender_name": "Alison"}), row["guid"]),
        )
    file_texts("--since", "2026-11-24")
    path = hub.root / first.path
    assert queue.file_version(path) == first.version
    assert due(hub) == [first]

    with closing(queue.open_db(hub)) as db:
        skip(hub, db, first, "read the message", now=NOW)
    file_texts("--since", "2026-11-24")
    assert due(hub) == []
    assert "Alison: Let's meet" in path.read_text()
    assert git(hub, "show", f"HEAD:{first.path}").endswith("Alison: Let's meet at the station.")


def test_first_run_starts_at_the_store_cursor_and_quiet_days_stay_due(hub: Settings, store, file_texts) -> None:
    seed(store, message("before-start"))
    file_texts()
    assert due(hub) == []
    seed(store, message("active", NOW - timedelta(minutes=2)))
    file_texts()
    assert due(hub) == []
    file_texts(now=NOW + timedelta(minutes=12))
    assert due(hub) == []
    file_texts(now=NOW + timedelta(minutes=13))
    (source,) = due(hub)
    assert source.path.endswith(".md") and "/2026/11-25/" in source.path


def test_since_backfills_each_day_once_and_keeps_the_chat_token(
    hub: Settings, settings_path: Path, store, file_texts, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(texts_file, "DAYS_PER_COMMIT", 1)
    settings_path.write_text(settings_path.read_text().replace("[layout]\n", '[layout]\nsources = "raw/"\n'))
    seed(store, message("too-old", DAY - timedelta(days=2)), message("old", DAY - timedelta(days=1)), message("new"))
    file_texts()
    assert due(hub) == []
    file_texts("--since", "2026-11-23")
    first = due(hub)
    assert [source.source_id.rsplit(":", 1)[1] for source in first] == ["2026-11-23", "2026-11-24"]
    assert all(source.path.startswith("raw/texts/") for source in first)
    assert {source.source_id.split(":")[1] for source in first} == {Path(first[0].path).stem}
    head = git(hub, "rev-parse", "HEAD")
    file_texts("--since", "2026-11-23")
    assert due(hub) == first and git(hub, "rev-parse", "HEAD") == head


def test_latest_edit_is_rendered_and_unsent_text_is_absent(hub: Settings, store, file_texts) -> None:
    edited, unsent = message("edited", text="First draft"), message("unsent", text="Withdrawn before filing")
    seed(
        store,
        edited,
        unsent,
        message(
            "reaction", DAY + timedelta(minutes=1), is_reaction=True, reaction_type="like", reacted_to_guid="unsent"
        ),
    )
    update(store, edited, DAY + timedelta(minutes=2), text="Second draft")
    update(store, edited, DAY + timedelta(minutes=4), text="Final draft")
    update(store, unsent, DAY + timedelta(minutes=3), unsent=True)
    file_texts("--since", "2026-11-24")
    (source,) = due(hub)
    content = (hub.root / source.path).read_text()
    assert versions.body(content).splitlines() == [
        "05:10 Alice: Final draft (edited)",
        "05:10 Alice: (unsent)",
        '05:11 Alice reacted like to ""',
    ]
    assert "Withdrawn" not in content
    with closing(queue.open_db(hub)) as db:
        skip(hub, db, source, "read the message", now=NOW)
    update(store, edited, DAY + timedelta(minutes=5), text="One more correction")
    file_texts(now=NOW + timedelta(minutes=1))
    (latest,) = due(hub)
    assert latest.source_id == source.source_id and latest.fingerprint != source.fingerprint
    assert "05:10 Alice: One more correction (edited)" in (hub.root / latest.path).read_text()


def test_failed_git_commit_keeps_the_day_due(hub: Settings, settings_path: Path, store, file_texts, capsys) -> None:
    seed(store, message("original"))
    hook = hub.root / ".git/hooks/pre-commit"
    hook.write_text("#!/bin/sh\nprintf 'commit refused\\n' >&2\nexit 1\n")
    hook.chmod(0o755)
    assert texts.main(["file", "--settings", str(settings_path), "--since", "2026-11-24"]) == 1
    assert capsys.readouterr() == ("hub-texts: git: commit refused\n", "")
    assert due(hub) == []
    assert git(hub, "status", "--short") == ""
    hook.unlink()
    file_texts()
    assert len(due(hub)) == 1


def add_settings(settings_path: Path, new: str) -> None:
    with settings_path.open("a") as stream:
        stream.write(new)


def history_days(hub: Settings) -> dict[tuple[date | None, str], queue.Source]:
    with closing(queue.open_db(hub, readonly=True)) as db:
        return {
            (source.history_day, source.history_group): source
            for source in queue.history_sources(db, date.min, date.max)
        }


def test_history_filing_settles_for_search_and_only_queues_days_at_the_cutoff(
    hub, settings_path, store, file_texts, capsys
) -> None:
    add_settings(settings_path, '\n[texts]\nhistory_before = "2026-11-24"\ndefault_country_code = "44"\n')
    log = model(settings_path, "reply = dict(outcome='skip', records=[], skip_reason='no lasting facts')")
    seed(
        store,
        message(
            "backfill",
            DAY - timedelta(days=1),
            sender="20 7946 0100",
            participants=["20 7946 0100", "Ada@Example.TEST"],
            text="The archive cabinet is turquoise.",
        ),
    )
    file_texts("--since", "2026-11-23")
    (old,) = history_days(hub).values()
    assert old.state == "skipped" and old.reason == queue.FILED_FOR_SEARCH
    assert old.keys == ("phone:+442079460100", "email:ada@example.test")
    assert call(settings_path, "intake") == 0 and not log.exists()
    assert call(settings_path, "health") == 0
    assert capsys.readouterr() == ("", "")
    assert call(settings_path, "index") == call(settings_path, "search", '"archive cabinet"') == 0
    assert old.path in capsys.readouterr().out

    seed(store, message("daily", sender="+44 20 7946 0100", participants=["20 7946 0100", "ada@example.test"]))
    file_texts()
    (daily,) = due(hub)
    assert daily.source_id.endswith(":2026-11-24")
    assert daily.keys == old.keys


def test_replay_creates_a_person_when_the_owners_first_direct_message_is_visible(
    hub: Settings, store: sqlite3.Connection, file_texts, monkeypatch: pytest.MonkeyPatch
) -> None:
    guest = FakeGuest()
    monkeypatch.setattr(texts, "ssh", guest)
    guest.replies["after 0"] = page(0)
    guest.replies["contacts"] = json.dumps([card("ada")]).encode()
    assert texts.pull(hub.state, "messages-guest", now=NOW) == ""
    reply_at = DAY + timedelta(hours=1)
    seed(
        store,
        message("incoming", participants=["ada@example.test"], sender="ada@example.test"),
        message("reply", reply_at, participants=["ada@example.test"], sender="", is_from_me=True),
    )
    file_texts("--since", DAY.date().isoformat(), "--now", (DAY + timedelta(minutes=30)).isoformat())
    assert not any(subject.type == "person" for subject in subjects(hub).values())
    file_texts("--now", (reply_at + timedelta(minutes=15)).isoformat())
    assert any("contact:ada" in subject.keys for subject in subjects(hub).values() if subject.type == "person")


def test_replay_respects_clock_for_messages_mutations_and_quiet_time(hub, settings_path, store, file_texts) -> None:
    original = message("old", text="Before the edit")
    seed(store, original, message("future", DAY + timedelta(hours=2), text="After the clock"))
    update(store, original, DAY + timedelta(hours=1), text="Later revision")
    clock = DAY + timedelta(minutes=10)
    file_texts("--since", "2026-11-24", "--now", clock.isoformat())
    assert not due(hub)
    file_texts("--now", (DAY + timedelta(minutes=15)).isoformat())
    (first,) = due(hub)
    source_path = hub.root / first.path
    assert "Before the edit" in source_path.read_text()
    assert "Later revision" not in source_path.read_text() and "After the clock" not in source_path.read_text()
    file_texts("--now", (DAY + timedelta(hours=1, minutes=15)).isoformat())
    assert "Later revision" in source_path.read_text() and "After the clock" not in source_path.read_text()
    file_texts("--now", (DAY + timedelta(hours=2, minutes=15)).isoformat())
    assert "After the clock" in source_path.read_text()


def test_normal_filing_includes_guest_messages_and_edits_ahead_of_the_host_clock(
    hub, settings_path, store, file_texts
) -> None:
    add_settings(settings_path, "\n[texts]\nquiet_minutes = 0\n")
    file_texts()
    guest_clock = NOW + timedelta(minutes=1)
    original = message("original", NOW - timedelta(minutes=1), text="First draft")
    seed(store, original, message("ahead", guest_clock, text="Sent on the guest clock"))
    update(store, original, guest_clock, text="Corrected on the guest clock")
    file_texts()

    (source,) = due(hub)
    content = git(hub, "show", f"HEAD:{source.path}")
    assert "Sent on the guest clock" in content
    assert "Corrected on the guest clock" in content


def test_intake_limit_gets_the_newest_day_even_after_several_filings(hub, settings_path, store, file_texts) -> None:
    log = model(settings_path, "reply = dict(outcome='skip', records=[], skip_reason='no lasting facts')")
    versions_filed = []
    for number, text in enumerate(("First report.", "Second report.", "The final report is complete."), 1):
        seed(store, message(str(number), DAY + timedelta(minutes=number), text=text))
        file_texts("--since", "2026-11-24", now=DAY + timedelta(minutes=number + 15))
        (newest,) = due(hub)
        versions_filed.append(newest)
    assert call(settings_path, "intake", "--limit", "1") == 0
    (prompt,) = prompts(log)
    assert "First report." in prompt and "The final report is complete." in prompt
    with closing(queue.open_db(hub, readonly=True)) as db:
        for old in versions_filed[:-1]:
            row = queue.get(db, old.source_id, old.version)
            assert row and row.state == "skipped" and row.reason == queue.UNREAD
        newest = versions_filed[-1]
        row = queue.get(db, newest.source_id, newest.version)
        assert row and row.reason == "no lasting facts"


HISTORY_READER = """
lines = re.findall(r'^(\\d{4}-\\d{2}-\\d{2}) \\d{2}:\\d{2} [^:\\n]+: (Permanent [^\\n]+)$', prompt, re.M)
verb = 'Repaired' if 'Consider these doubts' in prompt else 'Filed'
records = [record(date=day, quote=line, statement=f'{verb} {line}') for day, line in lines]
reply = dict(outcome='records', records=records)
"""


def configure_history(settings_path: Path, script: str = HISTORY_READER, *, part_chars: int = 150) -> Path:
    add_settings(settings_path, '\n[texts]\nhistory_before = "2026-11-25"\n')
    log = model(settings_path, script, table="history", part_chars=part_chars, model_family="history-family")
    add_settings(settings_path, 'since = "2026-11-21"\nuntil = "2026-11-24"\nworkers = 2\n')
    return log


def test_first_open_list_includes_a_conversation_filed_entirely_as_history(
    hub, settings_path, store, file_texts, capsys
) -> None:
    configure_history(settings_path)
    test_openlist.configure(settings_path)
    earlier = DAY - timedelta(days=55)
    form = "I will send the registration form."
    receipt = "I will bring the remaining seeds."
    seed(
        store, message("form", earlier, text=form, is_from_me=True), message("seed list", text=receipt, is_from_me=True)
    )
    file_texts("--since", earlier.date().isoformat())

    rows = {source.history_day: source for source in history_days(hub).values()}
    assert rows.keys() == {earlier.date(), DAY.date()}
    assert all(source.family == "texts" and source.reason == queue.FILED_FOR_SEARCH for source in rows.values())
    assert due(hub) == []

    test_openlist.reply_by_day(
        settings_path,
        test_openlist.item(
            earlier.date().isoformat(),
            form,
            due=(earlier + timedelta(days=1)).date().isoformat(),
            statement="Owner will send the registration form.",
        ),
        test_openlist.item(DAY.date().isoformat(), receipt, statement="Owner will bring the remaining seeds."),
    )
    assert call(settings_path, "open", "--now", NOW.isoformat()) == 0
    first, second = test_openlist.prompts(settings_path)
    assert form in test_openlist.new_messages(first) and receipt not in first
    assert receipt in test_openlist.new_messages(second) and form not in test_openlist.new_messages(second)
    page = test_openlist.page(hub)
    older = test_openlist.show(settings_path, capsys, NOW.isoformat(), "--view", "older")
    assert "Owner will send the registration form." in older and "Owner will bring the remaining seeds." in page
    assert f"[[{rows[earlier.date()].path}]]" in older
    assert f"[[{rows[DAY.date()].path}]]" in page


def test_history_groups_owner_conversations_cites_days_and_dry_run_keeps_work_pending(
    hub, settings_path, store, file_texts, capsys
) -> None:
    log = configure_history(settings_path)
    seed(
        store,
        message("older", DAY - timedelta(days=4), text="Permanent older item stays searchable.", is_from_me=True),
        message("one", DAY - timedelta(days=3), text="Permanent first fact is recorded.", is_from_me=True),
        message("two", DAY - timedelta(days=2), text="Permanent second fact is recorded."),
        message("three", DAY - timedelta(days=1), text="Permanent third fact is recorded."),
        message("incoming", DAY, chat_guid="other chat", text="Permanent incoming item is ignored."),
    )
    file_texts("--since", "2026-11-20")
    before = history_days(hub)
    head = git(hub, "rev-parse", "HEAD")
    assert call(settings_path, "history", "--dry-run", "--limit", "1", "--workers", "1") == 0
    assert json.loads(capsys.readouterr().out)["landed"] == 1
    assert history_days(hub) == before and git(hub, "rev-parse", "HEAD") == head
    (preview,) = prompts(log)
    assert "Permanent first fact" in preview and "Permanent second fact" in preview
    assert "Permanent third fact" not in preview

    assert call(settings_path, "history") == 0
    assert capsys.readouterr() == ("", "")
    _, *written = prompts(log)
    first, second = sorted(written, key=lambda prompt: "Permanent first fact" not in prompt)
    assert preview == first and "Permanent third fact" in second
    assert all("scope-a" in prompt and "Permanent older item" not in prompt for prompt in (first, second))
    assert all("Permanent incoming item" not in prompt for prompt in (first, second))
    assert all("people in this conversation:" not in prompt.split("\n\nSource\n")[1] for prompt in (first, second))
    rows = history_days(hub).values()
    assert {row.history_day.day for row in rows if row.state == "landed" and row.history_day} == {21, 22, 23}
    assert all(row.reason == queue.FILED_FOR_SEARCH for row in rows if row.state == "skipped")
    landed = {f"{row.source_id}@{row.version}": row for row in rows if row.state == "landed"}
    assert published_writers(hub, set(landed)) == {key: {"history-family"} for key in landed}
    for path in record_files(hub):
        (citation,) = [cite for cite in landed if cite in path.read_text()]
        assert landed[citation].history_day == date.fromisoformat(f"{path.parent.name}-{path.stem}")
    assert call(settings_path, "history") == 0
    assert prompts(log) == [preview, *written]


def test_history_repairs_a_mistyped_subject_id(hub, settings_path, store, file_texts, capsys) -> None:
    target = next(subject.uid for subject in subjects(hub).values() if subject.title == "scope-a")
    typo = target[0] + target[:-1] + ("A" if target[-1] != "A" else "B")
    configure_history(settings_path, HISTORY_READER + f"for row in records:\n    row['subject'] = {typo!r}\n")
    fact = "Permanent delivery date is agreed."
    seed(store, message("delivery", DAY, text=fact, is_from_me=True))
    file_texts("--since", DAY.date().isoformat())

    assert call(settings_path, "history") == 0
    assert capsys.readouterr().out == ""
    assert any(record.quote == fact for record in timeline(hub, target, DAY.date(), DAY.date()))


def test_history_lists_people_in_source_header_and_names_the_namesake_on_retry(
    hub, settings_path, store, file_texts
) -> None:
    other_handle = "+15550101002"
    third_handle = "+15550101003"
    first = add_subject(hub, "Alice Park", "person", "shared", (handle_key(HANDLE, "1"),))
    second = add_subject(hub, "Alice Wu", "person", "shared", (handle_key(other_handle, "1"),))
    third = add_subject(hub, "Aaron Chen", "person", "shared", (handle_key(third_handle, "1"),))
    unkeyed = add_subject(hub, "Alice Kim", "person", "shared", ())
    project = add_subject(hub, "Choir", "project", "shared", (handle_key(HANDLE, "1"),))
    quote = "Alice joined a new choir."
    other_quote = "We talked about the train."
    log = configure_history(
        settings_path,
        f"if {quote!r} in prompt:\n"
        "    title = 'Alice Park' if 'Your last reply was rejected' in prompt else 'Alice Wu'\n"
        f"    reply = dict(outcome='records', records=[record(subject=uid(title), topic=None, date='{DAY.date()}', "
        f"statement={quote!r}, quote={quote!r})])\n"
        "else:\n"
        "    reply = dict(outcome='skip', records=[], skip_reason='no lasting facts')",
    )
    seed(
        store,
        message("first", text=quote, is_from_me=True, sender="owner@example.test"),
        message(
            "second",
            chat_id=43,
            chat_guid=f"iMessage;-;{other_handle}",
            participants=[other_handle, third_handle],
            text=other_quote,
            is_from_me=True,
            sender="owner@example.test",
        ),
    )
    file_texts("--since", "2026-11-24")

    assert call(settings_path, "history") == 0
    first_prompt, retry = [prompt for prompt in prompts(log) if quote in prompt]
    (second_prompt,) = [prompt for prompt in prompts(log) if other_quote in prompt]
    shown = handles(first_prompt)
    first_people = f"{shown['Alice Park']} (Alice Park)"
    second_people = f"{shown['Aaron Chen']} (Aaron Chen), {shown['Alice Wu']} (Alice Wu)"
    first_prefix = first_prompt.split("\n\nSource\n")[0]
    assert " | in this conversation" not in first_prefix
    assert {"Alice Park", "Alice Wu", "Aaron Chen", "Alice Kim", "Choir"} <= shown.keys()
    assert not any(uid in first_prompt for uid in (first, second, third, unkeyed, project))
    assert "- One time is not a standing fact." in first_prefix
    for prompt, people in ((first_prompt, first_people), (second_prompt, second_people), (retry, first_people)):
        prefix, source = prompt.split("\n\nSource\n", 1)
        assert prefix == first_prefix
        lines = source.splitlines()
        assert lines[1].startswith("conversation: ")
        assert lines[2] == f"people in this conversation: {people}"
    assert first_people in retry.split("Your last reply was rejected")[1]
    (path,) = record_files(hub)
    assert path.parent.parent.name == first


def test_history_retries_command_failures_and_counts_bad_replies(hub, settings_path, store, file_texts, capsys) -> None:
    log = configure_history(settings_path)
    script = log.with_name("history.py")
    healthy = script.read_text()
    seed(store, message("history", text="Permanent fact has enough evidence.", is_from_me=True))
    file_texts("--since", "2026-11-24")
    (first,) = history_days(hub).values()

    script.write_text("raise SystemExit(3)\n")
    assert call(settings_path, "history") == 0
    assert "exit 3" in capsys.readouterr().out
    assert list(history_days(hub).values()) == [first]
    script.write_text("print('bad reply')\n")
    assert call(settings_path, "history") == 0
    assert "bad_reply" in capsys.readouterr().out
    (retry,) = history_days(hub).values()
    assert retry.state == "retrying" and retry.attempts == first.attempts + 1
    with closing(queue.open_db(hub, readonly=True)) as db:
        assert any(
            problem.code == "overdue" and problem.count for problem in health.check(hub, db, NOW + timedelta(days=2))
        )
    script.write_text(healthy)
    assert call(settings_path, "history") == 0
    (last,) = history_days(hub).values()
    assert last.state == "landed"


def test_health_reports_a_reopened_history_day_waiting_for_reread(hub, settings_path, store, file_texts) -> None:
    configure_history(settings_path)
    seed(store, message("history", text="Permanent fact has enough evidence.", is_from_me=True))
    file_texts("--since", "2026-11-24")
    assert call(settings_path, "history") == 0
    (source,) = history_days(hub).values()
    now = NOW + timedelta(days=2)
    with closing(queue.open_db(hub, readonly=True)) as db:
        assert health.check(hub, db, now) == []
        assert queue.reopen(hub, source.source_id, source.version, ["quote_missing"])
        assert any(problem.code == "overdue" and problem.count for problem in health.check(hub, db, now))


def test_history_reopen_replaces_the_whole_stretch_in_one_commit(hub, settings_path, store, file_texts, capsys) -> None:
    log = configure_history(settings_path, part_chars=155)
    daily_log = model(settings_path, "raise SystemExit('history must never enter intake')")
    seed(
        store,
        message("one", DAY - timedelta(days=2), text="Permanent first fact is recorded.", is_from_me=True),
        message("two", DAY - timedelta(days=1), text="Permanent second fact is recorded."),
        message("three", DAY, text="Permanent third fact is recorded."),
    )
    file_texts("--since", "2026-11-22")
    assert call(settings_path, "history") == 0
    days = {row.history_day: row for row in history_days(hub).values()}
    target = days[date(2026, 11, 23)]
    before = git(hub, "rev-parse", "HEAD")
    assert (
        call(
            settings_path,
            "reopen",
            "--source-id",
            target.source_id,
            "--version",
            target.version,
            "--reason",
            "quote_missing",
        )
        == 0
    )
    assert call(settings_path, "intake") == 0 and not daily_log.exists()
    assert due(hub) == []
    capsys.readouterr()
    assert call(settings_path, "history", "--since", "2026-11-23", "--until", "2026-11-23") == 0
    assert capsys.readouterr() == ("", "")
    assert git(hub, "rev-parse", "HEAD^") == before
    repair = prompts(log)[-1]
    assert "Permanent first fact" in repair and "Permanent second fact" in repair
    assert "Permanent third fact" not in repair and "quote_missing" in repair
    contents = "\n".join(path.read_text() for path in record_files(hub))
    assert "Repaired Permanent first fact" in contents and "Repaired Permanent second fact" in contents
    assert "Filed Permanent first fact" not in contents and "Filed Permanent second fact" not in contents
    assert "Filed Permanent third fact" in contents
    after = {row.history_day: row for row in history_days(hub).values()}
    assert all(row.state == "landed" and not row.doubts for row in after.values())
    assert after[date(2026, 11, 24)] == days[date(2026, 11, 24)]


def test_correct_rereads_one_texts_day_and_later_history_gets_the_correction(
    hub, settings_path, store, file_texts, capsys
) -> None:
    first = "Permanent first fact is recorded."
    second = "Permanent second fact is recorded."
    words = "The first decision was provisional."
    history_log = configure_history(
        settings_path,
        HISTORY_READER
        + f"\nif {words!r} in prompt:\n    reply['records'] = [r for r in records if r['quote'] != {first!r}]",
    )
    yesterday = DAY - timedelta(days=1)
    seed(store, message("first", yesterday, text=first, is_from_me=True), message("second", DAY, text=second))
    file_texts("--since", yesterday.date().isoformat())
    assert call(settings_path, "history") == 0
    day, neighbor = sorted(history_days(hub).values(), key=lambda row: row.history_day or date.min)
    target = next(line for path in record_files(hub) for line in path.read_text().splitlines() if first in line)
    untouched = next(line for path in record_files(hub) for line in path.read_text().splitlines() if second in line)
    identifier = target.split()[1]
    log = model(
        settings_path,
        f"""
if 'Records being corrected (context for placement only)' in prompt:
    reply = dict(outcome='records', records=[record(statement={words!r}, quote={words!r})])
else:
    reply = dict(outcome='skip', records=[], skip_reason='Withdraw {identifier} because the decision was provisional.')
""",
    )
    capsys.readouterr()
    assert (
        call(
            settings_path,
            "correct",
            "--source-id",
            day.source_id,
            "--version",
            day.version,
            "--reason",
            f"Corrects {identifier}: {words}",
        )
        == 0
    )
    output = json.loads(capsys.readouterr().out)
    assert output["withdrawn"] == [identifier]
    reread = prompts(log)[-1]
    assert first in reread and second not in reread and words in reread
    assert untouched in [line for path in record_files(hub) for line in path.read_text().splitlines()]
    assert queue.reopen(hub, neighbor.source_id, neighbor.version, ["quote_missing"])
    assert call(settings_path, "history") == 0
    reread = prompts(history_log)[-1]
    assert first in reread and second in reread and words in reread
    assert day.source_id in reread and identifier in reread
    lines = [line for path in record_files(hub) for line in path.read_text().splitlines()]
    assert target not in lines
    assert any(words in line and output["correction"]["source_id"] in line for line in lines)
    assert any(second in line for line in lines)

    script = history_log.with_name("history.py")
    script.write_text(
        script.read_text().replace(
            f"reply['records'] = [r for r in records if r['quote'] != {first!r}]",
            f"next(r for r in records if r['quote'] == {first!r})['statement'] = 'Filed ' + {first!r}",
        )
    )
    assert queue.reopen(hub, neighbor.source_id, neighbor.version, ["quote_missing"])
    capsys.readouterr()
    before = git(hub, "rev-parse", "HEAD")
    assert call(settings_path, "history") == 0
    assert "owner_correction_unchanged" in capsys.readouterr().out
    assert "Your last reply was rejected" in prompts(history_log)[-1]
    assert git(hub, "rev-parse", "HEAD") == before
    assert all(row.state == "attention" for row in history_days(hub).values())


def test_history_bad_citation_retries_with_reasons_then_marks_stretch_for_attention(
    hub, settings_path, store, file_texts, capsys
) -> None:
    log = configure_history(
        settings_path,
        "wrong_day = record(date='2026-11-24', quote='Permanent previous fact is correct.')\n"
        "reply = dict(outcome='records', records=[wrong_day])",
    )
    seed(
        store,
        message("yesterday", DAY - timedelta(days=1), text="Permanent previous fact is correct.", is_from_me=True),
        message("today", DAY, text="Permanent later fact differs."),
    )
    file_texts("--since", "2026-11-23")
    head = git(hub, "rev-parse", "HEAD")
    assert call(settings_path, "history") == 0
    assert "history_evidence" in capsys.readouterr().out
    first, retry = prompts(log)
    assert "use that line's calendar date" in retry and "was rejected" not in first
    assert all(row.state == "attention" and row.attempts for row in history_days(hub).values())
    assert git(hub, "rev-parse", "HEAD") == head


def test_history_keeps_an_oversized_day_standalone_and_caps_lines(hub, settings_path, store, file_texts) -> None:
    log = configure_history(settings_path, part_chars=125)
    seed(
        store,
        message("previous", DAY - timedelta(days=1), text="Permanent previous item still applies.", is_from_me=True),
        message("long", DAY, text="A long earlier message. " * 30),
        message("latest", DAY + timedelta(minutes=1), text="Permanent latest item still applies."),
    )
    file_texts("--since", "2026-11-23")
    assert call(settings_path, "history", "--workers", "1") == 0
    previous, latest = prompts(log)
    assert "Permanent previous item" in previous and "Permanent previous item" not in latest
    assert "A long earlier message" not in latest and "Permanent latest item still applies." in latest
    assert all(row.state == "landed" for row in history_days(hub).values())


def test_requeue_recovers_a_history_stretch_even_when_a_day_yielded_no_record(
    hub, settings_path, store, file_texts, capsys
) -> None:
    log = configure_history(settings_path)
    seed(
        store,
        message("context", DAY - timedelta(days=1), text="A day of context only.", is_from_me=True),
        message("record", DAY, text="Permanent fact depends on context."),
    )
    file_texts("--since", "2026-11-23")
    assert call(settings_path, "history") == 0
    rows = history_days(hub)
    (hub.state / "queue.sqlite").unlink()
    assert call(settings_path, "requeue") == 0
    recovered = history_days(hub)
    assert recovered.keys() == rows.keys()
    target = next(row for row in recovered.values() if row.history_day == DAY.date())
    assert (
        call(
            settings_path,
            "reopen",
            "--source-id",
            target.source_id,
            "--version",
            target.version,
            "--reason",
            "quote_missing",
        )
        == 0
    )
    capsys.readouterr()
    assert call(settings_path, "history", "--since", "2026-11-24", "--until", "2026-11-24") == 0
    assert "A day of context only." in prompts(log)[-1]
    assert all(row.state == "landed" for row in history_days(hub).values())


PICTURE_PNG = b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aFWQAAAAASUVORK5CYII=")

requires_sips = pytest.mark.skipif(not Path("/usr/bin/sips").is_file(), reason="picture conversion uses macOS sips")


@pytest.fixture
def picture_model(settings_path: Path) -> Path:
    folder = settings_path.parent
    command = folder / "describe.py"
    brief = folder / "brief.txt"
    brief.write_text("Mention visible details that matter to the conversation.")
    command.write_text("""import json
from pathlib import Path
import sys

folder = Path(__file__).parent
assert Path(sys.argv[1]).read_bytes().startswith(b"\\xff\\xd8")
with (folder / "prompts").open("a") as prompts:
    prompts.write(json.dumps(sys.stdin.read()) + "\\n")
answer = (folder / "answer").read_text()
if answer == "fail":
    raise SystemExit(1)
print(answer)
""")
    add_settings(
        settings_path,
        f"\n[texts]\npictures_since = {DAY.date()}\npicture_prompt = {json.dumps(str(brief))}\n"
        f"picture_command = {json.dumps([sys.executable, str(command), '{image}'])}\n",
    )
    return folder


def attachment(filename: str, **metadata: object) -> dict:
    return {"filename": f"/guest/{filename}", **metadata}


def download(hub: Settings, store: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch, *rows: dict) -> None:
    guest = FakeGuest()
    with store:
        for row in rows:
            texts.queue_attachments(store, row, texts.timestamp(row["created_at"]))
            for item in row["attachments"]:
                guest.replies[f"file {item.get('original_path') or item['filename']}"] = PICTURE_PNG
    monkeypatch.setattr(texts, "ssh", guest)
    texts.fetch_attachments(store, hub.state / "texts" / "attachments", GUEST, NOW)


def body(hub: Settings, path: str) -> str:
    return versions.body((hub.root / path).read_text())


def list_pictures(settings_path: Path, path: str | Path) -> int:
    return cli.main(["--settings", str(settings_path), "texts", "pictures", str(path)])


def test_picture_listing_replaces_controls_in_attachment_name(hub, settings_path, store, file_texts, capsys) -> None:
    name = "Choir\ttrip\x1bnear\x7fthe\x85river\u2028at\u2029noon\r\nagain.png"
    photo = message("photo", attachments=[attachment("download.png", name=name)])
    seed(store, photo)
    with store:
        texts.queue_attachments(store, photo, DAY.timestamp())
    file_texts("--since", DAY.date().isoformat())
    (source,) = due(hub)

    assert list_pictures(settings_path, source.path) == 0
    assert capsys.readouterr() == ("05:10\tChoir trip near the river at noon  again.png\tnot fetched\n", "")


@requires_sips
def test_lists_filed_picture_without_description(hub, settings_path, store, file_texts, monkeypatch, capsys) -> None:
    photo = message(
        "photo",
        text="Here is the bicycle.",
        attachments=[attachment("download.png", name="Choir trip.png", original_path="/guest/_pending/download.png")],
    )
    earlier = message("earlier", DAY - timedelta(days=1), attachments=[attachment("Choir trip.png")])
    other = message("other", chat_guid="other chat", attachments=[attachment("Choir trip.png")])
    seed(store, photo, earlier, other)
    download(hub, store, monkeypatch, photo, earlier, other)
    file_texts("--since", (DAY - timedelta(days=1)).date().isoformat())
    source = next(s for s in due(hub) if "Here is the bicycle." in body(hub, s.path))
    assert "[attachment: Choir trip.png]" in body(hub, source.path)
    assert "[picture:" not in body(hub, source.path)

    database = hub.state / "texts" / texts.DATABASE
    before = database.read_bytes(), database.stat().st_mtime_ns
    assert list_pictures(settings_path, source.path) == 0
    out, err = capsys.readouterr()
    (row,) = out.splitlines()
    time, name, path = row.split("\t")
    assert not err
    assert (time, name) == ("05:10", "Choir trip.png")
    picture = Path(path)
    assert picture.is_absolute() and picture.is_relative_to(hub.state)
    assert picture.suffix == ".jpg" and picture.read_bytes().startswith(b"\xff\xd8")
    assert (database.read_bytes(), database.stat().st_mtime_ns) == before

    assert list_pictures(settings_path, hub.root / source.path) == 0
    assert capsys.readouterr() == (out, "")


@requires_sips
def test_lists_repeated_names_and_an_unavailable_picture_in_filing_order(
    hub, settings_path, store, file_texts, monkeypatch, capsys
) -> None:
    first_picture = attachment("repeat.png")
    first = message("first", attachments=[first_picture, attachment("waiting.png")])
    later = message("later", DAY + timedelta(minutes=1), attachments=[attachment("repeat.png")])
    seed(store, later, first)
    download(hub, store, monkeypatch, later, {**first, "attachments": [first_picture]})
    with store:
        texts.queue_attachments(store, first, DAY.timestamp())
    file_texts("--since", DAY.date().isoformat())
    (source,) = due(hub)
    assert list_pictures(settings_path, source.path) == 0
    out, err = capsys.readouterr()
    assert not err
    first_row, unfetched, last_row = [line.split("\t") for line in out.splitlines()]
    assert first_row[:2] == ["05:10", "repeat.png"]
    assert unfetched == ["05:10", "waiting.png", "not fetched"]
    assert last_row[:2] == ["05:11", "repeat.png"]
    paths = [Path(row[2]) for row in (first_row, last_row)]
    assert paths[0] != paths[1]
    assert all(path.is_relative_to(hub.state) and path.read_bytes().startswith(b"\xff\xd8") for path in paths)


@pytest.mark.parametrize(
    ("case", "reason"),
    [
        ("no-attachments", ""),
        ("non-picture", ""),
        ("sticker", ""),
        ("removed", ""),
        ("unsent", ""),
        ("missing-picture", "file missing"),
        ("redirected", "path denied"),
        pytest.param("invalid-image", "conversion failed", marks=requires_sips),
    ],
)
def test_listing_without_an_available_picture(
    case, reason, hub, settings_path, store, file_texts, monkeypatch, capsys
) -> None:
    name = "clip.mov" if case == "non-picture" else "bicycle.png"
    attachments = [] if case == "no-attachments" else [attachment(name, is_sticker=case == "sticker")]
    photo = message("photo", attachments=attachments)
    seed(store, photo)
    download(hub, store, monkeypatch, photo)
    file_texts("--since", DAY.date().isoformat())
    (source,) = due(hub)
    target = hub.root / source.path
    original = hub.state / "texts" / "attachments" / "photo" / name
    if case == "missing-picture":
        original.unlink()
    elif case == "removed":
        target.write_text(target.read_text().replace(f" [attachment: {name}]", ""))
    elif case == "unsent":
        update(store, photo, DAY + timedelta(minutes=1), unsent=True)
    elif case == "redirected":
        hidden = original.with_name(".hidden.png")
        original.rename(hidden)
        original.symlink_to(hidden)
    elif case == "invalid-image":
        original.write_bytes(b"not an image")

    assert list_pictures(settings_path, target) == 0
    assert capsys.readouterr() == (f"05:10\t{name}\t{reason}\n" if reason else "", "")


@pytest.mark.parametrize(
    ("case", "reason"),
    [
        ("missing", "filed text is missing"),
        ("withheld", "filed text is withheld or redacted"),
        ("redacted", "filed text is withheld or redacted"),
        ("refused", "path denied"),
        ("hidden", "path denied"),
        ("pending", "path denied"),
    ],
)
def test_refuses_the_filed_text(case, reason, hub, settings_path, store, file_texts, monkeypatch, capsys) -> None:
    photo = message("photo", attachments=[attachment("bicycle.png")])
    seed(store, photo)
    download(hub, store, monkeypatch, photo)
    file_texts("--since", DAY.date().isoformat())
    (source,) = due(hub)
    target = hub.root / source.path
    if case == "missing":
        target.unlink()
    elif case == "withheld":
        target.write_text(target.read_text() + versions.WITHHELD_BODY)
    elif case == "redacted":
        target.write_text(target.read_text().replace("---\n", "---\nredacted: true\n", 1))
    elif case == "refused":
        add_settings(settings_path, '\n[host]\nrefused = ["SoUrCe"]\n')
    elif case in {"hidden", "pending"}:
        protected = ".hidden" if case == "hidden" else "_PeNdInG"
        settings_path.write_text(
            settings_path.read_text().replace("[layout]\n", f'[layout]\nsources = "{protected}/sources"\n')
        )
        hidden_text = hub.root / protected / source.path
        hidden_text.parent.mkdir(parents=True)
        target = target.rename(hidden_text)

    assert list_pictures(settings_path, target) == 1
    assert capsys.readouterr() == ("", f"{reason}\n")
    assert not (hub.state / "texts" / "pictures").exists()


@requires_sips
def test_picture_description_is_filed_inline_and_reused(
    hub, settings_path, store, file_texts, picture_model, monkeypatch, capsys
) -> None:
    folder = picture_model
    answer = "A red bicycle rests on the rack from @file:rack.txt."
    (folder / "answer").write_text(answer.replace("@", "\uff20"), encoding="utf-8")
    picture = message("photo", text="Like @file:rack.txt", attachments=[attachment("bicycle.png")])
    seed(store, picture)
    download(hub, store, monkeypatch, picture)

    file_texts("--since", DAY.date().isoformat())
    (rich,) = due(hub)
    assert f"[attachment: bicycle.png] [picture: {answer}]" in body(hub, rich.path)
    assert list_pictures(settings_path, rich.path) == 0
    out, err = capsys.readouterr()
    (row,) = out.splitlines()
    assert not err and Path(row.split("\t")[2]).read_bytes().startswith(b"\xff\xd8")
    prompts = (folder / "prompts").read_bytes()
    assert "Like \uff20file:rack.txt" in json.loads(prompts)

    seed(store, message("after-photo", DAY + timedelta(minutes=1), text="That is the one."))
    file_texts()
    assert f"[picture: {answer}]" in body(hub, rich.path)
    assert (folder / "prompts").read_bytes() == prompts


@requires_sips
def test_nothing_to_keep_is_remembered_and_ignored_attachments_are_never_sent(
    hub, store, file_texts, picture_model, monkeypatch
) -> None:
    folder = picture_model
    (folder / "answer").write_text("nothing to keep")
    before = DAY - timedelta(days=1)
    older = message("older", before, attachments=[attachment("older.png")])
    picture = message("photo", attachments=[attachment("empty.png")])
    ignored = message(
        "ignored",
        chat_guid="other chat",
        attachments=[
            attachment("preview.png", original_path="/guest/pluginPayloadAttachment/preview.png"),
            attachment("RenderedImage.png"),
            attachment("reaction.png", is_sticker=True),
            attachment("clip.mov"),
        ],
    )
    seed(store, older, picture, ignored)
    download(hub, store, monkeypatch, older, picture, ignored)

    file_texts("--since", before.date().isoformat())
    first = (folder / "prompts").read_bytes()
    file_texts("--since", before.date().isoformat())
    assert (folder / "prompts").read_bytes() == first
    prompts = "\n".join(json.loads(line) for line in (folder / "prompts").read_text().splitlines())
    assert "empty.png" in prompts
    for row in (older, ignored):
        for item in row["attachments"]:
            assert Path(item["filename"]).name not in prompts
    assert all("[picture:" not in body(hub, source.path) for source in due(hub))


@requires_sips
def test_picture_failure_leaves_the_day_filed_and_pending_until_exhausted(
    hub, settings_path, store, file_texts, picture_model, monkeypatch, capsys
) -> None:
    folder = picture_model
    (folder / "answer").write_text("fail")
    picture = message("photo", attachments=[attachment("bicycle.png")])
    seed(store, picture)
    download(hub, store, monkeypatch, picture)
    file_texts("--since", DAY.date().isoformat())
    (plain,) = due(hub)
    original = body(hub, plain.path)
    first = (folder / "prompts").read_bytes()
    assert "[attachment: bicycle.png]" in original and "[picture:" not in original
    assert store.execute("SELECT 1 FROM filing_pending").fetchone()

    file_texts()
    retried = (folder / "prompts").read_bytes()
    assert retried.startswith(first) and retried != first
    assert store.execute("SELECT 1 FROM filing_pending").fetchone()

    args = ["file", "--settings", str(settings_path)]
    assert texts.main(args) == 0
    output = capsys.readouterr()
    assert output.out.strip() and "\n" not in output.out.strip()
    assert output.err == ""
    exhausted = (folder / "prompts").read_bytes()
    assert exhausted.startswith(retried) and exhausted != retried
    assert store.execute("SELECT 1 FROM filing_pending").fetchone() is None
    file_texts()
    assert body(hub, plain.path) == original
    assert (folder / "prompts").read_bytes() == exhausted


@requires_sips
def test_first_picture_failure_stops_calls_until_the_next_filing_run(
    hub, store, file_texts, picture_model, monkeypatch
) -> None:
    monkeypatch.setattr(texts_file, "DAYS_PER_COMMIT", 1)
    prompts_path = picture_model / "prompts"
    answer_path = picture_model / "answer"
    answer_path.write_text("fail")
    later = NOW - timedelta(hours=1)
    first = message("first-photo", attachments=[attachment("first.png")])
    second = message("second-photo", later, attachments=[attachment("second.png")])
    seed(store, first, second)
    download(hub, store, monkeypatch, first, second)

    file_texts("--since", DAY.date().isoformat())
    (failed_prompt,) = prompts_path.read_text().splitlines()
    assert "first.png" in json.loads(failed_prompt)
    assert set(store.execute("SELECT day FROM filing_pending")) == {
        (DAY.date().isoformat(),),
        (later.date().isoformat(),),
    }
    filed = "\n".join(body(hub, source.path) for source in due(hub))
    assert "[attachment: first.png]" in filed and "[attachment: second.png]" in filed
    assert "[picture:" not in filed

    answer_path.write_text("nothing to keep")
    file_texts()
    _, first_prompt, second_prompt = map(json.loads, prompts_path.read_text().splitlines())
    assert "first.png" in first_prompt and "second.png" in second_prompt
    assert store.execute("SELECT attempts FROM picture_descriptions WHERE guid = ?", (second["guid"],)).fetchone() == (
        1,
    )
    assert store.execute("SELECT 1 FROM filing_pending").fetchone() is None


@requires_sips
def test_late_picture_uses_chat_and_people_context_without_requeueing_a_read_day(
    hub, store, file_texts, picture_model, monkeypatch
) -> None:
    folder = picture_model
    (folder / "answer").write_text("A timetable shows the evening departures.")
    member = "participant@example.test"
    add_subject(hub, "Choir contact", "person", "shared", (f"phone:{HANDLE}",), about="Sings in the choir.")
    add_subject(hub, "Another participant", "person", "shared", (f"email:{member}",), about="Collects maps.")
    add_subject(hub, "Choir member", "person", "shared", (), about="Keeps the choir tickets.")
    add_subject(hub, "Unrelated contact", "person", "shared", ("email:other@example.test",), about="Owns a bakery.")
    group = {"participants": [HANDLE, member], "is_group": True, "chat_name": "Choir trip"}
    picture = message(
        "photo",
        DAY + timedelta(minutes=5),
        attachments=[attachment("timetable.png")],
        sender_name="Sender",
        **group,
    )
    before = [message(f"before-{i}", DAY + timedelta(minutes=i), text=f"Before photo {i}", **group) for i in range(5)]
    after = [message(f"after-{i}", DAY + timedelta(minutes=6 + i), text=f"After photo {i}", **group) for i in range(3)]
    seed(store, *before, picture, *after)
    file_texts("--since", DAY.date().isoformat())
    (plain,) = due(hub)
    with closing(queue.open_db(hub)) as db:
        skip(hub, db, plain, "already read", now=NOW)

    download(hub, store, monkeypatch, picture)
    file_texts()
    assert due(hub) == []
    assert "[picture:" in body(hub, plain.path)
    prompt = json.loads((folder / "prompts").read_text().splitlines()[0])
    for value in (
        "Choir trip",
        "group",
        hub.owner.name,
        picture["sender_name"],
        "Another participant",
        "Sings in the choir.",
        "Collects maps.",
        "Keeps the choir tickets.",
        before[1]["text"],
        after[1]["text"],
    ):
        assert value in prompt, value
    for value in ("Owns a bakery.", before[0]["text"], after[-1]["text"]):
        assert value not in prompt, value
