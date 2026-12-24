from __future__ import annotations

import subprocess
import sys
from dataclasses import replace
from datetime import date
from pathlib import Path

import pytest

from hubcore.activity import write_map
from hubcore.layout import new_subject_id, participant_keys, scan_subjects, subjects
from hubcore.records import Record, parse, render
from hubcore.settings import Settings


@pytest.mark.parametrize(
    ("kind", "sensitive", "topic"),
    [
        ("decision", False, ""),
        ("learned", True, 'A "quoted" [topic] (x@0123456789abcdef)'),
    ],
)
def test_records_round_trip(kind: str, sensitive: bool, topic: str) -> None:
    record = Record(
        new_subject_id(),
        date(2026, 1, 2),
        kind,
        "A clear statement.",
        'The source says "something exact".',
        "capture",
        "0123456789abcdef",
        sensitive,
        topic,
    )
    assert parse(render(record), record.subject) == record
    assert parse("A heading or other prose.", record.subject) is None


def test_removed_correction_kind_is_not_parsed() -> None:
    record = Record(new_subject_id(), date(2026, 1, 2), "status", "Proceed.", "It was agreed", "capture", "0" * 16)
    line = render(record).replace("[status]", "[correction of r-123456789abc]")
    assert parse(line, record.subject) is None


def test_a_statement_that_looks_like_the_end_of_a_line_is_still_read_back() -> None:
    statement = 'Discussed Quote: "approved" Topic: "budget" (draft) before the vote.'
    record = Record(new_subject_id(), date(2026, 1, 2), "status", statement, "It passed", "capture", "0123456789abcdef")
    assert parse(render(record), record.subject) == record


def test_rich_headers_and_missing_ids(hub: Settings) -> None:
    uid = new_subject_id()
    folder = hub.root / hub.layout.subjects[1] / "nested"
    folder.mkdir()
    (folder / "rich.md").write_text(
        f'''---
uid: "{uid}"
title: "A rich subject"
type: "person"
scope: "shared"
status: "active"
aliases:
  - An alias
metadata: {{nested: true}}
---
Body text.
''',
        encoding="utf-8",
    )
    (folder / "no-id.md").write_text('---\ntitle: "No id"\ntype: "person"\nscope: "shared"\n---\n', encoding="utf-8")
    assert {s.uid for s in subjects(hub).values() if s.type != "root"} == {uid}
    assert subjects(hub)[uid].title == "A rich subject"
    write_map(hub)
    assert f"- {uid} | person | shared | A rich subject\n" in (hub.root / "map.md").read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("header", "addresses"),
    [
        (
            "type: calendar-event\norganizer:\n  email: HOST@example.test\n"
            "attendees:\n- email: host@example.test\n- email: 'guest@example.test'\n"
            "- email: denied@example.test\n  trusted: false\n"
            "- name: Nested\n  metadata:\n    email: nested@example.test",
            ("host@example.test", "guest@example.test"),
        ),
        (
            "type: contact-list\npeople:\n- name: First\n  email: first@example.test\n"
            "- name: Second\n  email: second@example.test\n- name: Name Only\n"
            "- name: Invalid Address\n  email: invalid@",
            ("first@example.test", "second@example.test"),
        ),
        (
            "type: meeting\nmeeting_id: example\nsource: wispr\n"
            "attendees:\n- label: One\n  emails:\n  - ONE@example.test\n  - alias@example.test\n"
            "- label: label@example.test\n  slug: no-address\n- label: Denied\n  emails:\n  - denied@example.test\n"
            "  trusted: false\nparticipants:\n- name: One\n  email: one@example.test\n"
            "- name: Two\n  email: two@example.test",
            ("one@example.test", "two@example.test", "alias@example.test"),
        ),
        (
            "type: transcript\nmeeting_id: example\nsource: krisp\nattendees:\n"
            "  - label: LABEL@example.test\n    slug: label\n    tier: exact\n    confidence: 1.0\n"
            "  - label: denied@example.test\n    trusted: false\n"
            "  - label: Guest\n    emails:\n      - guest@example.test",
            ("label@example.test", "guest@example.test"),
        ),
        (
            "type: note\nmeeting_id: example\nattendees:\n  - GUEST@example.test\n"
            "  - 'Guest <display@example.test>'\n  - Guest Name",
            ("guest@example.test",),
        ),
        (
            "type: note\nattendees:\n- label: Unrelated\n  emails:\n  - unrelated@example.test\n"
            "people:\n- name: Unrelated\n  email: unrelated@example.test",
            (),
        ),
    ],
)
def test_participant_keys_read_only_explicit_addresses(header: str, addresses: tuple[str, ...]) -> None:
    body = "participants:\n- email: body@example.test\n"
    text = f"---\n{header}\n---\n{body}".replace("\n", "\r\n")
    assert participant_keys(text) == tuple(f"email:{address}" for address in addresses)


def test_flow_aliases_keep_quoted_plain_and_commented_items(hub: Settings) -> None:
    uid = new_subject_id()
    page = hub.root / "subjects" / "names.md"
    page.write_text(
        f'---\nuid: "{uid}"\ntype: "person"\nscope: "shared"\n'
        'aliases: ["Quoted, name", # comment\n'
        "  'An ''alias''', Plain name, Name#suffix,\n"
        "] # remaining comment\n---\n",
        encoding="utf-8",
    )
    assert subjects(hub)[uid].aliases == ("Quoted, name", "An 'alias'", "Plain name", "Name")


def test_malformed_flow_aliases_do_not_stall_subject_loading(hub: Settings, settings_path: Path) -> None:
    uid = new_subject_id()
    page = hub.root / "subjects" / "names.md"
    aliases = ", ".join(["An alias" + " " * 8] * 16)
    page.write_text(
        f'---\nuid: "{uid}"\ntype: "person"\nscope: "shared"\naliases: [{aliases}\n---\n',
        encoding="utf-8",
    )
    checked = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; from hubcore.layout import subjects; from hubcore.settings import load; "
            "from pathlib import Path; assert subjects(load(Path(sys.argv[1])))[sys.argv[2]].aliases == ()",
            str(settings_path),
            uid,
        ],
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
    )
    assert checked.returncode == 0, checked.stderr


def test_map_line_carries_what_belongs_under_a_subject(hub: Settings) -> None:
    uid = new_subject_id()
    page = hub.root / "subjects" / "described.md"
    page.write_text(
        f'---\nuid: "{uid}"\ntitle: "Test environments"\ntype: "project"\nscope: "shared"\n'
        'about: "On-demand environments for one team"\n---\n',
        encoding="utf-8",
    )
    write_map(hub)
    line = f"- {uid} | project | shared | Test environments | On-demand environments for one team\n"
    assert line in (hub.root / "map.md").read_text(encoding="utf-8").splitlines(keepends=True)


def test_overlapping_subject_folders_do_not_make_a_page_ambiguous(hub: Settings) -> None:
    uid = new_subject_id()
    page = hub.root / "subjects" / "nested" / "page.md"
    page.parent.mkdir(parents=True)
    page.write_text(f'---\nuid: "{uid}"\ntype: "project"\nscope: "shared"\n---\n', encoding="utf-8")
    overlapping = replace(hub, layout=replace(hub.layout, subjects=("subjects", "subjects/nested")))
    found, repeated = scan_subjects(overlapping)
    assert uid in found and not repeated
