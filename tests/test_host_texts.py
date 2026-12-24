from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import BinaryIO

import pytest

from hubhost import texts

NOW = datetime(2026, 11, 23, 12, tzinfo=UTC)
GUEST = "messages-guest"
AFTER_EMPTY = {"messages": [], "next_rowid": 0, "has_more": False}
HUB_TEXTS = Path(sys.executable).with_name("hub-texts")


def message(rowid: int, created: datetime = NOW, **fields: object) -> dict:
    return {"id": rowid, "guid": f"guid-{rowid}", "chat_id": 42, "created_at": created.isoformat(),
            "text": f"message {rowid}", "attachments": [], **fields}  # fmt: skip


def page(next_rowid: int, *messages: dict, more: bool = False) -> dict:
    return {"messages": list(messages), "next_rowid": next_rowid, "has_more": more}


class FakeGuest:
    def __init__(self) -> None:
        self.calls: list[str] = []
        self.replies: dict[str, dict | bytes | texts.GuestError | OSError] = {"contacts": b"[]\n"}

    def __call__(self, guest: str, request: str, *, output: BinaryIO | None = None) -> bytes:
        assert guest == GUEST
        self.calls.append(request)
        reply = self.replies.get(request)
        if reply is None and request.startswith("history "):
            reply = {"messages": []}
        if isinstance(reply, (texts.GuestError, OSError)):
            raise reply
        if isinstance(reply, dict):
            return json.dumps({"jsonrpc": "2.0", "id": 1, "result": reply}).encode() + b"\n"
        assert reply is not None, f"unexpected request {request}"
        if output is not None:
            output.write(reply)
            return b""
        return reply


@pytest.fixture
def guest(monkeypatch: pytest.MonkeyPatch) -> FakeGuest:
    fake = FakeGuest()
    monkeypatch.setattr(texts, "ssh", fake)
    return fake


def shown(state: Path, since: datetime = NOW - timedelta(days=1)) -> list[dict]:
    return [json.loads(line) for line in texts.show(state, since.timestamp())]


def test_pages_commit_the_physical_cursor_and_keep_reactions(tmp_path: Path, guest: FakeGuest) -> None:
    first = message(1, NOW - timedelta(minutes=5))
    reaction = message(2, is_reaction=True, reacted_to_guid=first["guid"])
    third = message(6)
    guest.replies.update(
        {
            "after 0": page(2, first, reaction, more=True),
            "after 2": page(5, more=True),  # The guest consumed suppressed preview rows.
            "after 5": page(6, third, message(1, type="edited", text="not a new row")),
            "after 6": page(6),
        }
    )
    assert texts.pull(tmp_path, GUEST, now=NOW) == ""
    assert guest.calls == ["after 0", "after 2", "after 5", "history 42 2026-11-21T12:00:00Z", "contacts"]
    assert shown(tmp_path) == [first, reaction, third]
    assert texts.pull(tmp_path, GUEST, now=NOW + timedelta(minutes=1)) == ""
    assert guest.calls[-1] == "after 6"
    assert shown(tmp_path) == [first, reaction, third]


def test_failed_next_page_resumes_after_the_commit_and_ignores_replay(tmp_path: Path, guest: FakeGuest) -> None:
    first, second = message(1), message(2)
    guest.replies.update({"after 0": page(1, first, more=True), "after 1": texts.GuestError("offline")})
    assert texts.pull(tmp_path, GUEST, now=NOW) == ""
    assert shown(tmp_path) == [first]
    guest.replies["after 1"] = page(2, first, second)
    assert texts.pull(tmp_path, GUEST, now=NOW + timedelta(minutes=1)) == ""
    assert [call for call in guest.calls if call.startswith("after")] == ["after 0", "after 1", "after 1"]
    assert shown(tmp_path) == [first, second]


def test_sweep_keeps_each_edit_or_unsend_state_once_without_moving_cursor(tmp_path: Path, guest: FakeGuest) -> None:
    old = message(1, NOW - timedelta(days=3), chat_id=41)
    first = message(2, NOW - timedelta(minutes=5))
    edited = {**first, "edited_at": NOW.isoformat(), "text": "corrected"}
    unsent = {**edited, "unsent_at": (NOW + timedelta(minutes=50)).isoformat(), "text": ""}
    guest.replies.update(
        {
            "after 0": page(2, old, first),
            "after 2": page(2),
            "history 42 2026-11-21T12:00:00Z": {"messages": [edited]},
            "history 42 2026-11-21T13:00:00Z": {"messages": [edited, unsent]},
            "history 42 2026-11-21T14:00:00Z": {"messages": [unsent]},
        }
    )
    for minutes in (0, 59, 60, 120):
        assert texts.pull(tmp_path, GUEST, now=NOW + timedelta(minutes=minutes)) == ""
    assert [call for call in guest.calls if call != "contacts"] == [
        "after 0", "history 42 2026-11-21T12:00:00Z", "after 2", "after 2", "history 42 2026-11-21T13:00:00Z",
        "after 2", "history 42 2026-11-21T14:00:00Z",
    ]  # fmt: skip
    assert shown(tmp_path) == [first, {**edited, "type": "edited"}, {**unsent, "type": "unsent"}]
    assert shown(tmp_path, NOW) == [{**edited, "type": "edited"}, {**unsent, "type": "unsent"}]


