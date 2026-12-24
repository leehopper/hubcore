from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shutil
import subprocess
from contextlib import closing
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_capture_vault import git

from hubcore import queue
from hubcore.settings import load
from hubhost import notes_job, wispr_client
from hubhost.hub_thread import read_header
from hubhost.process import CommandResult

ROOT = Path(__file__).resolve().parents[1]
NOTE_ID = "11111111-1111-4111-8111-000000000001"
OTHER_ID = "11111111-1111-4111-8111-000000000002"
SOURCE_ID = f"wispr-note:{NOTE_ID}"
RELATIVE = f"raw/wispr-notes/2026/11/10/{NOTE_ID}.md"
SINCE = date(2026, 8, 19)
CONTINUED = "Build \n\n(...truncated, 9 chars remaining; continue with view_content.start_char=6...)"
FLAGGED = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"


class Client:
    def __init__(self, text: str = "Build the Orchard map.") -> None:
        self.text = text
        self.other_text = " \n\t"
        self.title = "Orchard map"
        self.modified = "2026-11-11T01:00:00Z"
        self.calls: list[tuple[str, dict]] = []
        self.chunks: dict[int, str] = {}

    async def call(self, name: str, arguments: dict) -> dict:
        self.calls.append((name, arguments))
        if name == "search_scratchpad_notes":
            if arguments.get("cursor") == "next":
                return {
                    "notes": [{"id": OTHER_ID, "title": "", "modified_at": self.modified}],
                    "has_more": False,
                }
            return {
                "notes": [{"id": NOTE_ID, "title": self.title, "modified_at": self.modified}],
                "has_more": True,
                "next_cursor": "next",
            }
        assert name == "get_scratchpad_note"
        if arguments["note_id"] == OTHER_ID:
            return {"content": self.other_text}
        offset = arguments["view_content"]["start_char"]
        return {"note": {"content": self.chunks.get(offset, self.text)}}


def make_settings(directory: Path) -> Path:
    vault = directory / "vault"
    vault.mkdir(parents=True)
    git(vault, "init", "-b", "main")
    git(vault, "config", "user.name", "Fixture")
    git(vault, "config", "user.email", "fixture@example.test")
    git(vault, "commit", "--allow-empty", "-m", "base")
    path = directory / "hub.toml"
    path.write_text(
        '[hub]\nname = "notes-fixture"\nbranch = "main"\ntimezone = "America/New_York"\n'
        f"root = {json.dumps(str(vault))}\nstate = {json.dumps(str(directory / 'state'))}\n"
        '[owner]\nname = "Fixture"\nagent = "Agent"\n'
        '[scopes]\nnames = ["orchard", "project-a"]\n'
        '[meetings]\nwispr_profile = "owning-gateway"\n'
        f"quarantine = {json.dumps(str(directory / 'held'))}\n",
        encoding="utf-8",
    )
    return path


@pytest.fixture
def settings(tmp_path: Path) -> Path:
    return make_settings(tmp_path)


@pytest.fixture
def vault(settings: Path) -> Path:
    return load(settings).root


