from __future__ import annotations

import json
import shutil
import sqlite3
import subprocess
from contextlib import closing
from pathlib import Path

import pytest

GATE = Path(__file__).resolve().parents[1] / "guest" / "imsg-gate"


def test_guest_guide_describes_key_only_access_and_names_the_host_identity_file() -> None:
    guide = GATE.with_name("README.md").read_text(encoding="utf-8")
    assert "Only these users" in guide
    assert "PasswordAuthentication no" in guide and "KbdInteractiveAuthentication no" in guide
    assert "Host messages-guest" in guide and "IdentityFile ~/.ssh/" in guide


@pytest.fixture
def gate(tmp_path: Path) -> Path:
    if shutil.which("zsh") is None:
        pytest.skip("zsh is required to run the macOS guest gate")
    binary = tmp_path / "fake imsg"
    binary.write_text('#!/bin/sh\n[ "$#" = 1 ] && [ "$1" = rpc ] || exit 3\nexec /bin/cat\n', encoding="utf-8")
    binary.chmod(0o755)
    gate = tmp_path / "imsg-gate"
    gate.write_text(GATE.read_text(encoding="utf-8").replace("imsg=/opt/homebrew/bin/imsg", f'imsg="{binary}"'))
    return gate


def run_gate(gate: Path, request: str) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        ["zsh", "-f", str(gate)], env={"HOME": str(gate.parent), "SSH_ORIGINAL_COMMAND": request},
        input=b'{"method":"send"}\n', capture_output=True, timeout=5, check=False,
    )  # fmt: skip


def test_gate_constructs_its_own_fixed_rpc_lines(gate: Path) -> None:
    after = run_gate(gate, "after 00042")
    assert (after.returncode, after.stderr) == (0, b"")
    assert after.stdout == (
        b'{"jsonrpc":"2.0","id":1,"method":"messages.after","params":'
        b'{"since_rowid":42,"limit":500,"attachments":true,"include_reactions":true}}\n'
    )
    history = run_gate(gate, "history 42 2026-11-21T12:00:00Z")
    assert (history.returncode, history.stderr) == (0, b"")
    assert json.loads(history.stdout) == {
        "jsonrpc": "2.0", "id": 1, "method": "messages.history",
        "params": {"chat_id": 42, "start": "2026-11-21T12:00:00Z", "limit": 2147483647, "attachments": True},
    }  # fmt: skip


def test_gate_refuses_other_commands_and_escaping_paths(gate: Path) -> None:
    home = gate.parent
    attachments = home / "Library" / "Messages" / "Attachments"
    attachments.mkdir(parents=True)
    outside = attachments.parent / "outside"
    outside.write_bytes(b"outside")
    (home / "other").mkdir()
    (attachments / "hop").symlink_to(home / "other", target_is_directory=True)
    (home / "external").write_bytes(b"external")
    (attachments / "link").symlink_to(outside)
    for request in (
        "send 42", "after -1", "after 1; echo injected", "after 1\n", "after 3.5", "history 42 2026-11-21",
        "contacts ", " contacts", "contacts\n", "contacts /tmp/contacts", "contacts; echo injected",
        "history 42 2026-11-21T12:00:00+00:00", f"file {outside}", f"file {attachments}/../outside",
        f"file {attachments}/link", f"file {attachments}/hop/../external", f"file {attachments}",
    ):  # fmt: skip
        result = run_gate(gate, request)
        assert (result.returncode, result.stdout, result.stderr) == (2, b"", b"imsg-gate: request refused\n")
    filename = "A picture's (1).jpg"
    (attachments / filename).write_bytes(b"\xff\x00attachment\n")
    result = run_gate(gate, f"file ~/Library/Messages/Attachments/{filename}")
    assert (result.returncode, result.stdout, result.stderr) == (0, b"\xff\x00attachment\n", b"")


def test_gate_reads_cards_from_the_main_and_source_databases(gate: Path) -> None:
    address_book = gate.parent / "Library/Application Support/AddressBook"
    for folder, uid in ((address_book, "local"), (address_book / "Sources/source?#%", "cloud")):
        folder.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(folder / "AddressBook-v22.abcddb")) as db, db:
            db.executescript("""
                CREATE TABLE ZABCDRECORD (Z_PK, ZUNIQUEID, ZFIRSTNAME, ZLASTNAME, ZNICKNAME, ZORGANIZATION);
                CREATE TABLE ZABCDPHONENUMBER (ZOWNER, ZFULLNUMBER);
                CREATE TABLE ZABCDEMAILADDRESS (ZOWNER, ZADDRESS);
                INSERT INTO ZABCDPHONENUMBER VALUES (1, '+12025550100'), (1, '12345'), (2, '99999');
                INSERT INTO ZABCDEMAILADDRESS VALUES
                    (1, 'ada@example.test'), (1, 'ada@fernhill.example'), (2, 'other@test');
            """)
            db.execute("INSERT INTO ZABCDRECORD VALUES (1, ?, 'Ada', 'Jones', NULL, 'Example')", (uid,))
    result = run_gate(gate, "contacts")
    assert (result.returncode, result.stderr) == (0, b"")
    assert json.loads(result.stdout) == [
        {
            "uid": uid,
            "first": "Ada",
            "last": "Jones",
            "nickname": None,
            "organization": "Example",
            "phones": ["+12025550100", "12345"],
            "emails": ["ada@example.test", "ada@fernhill.example"],
        }
        for uid in ("local", "cloud")
    ]