def test_sweep_skips_a_message_that_has_no_chat(tmp_path: Path, guest: FakeGuest) -> None:
    orphan, first = message(1, chat_id=0), message(2)
    guest.replies.update(
        {
            "after 0": page(2, orphan, first),
            "history 0 2026-11-21T12:00:00Z": texts.GuestError("imsg error -32602: Invalid params"),
        }
    )
    assert texts.pull(tmp_path, GUEST, now=NOW) == ""
    assert [call for call in guest.calls if call.startswith("history")] == ["history 42 2026-11-21T12:00:00Z"]
    assert shown(tmp_path) == [orphan, first]


def test_a_missing_attachment_is_retried_then_written_once(tmp_path: Path, guest: FakeGuest) -> None:
    filename = "Picture 👩\u200d💻.jpg"
    remote = f"/guest/Library/Messages/Attachments/a/{filename}"
    first = message(1, attachments=[{"original_path": remote, "filename": remote, "missing": True}])
    request = f"file {remote}"
    guest.replies.update({"after 0": page(1, first), "after 1": page(1), request: texts.FileRefused("missing")})
    target = tmp_path / "texts" / "attachments" / first["guid"] / filename
    assert texts.pull(tmp_path, GUEST, now=NOW) == ""
    assert not target.exists()
    guest.replies[request] = b"\xff\x00photo\r\n"
    assert texts.pull(tmp_path, GUEST, now=NOW + timedelta(minutes=1)) == ""
    assert target.read_bytes() == b"\xff\x00photo\r\n"
    assert texts.pull(tmp_path, GUEST, now=NOW + timedelta(minutes=2)) == ""
    assert guest.calls.count(request) == 2


def test_missing_attachment_expires_a_week_after_creation(tmp_path: Path, guest: FakeGuest) -> None:
    remote = "~/Library/Messages/Attachments/old.jpg"
    first = message(1, NOW - timedelta(days=7) + timedelta(minutes=1), attachments=[{"filename": remote}])
    request = f"file {remote}"
    guest.replies.update({"after 0": page(1, first), "after 1": page(1), request: texts.FileRefused("missing")})
    assert texts.pull(tmp_path, GUEST, now=NOW) == ""
    assert texts.pull(tmp_path, GUEST, now=NOW + timedelta(minutes=1)) == ""
    assert guest.calls.count(request) == 1


@pytest.mark.parametrize("failure", [texts.GuestError("SSH timed out"), OSError("disk full")])
def test_attachment_failure_does_not_block_other_downloads_or_the_edit_sweep(
    tmp_path: Path, guest: FakeGuest, failure: texts.GuestError | OSError
) -> None:
    failed = "/guest/Attachments/first.mov"
    available = "/guest/Attachments/second.jpg"
    first = message(1, attachments=[{"original_path": failed}, {"original_path": available}])
    edit = {**first, "edited_at": NOW.isoformat(), "text": "edited"}
    guest.replies.update(
        {
            "after 0": page(1, first),
            "after 1": page(1),
            f"file {failed}": failure,
            f"file {available}": b"photo",
            "history 42 2026-11-21T12:00:00Z": {"messages": [edit]},
        }
    )
    assert texts.pull(tmp_path, GUEST, now=NOW) == ""
    folder = tmp_path / "texts" / "attachments" / first["guid"]
    assert (folder / "second.jpg").read_bytes() == b"photo"
    assert shown(tmp_path) == [first, {**edit, "type": "edited"}]
    assert texts.pull(tmp_path, GUEST, now=NOW + timedelta(minutes=1)) == ""
    assert texts.pull(tmp_path, GUEST, now=NOW + timedelta(days=7)) == ""
    assert guest.calls.count(f"file {failed}") == 2
    assert guest.calls.count(f"file {available}") == 1