@pytest.fixture
def gateway(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """Serve gateway replies at the same command boundary the meetings job uses."""
    fake = SimpleNamespace(calls=[], handler=Client().call)

    def cli(command: tuple[str, ...], _cwd: Path, input_text: str, _env: dict, _timeout: float) -> CommandResult:
        assert command[:5] == ("hermes", "-p", "owning-gateway", "hub-wispr", "call")
        assert command[6] == "--args"
        assert input_text == ""
        name, args = command[5], json.loads(command[7])
        fake.calls.append((name, args))
        answer = asyncio.run(fake.handler(name, args))
        if "ok" not in answer:
            answer = {"ok": True, "result": json.dumps(answer)}
        return CommandResult(json.dumps(answer), "", 0, 0)

    monkeypatch.setattr(wispr_client, "run_process", cli)
    return fake


def run(client: Client, settings: Path, *, since: date | None = SINCE) -> notes_job.Result:
    return asyncio.run(notes_job.run(client, load(settings), settings, since=since))


def test_capture_offers_one_version_and_an_edit_rewrites_the_file(vault: Path, settings: Path) -> None:
    client = Client()
    path = vault / RELATIVE
    first = run(client, settings)
    assert (first.problems, first.written) == ([], [RELATIVE])
    (row,) = first.rows
    assert (row["family"], row["source_id"], row["path"], row["keys"]) == (
        "note",
        SOURCE_ID,
        RELATIVE,
        ["name:orchard=orchard"],
    )
    assert read_header(path) == {
        "type": "wispr-note",
        "source_id": SOURCE_ID,
        "note_id": NOTE_ID,
        "title": "Orchard map",
    }
    assert row["fingerprint"] == hashlib.sha256(path.read_bytes()).hexdigest()[:16]
    assert path.read_text().split("\n---\n\n", 1)[1] == f"{client.text}\n"
    assert list(vault.glob("raw/**/*.md")) == [path]
    hub = load(settings)
    assert (hub.state / "hub-notes.lock").is_file()
    assert (hub.state / "publish.lock").is_file()
    with closing(queue.open_db(hub, readonly=True)) as db:
        receipt = queue.get(db, SOURCE_ID, row["fingerprint"])
        assert receipt is not None and (receipt.scope, receipt.keys) == ("orchard", ("name:orchard",))

    client.text = "Build and record the Orchard map."
    client.modified = "2026-11-13T18:00:00Z"
    edit = run(client, settings)
    assert (edit.problems, edit.written) == ([], [RELATIVE])
    assert [row["source_id"] for row in edit.rows] == [SOURCE_ID]
    assert edit.rows[0]["fingerprint"] == hashlib.sha256(path.read_bytes()).hexdigest()[:16]
    assert edit.rows[0]["fingerprint"] != row["fingerprint"]
    assert list(vault.glob("raw/**/*.md")) == [path]

    head = git(vault, "rev-parse", "HEAD")
    rerun = run(client, settings)
    assert (rerun.problems, rerun.written, rerun.rows) == ([], [], [])
    assert git(vault, "rev-parse", "HEAD") == head
    assert git(vault, "status", "--short") == ""


def test_a_failed_offer_is_retried_without_rewriting_the_note(
    vault: Path, settings: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = Client()
    with monkeypatch.context() as broken:
        offer = notes_job.offer
        broken.setattr(notes_job, "offer", lambda _, settings, rows: offer(Path("/usr/bin/false"), settings, rows))
        failed = run(client, settings)
    assert failed.written == [RELATIVE]
    assert len(failed.problems) == 1 and "notes were not queued" in failed.problems[0]
    note_commit = git(vault, "rev-parse", "HEAD")
    assert git(vault, "ls-tree", "--name-only", note_commit, RELATIVE) == RELATIVE
    retry = run(client, settings)
    assert (retry.problems, retry.written, retry.rows) == ([], [], failed.rows)
    assert git(vault, "log", "-1", "--format=%H", "--", RELATIVE) == note_commit


def test_a_bad_note_alerts_once_and_the_other_note_is_captured_and_queued(
    gateway: SimpleNamespace, vault: Path, settings: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    client = Client("Bad page\n(...truncated, 9 chars remaining; continue with view_content.start_char=0...)")
    client.other_text = "The pasted output said (...truncated. Build the demo next."
    gateway.handler = client.call

    assert notes_job.main(["--settings", str(settings), "--since", SINCE.isoformat()]) == 1
    (line,) = capsys.readouterr().out.splitlines()
    assert NOTE_ID in line
    assert not (vault / RELATIVE).exists()
    kept = vault / Path(RELATIVE).with_name(f"{OTHER_ID}.md")
    assert kept.read_text().split("\n---\n\n", 1)[1] == f"{client.other_text}\n"
    with closing(queue.open_db(load(settings), readonly=True)) as db:
        (row,) = queue.due(db, 10, family="note")
    assert row.source_id == f"wispr-note:{OTHER_ID}"


def test_a_timestamp_only_change_keeps_the_file_and_queues_nothing(vault: Path, settings: Path) -> None:
    client = Client()
    first = run(client, settings)
    assert (first.problems, first.written) == ([], [RELATIVE])
    head = git(vault, "rev-parse", "HEAD")
    before = (vault / RELATIVE).read_bytes()

    client.modified = "2026-11-13T18:00:00Z"
    rerun = run(client, settings)
    assert (rerun.problems, rerun.written, rerun.rows) == ([], [], [])
    assert git(vault, "rev-parse", "HEAD") == head
    assert (vault / RELATIVE).read_bytes() == before


def test_a_flagged_note_leaves_no_file_or_offer(vault: Path, settings: Path) -> None:
    result = run(Client(FLAGGED), settings)
    assert (result.written, result.rows) == ([], [])
    assert result.problems == [f"{RELATIVE} was withheld by the secret scan"]
    assert not (vault / RELATIVE).exists()
    assert git(vault, "status", "--short") == ""


def test_dry_run_prints_the_full_paginated_note_version_without_writing(
    gateway: SimpleNamespace, vault: Path, settings: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    client = Client()
    client.chunks = {0: CONTINUED, 6: "the demo."}
    gateway.handler = client.call
    assert notes_job.main(["--settings", str(settings), "--since", SINCE.isoformat(), "--dry-run"]) == 0
    shown = capsys.readouterr().out
    assert f"write {RELATIVE}\n" in shown
    assert f"offer {SOURCE_ID} " in shown
    assert not (vault / RELATIVE).exists()
    assert not load(settings).state.exists()
    searches = [args for name, args in gateway.calls if name == "search_scratchpad_notes"]
    assert (searches[0]["since"], searches[1]["cursor"]) == ("2026-08-19T00:00:00-04:00", "next")
    assert datetime.fromisoformat(searches[0]["until"]).utcoffset() is not None
    views = [args["view_content"] for _, args in gateway.calls if args.get("note_id") == NOTE_ID]
    assert [view["start_char"] for view in views] == [0, 6]
    captured = run(client, settings)
    assert (vault / RELATIVE).read_text().split("\n---\n\n", 1)[1] == "Build the demo.\n"
    assert f"offer {SOURCE_ID} {captured.rows[0]['fingerprint']} {RELATIVE}\n" in shown


@pytest.mark.parametrize("fault", ["clipped", "auth-required"])
def test_incomplete_note_run_prints_one_line_and_writes_no_partial_capture(
    gateway: SimpleNamespace, settings: Path, vault: Path, capsys: pytest.CaptureFixture[str], fault: str
) -> None:
    client = Client()
    client.other_text = "A complete note we read before the failure."
    client.chunks = {0: CONTINUED}

    async def handler(name: str, args: dict) -> dict:
        if name == "search_scratchpad_notes":
            return {
                "notes": [
                    {"id": OTHER_ID, "title": "", "modified_at": client.modified},
                    {"id": NOTE_ID, "title": client.title, "modified_at": client.modified},
                ],
                "has_more": False,
            }
        if args["note_id"] == NOTE_ID and args["view_content"]["start_char"]:
            if fault == "clipped":
                return {"ok": True, "truncated": True, "result": '{"content": "partial'}
            return {"ok": False, "code": "auth-required"}
        return await client.call(name, args)

    gateway.handler = handler
    assert notes_job.main(["--settings", str(settings), "--since", SINCE.isoformat()]) == 1
    (line,) = capsys.readouterr().out.splitlines()
    expected = "hermes -p owning-gateway mcp login wispr" if fault == "auth-required" else "truncated"
    assert expected in line
    assert not (vault / "raw").exists()


@pytest.mark.parametrize(("overrides", "days"), [("", 7), ('[notes]\ndays_back = 2\nraw_tree = "raw/scratch"\n', 2)])
def test_rolling_window_and_raw_tree_use_instance_settings(
    settings: Path, vault: Path, overrides: str, days: int
) -> None:
    settings.write_text(settings.read_text() + overrides)
    client = Client()
    result = run(client, settings, since=date.max)
    assert not result.problems
    expected = RELATIVE.replace("wispr-notes", "scratch") if overrides else RELATIVE
    assert result.written == [expected]
    assert (vault / expected).is_file()
    _, args = client.calls[0]
    start, end = (datetime.fromisoformat(args[key]) for key in ("since", "until"))
    assert start.replace(tzinfo=None) == end.replace(tzinfo=None) - timedelta(days=days)


def test_shipped_launcher_reads_its_profile_settings(settings: Path, tmp_path: Path) -> None:
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    launcher = scripts / "hub-notes.sh"
    shutil.copy2(ROOT / "profile/scripts" / launcher.name, launcher)
    fake = tmp_path / "hermes"
    fake.write_text(
        "#!/bin/bash\n"
        '[[ "$1 $2 $3 $4 $5" == "-p owning-gateway hub-wispr call search_scratchpad_notes" ]] || exit 1\n'
        """echo '{"ok":true,"structuredContent":{"notes":[],"has_more":false}}'\n"""
    )
    fake.chmod(0o755)
    result = subprocess.run(
        [str(launcher), "--dry-run"],
        env={**os.environ, "HUB_CORE": str(ROOT), "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}"},
        capture_output=True,
        text=True,
        check=True,
    )
    assert result.stdout == "hub-notes dry run: listed 0, would write 0 and offer 0\n"
    assert result.stderr == ""
    assert not load(settings).state.exists()
