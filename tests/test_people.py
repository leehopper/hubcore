from __future__ import annotations

import json
from contextlib import closing
from datetime import UTC, date, datetime
from pathlib import Path

import pytest
from test_hub import call, captured, commit_path, record, run_git, snapshot

from hubcore import health, queue
from hubcore.layout import subjects, update_subject_header
from hubcore.publish import publish
from hubcore.reader import timeline
from hubcore.scope import Key, add_subject, add_subject_aliases, retire_identifier, settle
from hubcore.settings import Settings
from hubcore.topics import fold, merge_people


def test_retire_keeps_identifiers_off_until_the_next_offer_after_restore(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    stable, wrong, absent = "email:ada@example.test", "phone:+12025550100", "contact:other"
    uid = add_subject(hub, "Ada Park", "person", "shared", (stable, wrong))
    add_subject_aliases(hub, uid, ["Ada, Jr.", "AP"])
    person = subjects(hub)[uid]
    # A person page may already use a block list and carry a body with CRLF endings.
    body = b"---\r\n\r\nThe person page has no final newline."
    page = person.path.read_bytes().split(b"aliases:", 1)[0].replace(b"\n", b"\r\n")
    person.path.write_bytes(page + b'aliases:\r\n  - "Ada, Jr."\r\n  - AP\r\n' + body)
    commit_path(hub, person.path)

    head = run_git(hub, "rev-parse", "HEAD")
    assert call(settings_path, "subject", "retire", uid, "--key", wrong) == 0
    assert capsys.readouterr().out == '{"code": "retired"}\n'
    assert run_git(hub, "rev-parse", "HEAD^") == head
    assert retire_identifier(hub, uid, "key", absent).code == "retired"
    assert call(settings_path, "subject", "retire", uid, "--alias", "  ADA, Jr.  ") == 0
    assert capsys.readouterr().out == '{"code": "retired"}\n'

    head = run_git(hub, "rev-parse", "HEAD")
    assert retire_identifier(hub, uid, "alias", "ada, jr.").code == "retired"
    assert add_subject(hub, "Ada Park", "person", "shared", (stable, wrong, absent), extend_keys=True) == uid
    assert add_subject_aliases(hub, uid, ["ada, jr."]) == uid
    assert run_git(hub, "rev-parse", "HEAD") == head
    assert person.path.read_bytes().endswith(body)
    assert call(settings_path, "subjects", "--type", "person") == 0
    (listed,) = json.loads(capsys.readouterr().out)["subjects"]
    assert listed["keys"] == [stable]
    assert listed["aliases"] == ["AP"]
    assert listed["retired"] == [f"key:{wrong}", f"key:{absent}", "alias:ADA, Jr."]

    for flag, value in (("--key", wrong), ("--alias", "ada, JR.")):
        assert call(settings_path, "subject", "retire", uid, flag, value, "--restore") == 0
        assert capsys.readouterr().out == '{"code": "restored"}\n'
    restored = subjects(hub)[uid]
    assert (restored.keys, restored.aliases, restored.retired) == ((stable,), ("AP",), (f"key:{absent}",))
    assert add_subject(hub, "Ada Park", "person", "shared", (stable, wrong), extend_keys=True) == uid
    add_subject_aliases(hub, uid, ["Ada, Jr."])
    updated = subjects(hub)[uid]
    assert updated.keys == (stable, wrong) and updated.aliases == ("AP", "Ada, Jr.")


def test_a_retired_key_can_make_another_person(hub: Settings) -> None:
    key = "email:cal@example.test"
    first = add_subject(hub, "Ada Park", "person", "shared", (key,))
    assert retire_identifier(hub, first, "key", key).code == "retired"
    second = add_subject(hub, "Cal Park", "person", "shared", (key,), extend_keys=True)
    assert second != first
    assert add_subject(hub, "Cal Park", "person", "shared", (key,)) == second
    known = subjects(hub)
    assert known[first].keys == () and known[first].retired == (f"key:{key}",)
    assert known[second].keys == (key,)


def test_retired_email_is_removed_and_stays_off_until_restored_regardless_of_case(hub: Settings) -> None:
    stable, email = "contact:ada", "email:ada@example.test"
    mixed = "email:Ada@Example.test"
    uid = add_subject(hub, "Ada Park", "person", "shared", (stable, email))

    assert retire_identifier(hub, uid, "key", mixed).code == "retired"
    assert subjects(hub)[uid].keys == (stable,)
    head = run_git(hub, "rev-parse", "HEAD")
    for offered in (email, mixed, "email:ADA@EXAMPLE.TEST"):
        assert add_subject(hub, "Ada Park", "person", "shared", (stable, offered), extend_keys=True) == uid
    assert subjects(hub)[uid].keys == (stable,)
    assert run_git(hub, "rev-parse", "HEAD") == head

    assert retire_identifier(hub, uid, "key", "email:ADA@EXAMPLE.TEST", restore=True).code == "restored"
    assert subjects(hub)[uid].retired == ()
    assert add_subject(hub, "Ada Park", "person", "shared", (stable, email), extend_keys=True) == uid
    assert subjects(hub)[uid].keys == (stable, email)

    assert retire_identifier(hub, uid, "key", mixed).code == "retired"
    other = add_subject(hub, "Ada Jones", "person", "shared", (stable, email), extend_keys=True, preferred_key=email)
    assert other != uid and subjects(hub)[other].keys == (stable, email)


def test_cli_refuses_retiring_an_identifier_from_a_project(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    uid = add_subject(hub, "A project", "project", "shared", ("slug:project",))
    head = run_git(hub, "rev-parse", "HEAD")
    assert call(settings_path, "subject", "retire", uid, "--key", "slug:project") == 1
    assert capsys.readouterr().out == '{"code": "unknown_subject"}\n'
    assert subjects(hub)[uid].keys == ("slug:project",)
    assert run_git(hub, "rev-parse", "HEAD") == head


def test_identifier_commands_refuse_a_folded_person_and_name_the_survivor(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    key = "contact:donor"
    donor = add_subject(hub, "Ada Jones", "person", "shared", (key,))
    target = add_subject(hub, "Ada Park", "person", "shared", ())
    assert merge_people(hub, donor, target).code == "merged"
    before, head = snapshot(hub), run_git(hub, "rev-parse", "HEAD")

    for command in (("retire", donor, "--key", key), ("aliases", donor, "--alias", "AJ")):
        assert call(settings_path, "subject", *command) == 1
        assert json.loads(capsys.readouterr().out) == {"code": "folded_subject", "into": target}
    assert snapshot(hub) == before and run_git(hub, "rev-parse", "HEAD") == head


@pytest.mark.parametrize(("flag", "value"), [("--key", ""), ("--alias", ""), ("--alias", "   ")])
def test_retire_refuses_empty_identifiers(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str], flag: str, value: str
) -> None:
    uid = add_subject(hub, "Ada Park", "person", "shared", ())
    head = run_git(hub, "rev-parse", "HEAD")
    assert call(settings_path, "subject", "retire", uid, flag, value) == 1
    assert json.loads(capsys.readouterr().out) == {"code": "bad_identifier"}
    assert subjects(hub)[uid].retired == ()
    assert run_git(hub, "rev-parse", "HEAD") == head


def test_retire_refuses_the_person_title_and_can_restore_an_old_entry(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    uid = add_subject(hub, "Ada Park", "person", "shared", ())
    head = run_git(hub, "rev-parse", "HEAD")
    assert call(settings_path, "subject", "retire", uid, "--alias", "ADA park") == 1
    assert json.loads(capsys.readouterr().out) == {"code": "alias_is_title"}
    assert subjects(hub)[uid].retired == ()
    assert run_git(hub, "rev-parse", "HEAD") == head

    page = subjects(hub)[uid].path
    page.write_bytes(page.read_bytes().removesuffix(b"---\n") + b'retired: ["alias:Ada Park"]\n---\n')
    commit_path(hub, page)
    assert call(settings_path, "subject", "retire", uid, "--alias", "ADA park", "--restore") == 0
    assert json.loads(capsys.readouterr().out) == {"code": "restored"}
    assert subjects(hub)[uid].retired == ()


def test_retiring_an_alias_preserves_a_keys_line_with_an_empty_value(hub: Settings) -> None:
    uid = add_subject(hub, "Ada Park", "person", "shared", ())
    add_subject_aliases(hub, uid, ["AJ"])
    page = subjects(hub)[uid].path
    keys = b'keys: ""\n'
    page.write_bytes(page.read_bytes().removesuffix(b"---\n") + keys + b"---\n")
    commit_path(hub, page)
    assert retire_identifier(hub, uid, "alias", "AJ").code == "retired"
    assert keys in page.read_bytes() and subjects(hub)[uid].aliases == ()


def test_recheck_reopens_records_that_used_a_retired_alias(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    uid = add_subject(hub, "Ada Park", "person", "shared", ())
    add_subject_aliases(hub, uid, ["Bean"])
    source = captured(hub, "Bean agreed to proceed.")
    line = record(uid, source, quote="Bean agreed to proceed", statement="Bean will proceed.")
    with closing(queue.open_db(hub)) as db:
        assert publish(hub, db, source, [line]).code == "landed"
    assert retire_identifier(hub, uid, "alias", "BEAN").code == "retired"
    assert call(settings_path, "subject", "aliases", uid, "--alias", "Bean") == 0
    assert capsys.readouterr().out == f"{uid}\n"
    assert call(settings_path, "recheck") == 0
    assert json.loads(capsys.readouterr().out)["reopened"] == {
        f"{source.source_id}@{source.version}": ["person_not_named"]
    }


def test_merge_combines_identifiers_and_timelines_and_repoints_earlier_folds(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    first = add_subject(hub, "Ada Moore", "person", "shared", ("contact:first",))
    donor = add_subject(hub, "Ada Jones", "person", "shared", ("contact:donor", "phone:+12025550100"))
    target = add_subject(hub, "Ada Park", "person", "shared", ("contact:target",))
    add_subject_aliases(hub, donor, ["AJ", "Ada J."])
    add_subject_aliases(hub, target, ["AP", "aj"])
    assert retire_identifier(hub, donor, "key", "contact:target").code == "retired"
    assert retire_identifier(hub, donor, "key", "contact:wrong").code == "retired"
    assert retire_identifier(hub, target, "key", "phone:+12025550100").code == "retired"
    assert retire_identifier(hub, target, "alias", "ADA J.").code == "retired"
    filed = []
    for uid, title in ((first, "Ada Moore"), (donor, "Ada Jones"), (target, "Ada Park")):
        source = captured(hub, f"{title} agreed to proceed.")
        line = record(uid, source, quote=f"{title} agreed to proceed.", statement=f"{title} will proceed.")
        with closing(queue.open_db(hub)) as db:
            assert publish(hub, db, source, [line]).code == "landed"
        filed.append(line)

    assert merge_people(hub, first, donor).code == "merged"
    donor_page = subjects(hub)[donor].path
    body = b"\r\nThe donor page stays in place.\r\n"
    donor_page.write_bytes(donor_page.read_bytes() + body)
    commit_path(hub, donor_page)
    records = {path: data for path, data in snapshot(hub).items() if path.startswith("records/")}
    head = run_git(hub, "rev-parse", "HEAD")

    assert call(settings_path, "subject", "merge", donor, "--into", target) == 0
    assert capsys.readouterr().out == '{"code": "merged"}\n'
    assert run_git(hub, "rev-parse", "HEAD^") == head
    known = subjects(hub)
    survivor = known[target]
    assert survivor.keys == ("contact:target", "contact:donor", "contact:first")
    assert survivor.aliases == ("AP", "aj", "Ada Moore", "Ada Jones")
    assert survivor.retired == ("key:phone:+12025550100", "alias:ADA J.", "key:contact:wrong")
    assert all(
        (known[uid].status, known[uid].into, known[uid].keys) == ("folded", target, ()) for uid in (first, donor)
    )
    assert donor_page.read_bytes().endswith(body)
    assert records == {path: data for path, data in snapshot(hub).items() if path.startswith("records/")}
    assert set(timeline(hub, target, date.min, date.max)) == set(filed)
    assert "map.md" in run_git(hub, "diff-tree", "--no-commit-id", "--name-only", "-r", "HEAD").splitlines()
    subject_map = (hub.root / "map.md").read_text()
    assert target in subject_map and first not in subject_map and donor not in subject_map
    assert add_subject(hub, "Ada Jones", "person", "shared", ("contact:donor",), extend_keys=True) == target
    assert run_git(hub, "rev-parse", "HEAD^") == head


def test_merge_preserves_a_block_alias_list_at_the_start_of_the_folded_header(hub: Settings) -> None:
    donor = add_subject(hub, "Ada Jones", "person", "shared", ())
    target = add_subject(hub, "Ada Park", "person", "shared", ())
    page = subjects(hub)[donor].path
    old_header = b'---\naliases:\n  - "Ada J."\n  - AJ\n'
    page.write_bytes(old_header + page.read_bytes().removeprefix(b"---\n"))
    commit_path(hub, page)

    assert merge_people(hub, donor, target).code == "merged"
    known = subjects(hub)
    assert known[donor].status == "folded" and known[donor].into == target
    assert known[donor].aliases == ("Ada J.", "AJ")
    assert known[target].aliases == ("Ada J.", "AJ", "Ada Jones")


def test_merge_keeps_the_survivors_email_retirement_decisions_regardless_of_case(hub: Settings) -> None:
    held, blocked = "email:held@example.test", "email:blocked@example.test"
    donor = add_subject(hub, "Ada Jones", "person", "shared", (blocked,))
    target = add_subject(hub, "Ada Park", "person", "shared", (held,))
    assert retire_identifier(hub, donor, "key", "email:Held@Example.test").code == "retired"
    assert retire_identifier(hub, target, "key", "email:Blocked@Example.test").code == "retired"

    assert merge_people(hub, donor, target).code == "merged"
    survivor = subjects(hub)[target]
    assert survivor.keys == (held,)
    assert survivor.retired == ("key:email:Blocked@Example.test",)


@pytest.mark.parametrize("title", ["ada@example.test", "+1 (202) 555-0100"])
def test_merge_does_not_turn_a_handle_title_into_a_person_alias(hub: Settings, title: str) -> None:
    donor = add_subject(hub, title, "person", "shared", ())
    target = add_subject(hub, "Ada Park", "person", "shared", ())
    add_subject_aliases(hub, donor, ["Ada Jones"])
    assert merge_people(hub, donor, target).code == "merged"
    assert subjects(hub)[target].aliases == ("Ada Jones",)


def test_merge_refuses_different_orchard_scopes_even_without_records(hub: Settings) -> None:
    donor = add_subject(hub, "Ada Jones", "person", "scope-a", ("contact:donor",))
    target = add_subject(hub, "Ada Park", "person", "scope-b", ())
    before, head = snapshot(hub), run_git(hub, "rev-parse", "HEAD")
    assert merge_people(hub, donor, target).code == "scope_mismatch"
    assert snapshot(hub) == before and run_git(hub, "rev-parse", "HEAD") == head

    shared = add_subject(hub, "Ada Moore", "person", "shared", ())
    assert merge_people(hub, donor, shared).code == "merged"
    before, head = snapshot(hub), run_git(hub, "rev-parse", "HEAD")
    assert merge_people(hub, shared, target).code == "scope_mismatch"
    assert merge_people(hub, target, shared).code == "scope_mismatch"
    assert snapshot(hub) == before and run_git(hub, "rev-parse", "HEAD") == head


def test_merge_allows_an_orchard_person_to_move_between_shared_survivors(hub: Settings) -> None:
    donor = add_subject(hub, "Ada Jones", "person", "scope-a", ("contact:donor",))
    shared = add_subject(hub, "Ada Moore", "person", "shared", ())
    target = add_subject(hub, "Ada Park", "person", "shared", ())

    assert merge_people(hub, donor, shared).code == "merged"
    assert merge_people(hub, shared, target).code == "merged"
    known = subjects(hub)
    assert known[donor].into == known[shared].into == target
    assert known[target].keys == ("contact:donor",)


def test_health_reports_keys_shared_by_active_people_without_showing_the_keys(hub: Settings) -> None:
    first = add_subject(hub, "Ada Jones", "person", "shared", ("email:Shared@Example.test",))
    second = add_subject(hub, "Ada Park", "person", "shared", ("email:shared@example.test",))
    holders = "+".join(sorted((first, second)))

    with closing(queue.open_db(hub)) as db:
        (problem,) = health.check(hub, db, datetime.now(UTC))
    assert problem == health.Problem("shared_key", hub.name, 1, (holders,))
    assert health.render(problem) == (
        f"hub {hub.name}: 1 key is on more than one person ({holders}); merge the people or retire the key"
    )


def test_health_ignores_keys_held_by_folded_people(hub: Settings) -> None:
    key = "email:shared@example.test"
    donor = add_subject(hub, "Ada Jones", "person", "shared", (key,))
    target = add_subject(hub, "Ada Park", "person", "shared", ())
    assert merge_people(hub, donor, target).code == "merged"
    folded = subjects(hub)[donor]
    folded.path.write_bytes(update_subject_header(folded, keys=(key,)))
    commit_path(hub, folded.path)

    with closing(queue.open_db(hub)) as db:
        assert health.check(hub, db, datetime.now(UTC)) == []


def test_timeline_cli_follows_a_merged_id_and_title(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    donor = add_subject(hub, "Ada Jones", "person", "shared", ())
    target = add_subject(hub, "Ada Park", "person", "shared", ())
    for uid, title in ((donor, "Ada Jones"), (target, "Ada Park")):
        source = captured(hub, f"{title} agreed to proceed.")
        line = record(uid, source, quote=f"{title} agreed to proceed", statement=f"{title} will proceed.")
        with closing(queue.open_db(hub)) as db:
            assert publish(hub, db, source, [line]).code == "landed"
    assert merge_people(hub, donor, target).code == "merged"
    for name in (donor.lower(), "ada jones", target):
        assert call(settings_path, "timeline", name, "--since", "2026-01-01", "--until", "2026-01-03") == 0
        assert {row["subject"] for row in json.loads(capsys.readouterr().out)["records"]} == {donor, target}
    assert {line.subject for line in timeline(hub, donor, date.min, date.max)} == {donor}


def test_merge_refusals_use_the_fold_scope_rule_and_require_two_active_people(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    donor = add_subject(hub, "Ada Park", "person", "scope-a", ())
    shared = add_subject(hub, "Ada Jones", "person", "shared", ())
    wrong_scope = add_subject(hub, "Ada Moore", "person", "scope-b", ())
    project = add_subject(hub, "A project", "project", "shared", ())
    source = captured(hub, "Ada Park agreed to proceed.", scope="scope-a")
    line = record(donor, source, quote="Ada Park agreed to proceed.", statement="Ada Park will proceed.")
    with closing(queue.open_db(hub)) as db:
        assert publish(hub, db, source, [line]).code == "landed"
    assert merge_people(hub, donor, wrong_scope).code == "scope_mismatch"
    assert fold(hub, donor, project).code == "unknown_subject"
    assert fold(hub, project, donor).code == "unknown_target"
    assert merge_people(hub, donor, shared).code == "merged"
    head = run_git(hub, "rev-parse", "HEAD")
    before = snapshot(hub)
    for first, into, code in (
        (shared, wrong_scope, "scope_mismatch"),
        (shared, shared, "unknown_target"),
        (project, shared, "unknown_subject"),
        (shared, project, "unknown_target"),
    ):
        assert call(settings_path, "subject", "merge", first, "--into", into) == 1
        assert capsys.readouterr().out == json.dumps({"code": code}) + "\n"
    assert snapshot(hub) == before and run_git(hub, "rev-parse", "HEAD") == head


def test_merge_refusals_distinguish_folded_source_and_target(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    folded = add_subject(hub, "Ada Jones", "person", "shared", ())
    survivor = add_subject(hub, "Ada Park", "person", "shared", ())
    other = add_subject(hub, "Cal Park", "person", "shared", ())
    assert merge_people(hub, folded, survivor).code == "merged"
    head = run_git(hub, "rev-parse", "HEAD")
    for source, target, code in ((folded, other, "folded_subject"), (other, folded, "folded_target")):
        assert call(settings_path, "subject", "merge", source, "--into", target) == 1
        assert json.loads(capsys.readouterr().out) == {"code": code, "into": survivor}
    assert run_git(hub, "rev-parse", "HEAD") == head


def test_failed_subject_writes_report_git_stderr_and_restore_pages_map_and_staged_content(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    donor = add_subject(hub, "Ada Jones", "person", "shared", ("contact:donor",))
    target = add_subject(hub, "Ada Park", "person", "shared", ("contact:target",))
    page = subjects(hub)[target].path
    page.write_bytes(page.read_bytes() + b"A staged note.\n")
    run_git(hub, "add", "--", str(page.relative_to(hub.root)))
    hook = hub.root / ".git" / "hooks" / "pre-commit"
    hook.write_text("#!/bin/sh\nprintf 'subject write refused by hook\\n' >&2\nexit 1\n", encoding="utf-8")
    hook.chmod(0o755)
    before, head, staged = snapshot(hub), run_git(hub, "rev-parse", "HEAD"), run_git(hub, "diff", "--cached")
    for command in (
        ("merge", donor, "--into", target),
        ("retire", target, "--key", "contact:target"),
        ("org", target, "example"),
    ):
        assert call(settings_path, "subject", *command) == 1
        assert json.loads(capsys.readouterr().out) == {
            "code": "write_failed",
            "detail": "subject write refused by hook",
        }
        assert snapshot(hub) == before and run_git(hub, "rev-parse", "HEAD") == head
        assert run_git(hub, "diff", "--cached") == staged


def test_add_subject_resolves_keys_on_a_folded_subject_to_its_target(hub: Settings) -> None:
    key = "slug:project"
    donor = add_subject(hub, "First project", "project", "shared", (key,))
    target = add_subject(hub, "Other work", "project", "shared", ())
    assert fold(hub, donor, target).code == "folded"
    head = run_git(hub, "rev-parse", "HEAD")
    assert add_subject(hub, "New project", "project", "shared", (key,)) == target
    assert run_git(hub, "rev-parse", "HEAD") == head
    active = add_subject(hub, "Active project", "project", "shared", ("slug:active",))
    assert add_subject(hub, "New project", "project", "shared", (key, "slug:active")) == active


def test_scope_settles_an_old_person_id_using_its_survivor(hub: Settings) -> None:
    donor = add_subject(hub, "Ada Jones", "person", "shared", ())
    target = add_subject(hub, "Ada Park", "person", "scope-a", ())
    assert settle(hub, [Key(donor)]).scope == "shared"
    assert merge_people(hub, donor, target).code == "merged"
    assert settle(hub, [Key(donor)]).scope == "scope-a"