def test_attachment_names_fit_the_utf8_limit_including_collision_suffix(tmp_path: Path, guest: FakeGuest) -> None:
    filename = "界" * 70 + ".jpg"
    paths = (f"/guest/Attachments/a/{filename}", f"/guest/Attachments/b/{filename}")
    first = message(1, attachments=[{"original_path": path} for path in paths])
    guest.replies.update({"after 0": page(1, first), f"file {paths[0]}": b"first", f"file {paths[1]}": b"second"})
    assert texts.pull(tmp_path, GUEST, now=NOW) == ""
    folder = tmp_path / "texts" / "attachments" / first["guid"]
    files = {file.name: file.read_bytes() for file in folder.iterdir()}
    assert files == {"界" * 65 + ".jpg": b"first", "界" * 64 + " (2).jpg": b"second"}
    assert all(len(name.encode("utf-8")) <= 200 for name in files)


def test_attachment_paths_with_control_characters_never_reach_ssh(tmp_path: Path, guest: FakeGuest) -> None:
    unsafe = [f"/guest/Attachments/part{char}name" for char in ("\0", "\t", "\n", "\x1b", "\x7f", "\x85")]
    first = message(1, attachments=[{"original_path": path} for path in unsafe])
    guest.replies["after 0"] = page(1, first)
    guest.replies["after 1"] = page(1)
    assert texts.pull(tmp_path, GUEST, now=NOW) == ""
    assert shown(tmp_path) == [first]
    with closing(sqlite3.connect(tmp_path / "texts" / texts.DATABASE)) as db, db:
        assert db.execute("SELECT guest_path FROM attachments").fetchall() == []
        db.execute(
            "INSERT INTO attachments (guid, guest_path, name, at, missing) VALUES (?, ?, ?, ?, 0)",
            (first["guid"], unsafe[1], "from-an-older-run.jpg", NOW.timestamp()),
        )
    assert texts.pull(tmp_path, GUEST, now=NOW + timedelta(minutes=1)) == ""
    assert [call for call in guest.calls if call.startswith("file ")] == []


def test_ssh_uses_the_configured_identity_without_multiplexing_and_allows_long_downloads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[list[str], int]] = []

    def run(command: list[str], *, timeout: int, **_kwargs: object) -> subprocess.CompletedProcess[bytes]:
        calls.append((command, timeout))
        return subprocess.CompletedProcess(command, 0, b"", b"")

    monkeypatch.setattr(texts.subprocess, "run", run)
    texts.ssh(GUEST, "after 0")
    with (tmp_path / "video.mov").open("wb") as output:
        texts.ssh(GUEST, "file /guest/Attachments/video.mov", output=output)
    command = [
        "ssh", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "-o", "IdentitiesOnly=yes",
        "-o", "ControlMaster=no", "-o", "ControlPath=none", GUEST,
    ]  # fmt: skip
    assert calls == [([*command, "after 0"], 60), ([*command, "file /guest/Attachments/video.mov"], 600)]


def test_outage_reports_once_after_ten_minutes_and_resets_on_recovery(tmp_path: Path, guest: FakeGuest) -> None:
    guest.replies["after 0"] = texts.GuestError("connection refused\nsecond line")
    outputs = [texts.pull(tmp_path, GUEST, now=NOW + timedelta(minutes=minute)) for minute in (0, 9, 10, 11)]
    assert outputs == ["", "", f"hub-texts: {GUEST}: connection refused second line", ""]
    guest.replies["after 0"] = AFTER_EMPTY
    assert texts.pull(tmp_path, GUEST, now=NOW + timedelta(minutes=12)) == ""
    guest.replies["after 0"] = texts.GuestError("timed out")
    assert texts.pull(tmp_path, GUEST, now=NOW + timedelta(minutes=13)) == ""
    assert texts.pull(tmp_path, GUEST, now=NOW + timedelta(minutes=23)) == f"hub-texts: {GUEST}: timed out"


@pytest.mark.parametrize("error_type", [OSError, sqlite3.OperationalError])
def test_local_pass_errors_use_the_same_persisted_outage_window(
    tmp_path: Path, guest: FakeGuest, monkeypatch: pytest.MonkeyPatch, error_type: type[Exception]
) -> None:
    def fail(*_args: object) -> None:
        raise error_type("state write failed")

    with monkeypatch.context() as failing:
        failing.setattr(texts, "collect_pages", fail)
        lines = [texts.pull(tmp_path, GUEST, now=NOW + timedelta(minutes=minute)) for minute in (0, 9, 10, 11)]
    assert lines == ["", "", f"hub-texts: {GUEST}: state write failed", ""]
    guest.replies["after 0"] = AFTER_EMPTY
    assert texts.pull(tmp_path, GUEST, now=NOW + timedelta(minutes=12)) == ""
    monkeypatch.setattr(texts, "collect_pages", fail)
    assert texts.pull(tmp_path, GUEST, now=NOW + timedelta(minutes=13)) == ""
    assert texts.pull(tmp_path, GUEST, now=NOW + timedelta(minutes=23)) == f"hub-texts: {GUEST}: state write failed"


def test_failed_history_respects_the_hourly_limit_and_reports_the_failure(tmp_path: Path, guest: FakeGuest) -> None:
    guest.replies.update(
        {
            "after 0": page(1, message(1)),
            "after 1": page(1),
            "history 42 2026-11-21T12:00:00Z": texts.GuestError("history: database unavailable"),
        }
    )
    assert texts.pull(tmp_path, GUEST, now=NOW) == ""
    assert texts.pull(tmp_path, GUEST, now=NOW + timedelta(minutes=10)) == (
        f"hub-texts: {GUEST}: history: database unavailable"
    )
    assert texts.pull(tmp_path, GUEST, now=NOW + timedelta(minutes=59)) == ""
    assert "contacts" in guest.calls
    assert [call for call in guest.calls if call.startswith("history")] == ["history 42 2026-11-21T12:00:00Z"]
    assert texts.pull(tmp_path, GUEST, now=NOW + timedelta(hours=1)) == ""
    assert guest.calls[-1] == "history 42 2026-11-21T13:00:00Z"


def test_a_malformed_page_is_reported_once_and_does_not_advance(tmp_path: Path, guest: FakeGuest) -> None:
    guest.replies["after 0"] = page(1, message(1), {})
    assert texts.pull(tmp_path, GUEST, now=NOW) == f"hub-texts: {GUEST}: malformed after response"
    assert texts.pull(tmp_path, GUEST, now=NOW + timedelta(minutes=1)) == ""
    assert shown(tmp_path) == []
    guest.replies["after 0"] = page(1, message(1))
    assert texts.pull(tmp_path, GUEST, now=NOW + timedelta(minutes=2)) == ""
    assert shown(tmp_path) == [message(1)]


def card(uid: str, **fields: object) -> dict:
    return {
        "uid": uid, "first": "Ada", "last": "Jones", "nickname": None, "organization": None,
        "phones": ["(202) 555-0100"], "emails": ["Ada@example.test"], **fields,
    }  # fmt: skip


def test_pull_refreshes_contacts_daily_and_preserves_cards_on_failure(tmp_path: Path, guest: FakeGuest) -> None:
    def stored() -> list[texts.Contact]:
        with closing(sqlite3.connect(tmp_path / "texts" / texts.DATABASE)) as db:
            return list(texts.stored_contacts(db))

    guest.replies["after 0"] = AFTER_EMPTY
    guest.replies["contacts"] = json.dumps([card("ada")]).encode()
    assert texts.pull(tmp_path, GUEST, now=NOW) == ""
    assert "contacts" in guest.calls
    original = [texts.Contact("ada", "Ada", "Jones", "", "", ("(202) 555-0100",), ("Ada@example.test",))]
    assert stored() == original
    guest.replies["contacts"] = json.dumps([card("new"), card("invalid", emails=[None])]).encode()
    guest.calls.clear()
    assert texts.pull(tmp_path, GUEST, now=NOW + timedelta(hours=23)) == ""
    assert "contacts" not in guest.calls
    assert (
        texts.pull(tmp_path, GUEST, now=NOW + timedelta(days=1)) == f"hub-texts: {GUEST}: malformed contacts response"
    )
    assert stored() == original
    guest.calls.clear()
    assert texts.pull(tmp_path, GUEST, now=NOW + timedelta(days=1, minutes=5)) == ""
    assert "contacts" in guest.calls
    assert stored() == original
    guest.replies["contacts"] = b"[]\n"
    assert texts.pull(tmp_path, GUEST, now=NOW + timedelta(days=1, minutes=6)) == ""
    assert stored() == []
    guest.calls.clear()
    assert texts.pull(tmp_path, GUEST, now=NOW + timedelta(days=2)) == ""
    assert "contacts" not in guest.calls


def test_pull_alerts_for_a_contact_failure_only_when_a_retry_fails(tmp_path: Path, guest: FakeGuest) -> None:
    guest.replies["after 0"] = AFTER_EMPTY
    guest.replies["contacts"] = texts.GuestError("database unavailable")
    assert texts.pull(tmp_path, GUEST, now=NOW) == ""
    guest.replies["contacts"] = b"[]\n"
    assert texts.pull(tmp_path, GUEST, now=NOW + timedelta(minutes=10)) == ""

    guest.replies["contacts"] = json.dumps([card("ada")]).encode()
    assert texts.pull(tmp_path, GUEST, now=NOW + timedelta(days=1, minutes=10)) == ""
    guest.replies["contacts"] = texts.GuestError("database unavailable")
    failure = NOW + timedelta(days=3)
    assert texts.pull(tmp_path, GUEST, now=failure) == ""
    guest.calls.clear()
    assert texts.pull(tmp_path, GUEST, now=failure + timedelta(minutes=9)) == ""
    assert "contacts" in guest.calls
    guest.replies["contacts"] = texts.GuestError("still unavailable")
    assert texts.pull(tmp_path, GUEST, now=failure + timedelta(minutes=10)) == (
        f"hub-texts: {GUEST}: contacts: still unavailable"
    )
    assert texts.pull(tmp_path, GUEST, now=failure + timedelta(minutes=11)) == ""
    with closing(sqlite3.connect(tmp_path / "texts" / texts.DATABASE)) as db:
        assert [contact.uid for contact in texts.stored_contacts(db)] == ["ada"]
    guest.replies["after 0"] = texts.GuestError("message database unavailable")
    assert texts.pull(tmp_path, GUEST, now=failure + timedelta(minutes=12)) == ""
    assert texts.pull(tmp_path, GUEST, now=failure + timedelta(minutes=22)) == (
        f"hub-texts: {GUEST}: message database unavailable"
    )


def run_texts(*args: str, settings: Path, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(HUB_TEXTS), *args, "--settings", str(settings)],
        capture_output=True, text=True, env=env, timeout=10, check=False,
    )  # fmt: skip


def test_the_entry_point_is_silent_on_pull_and_shows_inclusive_json_lines(settings_path: Path, tmp_path: Path) -> None:
    error = run_texts("pull", settings=settings_path)
    assert (error.returncode, error.stdout, error.stderr) == (
        2,
        "hub-texts: [texts] guest: expected an SSH destination\n",
        "",
    )
    with settings_path.open("a", encoding="utf-8") as settings:
        settings.write(f'\n[texts]\nguest = "{GUEST}"\n')
    first = message(1, NOW - timedelta(days=1))
    second = message(2)
    ssh = tmp_path / "ssh"
    envelope = {"jsonrpc": "2.0", "id": 1, "result": page(2, first, second)}
    ssh.write_text(
        "#!/bin/sh\n"
        f'while [ "$#" -gt 2 ]; do shift; done\n[ "$1" = "{GUEST}" ] || exit 99\n'
        f"case \"$2\" in\n'after 0') printf '%s\\n' '{json.dumps(envelope)}';;\n"
        "'after 2') printf 'malformed\\n';;\n"
        "contacts) printf '[]\\n';;\n"
        '\'history \'*) printf \'%s\\n\' \'{"jsonrpc":"2.0","id":1,"result":{"messages":[]}}\';;\n'
        "*) exit 99;;\nesac\n",
        encoding="utf-8",
    )
    ssh.chmod(0o755)
    env = {**os.environ, "PATH": str(tmp_path)}
    pull = run_texts("pull", settings=settings_path, env=env)
    assert (pull.returncode, pull.stdout, pull.stderr) == (0, "", "")
    for since in ("2026-11-23", "2026-11-23T13:00:00+01:00"):
        result = run_texts("show", "--since", since, settings=settings_path, env=env)
        assert (result.returncode, result.stderr) == (0, "")
        assert [json.loads(line) for line in result.stdout.splitlines()] == [second]
    malformed = run_texts("pull", settings=settings_path, env=env)
    assert (malformed.returncode, malformed.stdout, malformed.stderr) == (
        1, f"hub-texts: {GUEST}: malformed after response\n", "",
    )  # fmt: skip
    repeated = run_texts("pull", settings=settings_path, env=env)
    assert (repeated.returncode, repeated.stdout, repeated.stderr) == (0, "", "")


def test_show_reads_stored_rows_without_a_guest_configured(
    settings_path: Path, tmp_path: Path, guest: FakeGuest
) -> None:
    first = message(1)
    guest.replies["after 0"] = page(1, first)
    assert texts.pull(tmp_path / "state", GUEST, now=NOW) == ""
    result = run_texts("show", "--since", "2026-11-23", settings=settings_path)
    assert (result.returncode, result.stderr) == (0, "")
    assert json.loads(result.stdout) == first
