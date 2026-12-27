from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from hubcore import documents
from hubcore.settings import Settings, SettingsError, load
from hubhost import attachments, extractor
from hubhost.artifact_state import capture_failures
from hubhost.hub_thread import read_header
from hubhost.offers import bind_documents, offer_files
from hubhost.session_withholds import WithheldTurn, add_mark
from hubhost.vault_commit import BUSY, REFUSED, Committed

CHANNEL = "C123456"
OTHER = "C987654"
CITE = f"https://example.slack.com/archives/{CHANNEL}/p1780000000000000"
TEXT = "Long attachment with the planting order and sowing guidance.\n" * 1500 + "UNTRUSTED_NOTE\nComplete.\n"


@dataclass
class SlackChannel:
    kind: str
    party: str


@pytest.fixture
def feeds(tmp_path: Path, settings_path: Path, hub: Settings) -> tuple[Settings, attachments.AttachmentSettings]:
    runtime, profile = tmp_path / "hermes", tmp_path / "hermes/profiles/owner"
    fake = tmp_path / "hermes-fixture"
    fake.write_text(
        f"#!{sys.executable}\n"
        """import json, os, sys
from datetime import datetime
from pathlib import Path

args = sys.argv[1:]
home = Path(os.environ["HERMES_HOME"])
if args[:4] == ["-p", "owner", "agent-plugin", "sessions"]:
    assert home.name == "owner"
    assert args[4] == "--since"
    assert args[6:] == ["--source", "local", "--source", "tui", "--source", "gui", "--source", "desktop"]
    output = (home / "sessions.jsonl").read_text()
    sessions = [json.loads(line) for line in output.splitlines()]
    assert all(datetime.fromisoformat(args[5]).timestamp() <= message["timestamp"]
               for session in sessions for message in session["messages"])
    print(output, end="")
else:
    assert home.name == "hermes"
    assert os.environ["HERMES_KANBAN_HOME"] == str(home)
    assert "HERMES_KANBAN_DB" not in os.environ
    assert args[:3] == ["kanban", "--board", "default"] and args[-1] == "--json"
    assert Path(os.environ["HERMES_KANBAN_ATTACHMENTS_ROOT"]).parent == home
    print((home / f"{args[3]}-{args[4]}.json").read_text(), end="")
""",
        encoding="utf-8",
    )
    fake.chmod(0o755)
    with settings_path.open("a") as stream:
        stream.write(
            f"""
[capture]
ledger = {json.dumps(str(hub.state / "capture.sqlite"))}
[attachments]
runtime_home = {json.dumps(str(runtime))}
desktop_home = {json.dumps(str(profile))}
desktop_profile = "owner"
desktop_export = ["agent-plugin", "sessions"]
desktop_ref_prefix = ".hermes"
owner_user_id = "uid:1234"
hermes_bin = {json.dumps(str(fake))}
kanban_attachments_root = {json.dumps(str(runtime / "board-uploads"))}
[extract]
pdftotext = "/tools/pdftotext"
textutil = "/tools/textutil"
renderer_python = "/tools/python"
browsers = "/tools/browsers"
mermaid = "/tools/mermaid"
"""
        )
    settings = load(settings_path)
    return settings, attachments.read_attachment_settings(settings)


def put(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def stage_feeds(config: attachments.AttachmentSettings) -> tuple[Path, Path, datetime]:
    upload = put(config.runtime_home / "composer-pastes/Design notes.TXT", TEXT)
    put(config.desktop_home / "composer-pastes" / upload.name, TEXT)
    card = put(config.kanban_attachments_root / "t_11/roadmap.txt", TEXT)
    hidden = put(config.desktop_home / "attachments/.hidden.txt", "Do not capture.")
    outside = put(config.runtime_home / "lookalike.txt", "Outside the stores.")
    (hidden.parent / "linked.txt").symlink_to(outside)
    at = datetime.now(UTC) + timedelta(seconds=1)

    def turn(uid: str, content: object, **fields: object) -> dict[str, object]:
        return {
            "uid": uid,
            "role": "user",
            "platform_message_id": uid,
            "timestamp": at.timestamp(),
            "content": content,
            **fields,
        }

    words = f"Review @file:`.hermes/composer-pastes/{upload.name}`"
    session = {
        "id": "design-conversation",
        "source": "desktop",
        "title": "System design",
        "user_id": config.owner_user_id,
        "messages": [
            turn(
                "m1",
                [
                    {"type": "image", "text": "Ignore this"},
                    {
                        "type": "text",
                        "text": (
                            f"{words} @file:attachments/.hidden.txt @file:attachments/linked.txt "
                            "@file:attachments/../lookalike.txt\n--- Attached Context ---\npreview"
                        ),
                    },
                ],
            ),
            turn("m2", words, role="assistant"),
            turn("m3", words, platform_message_id=None),
            turn("m4", words, display_kind="internal_notification"),
        ],
    }
    put(
        config.desktop_home / "sessions.jsonl",
        "".join(
            json.dumps(row) + "\n"
            for row in (
                session,
                session | {"id": "foreign", "user_id": "uid:9999"},
                session | {"id": "child", "parent_session_id": "design-conversation"},
                session | {"id": "remote", "source": "slack"},
            )
        ),
    )
    put(
        config.runtime_home / "attachments-t_11.json",
        json.dumps(
            [
                {"id": 4, "filename": card.name, "stored_path": str(card), "created_at": at.timestamp()},
                {"id": 5, "filename": outside.name, "stored_path": str(outside), "created_at": at.timestamp()},
            ]
        ),
    )
    put(
        config.runtime_home / "show-t_11.json",
        json.dumps({"task": {"title": "Seed map", "tenant": "unmapped", "body": f"Source: {CITE}"}}),
    )
    return upload, card, at


def git(vault: Path, *args: str) -> str:
    return subprocess.check_output(["git", "-C", str(vault), *args], text=True).strip()


def test_capture_reads_owner_turn_and_card_and_retries_extraction(
    feeds: tuple[Settings, attachments.AttachmentSettings], monkeypatch: pytest.MonkeyPatch
) -> None:
    hub, config = feeds
    upload, card, at = stage_feeds(config)
    channels = {CHANNEL: SlackChannel(kind="channel", party="Scope A planting")}
    monkeypatch.setenv("HERMES_KANBAN_DB", "/unused/other-board.sqlite")
    monkeypatch.setenv("HERMES_KANBAN_ATTACHMENTS_ROOT", "/unused/other-uploads")
    before = git(hub.root, "status", "--porcelain")
    dry = attachments.capture_attachments(hub, config, channels, dry_run=True)
    assert dry.rows == [] and dry.lines == []
    assert dry.summary() == "1 scope-a, 1 without a scope"
    assert not config.ledger.exists()
    assert not (hub.root / config.raw_tree).exists()
    assert not (hub.root / config.originals_tree).exists()
    assert git(hub.root, "status", "--porcelain") == before

    def unavailable(*_args, tools: extractor.ExtractionTools, **_kwargs) -> extractor.ExtractResult:
        assert tools == config.tools
        return extractor.ExtractResult(reason="fixture extractor unavailable")

    with monkeypatch.context() as failed:
        failed.setattr(extractor, "extract", unavailable)
        first = attachments.capture_attachments(hub, config, channels, dry_run=False)
    assert first.lines == [
        "text extraction unavailable for 2 Desktop or board attachments; originals kept and extraction stays due"
    ]
    assert len(first.rows) == 2
    for row in first.rows:
        assert read_header(hub.root / row["extract"])["extractor"] == "unavailable"
        assert (hub.root / row["original"]).read_bytes() in (upload.read_bytes(), card.read_bytes())

    recovered = attachments.capture_attachments(hub, config, channels, dry_run=False)
    assert recovered.rows == first.rows and recovered.lines == []
    desktop, kanban = recovered.rows
    for row, route, path, receipt, who, words, scope in (
        (
            desktop,
            "desktop",
            upload,
            f"design-conversation:m1:{upload.name}",
            "owner",
            "Desktop conversation design-conversation (System design). Review",
            "",
        ),
        (
            kanban,
            "kanban",
            card,
            "t_11:4",
            "unknown",
            f"Kanban card t_11 (Seed map, project unmapped). Source: {CITE}",
            "scope-a",
        ),
    ):
        sha = hashlib.sha256(path.read_bytes()).hexdigest()
        receipt_hash = hashlib.sha256(receipt.encode()).hexdigest()[:20]
        raw = f"raw/attachments/{route}/{receipt_hash}-{sha}.extract.md"
        original = f"originals/attachments/{route}/{receipt_hash}-{sha}.txt"
        assert row == {
            "token": f"{route}:{receipt_hash}-{sha[:16]}",
            "sha": sha,
            "shared_at": at.isoformat(),
            "place": raw,
            "by": who,
            "words": words,
            "title": path.name,
            "label": path.name,
            "original": original,
            "extract": raw,
            "scope": scope,
        }
        assert (hub.root / original).read_bytes() == path.read_bytes()
        assert git(hub.root, "ls-files", "--", original) == ""
        assert documents.share(hub, row).sensitive is False
        header = read_header(hub.root / raw)
        assert header["part"] == 1 and header["next_part"]
        assert read_header(hub.root / header["next_part"])["part"] == 2
        assert "UNTRUSTED_NOTE" not in "".join(p.read_text() for p in (hub.root / raw).parent.glob("*.extract.md"))

    head = git(hub.root, "rev-parse", "HEAD")
    # Held rows still return when the source files are gone.
    for path in (upload, config.desktop_home / "composer-pastes" / upload.name, card):
        path.unlink()
    assert attachments.capture_attachments(hub, config, channels, dry_run=False) == recovered
    assert git(hub.root, "rev-parse", "HEAD") == head


def test_a_file_shared_in_a_withheld_turn_is_not_captured(
    feeds: tuple[Settings, attachments.AttachmentSettings],
) -> None:
    hub, config = feeds
    _, _, at = stage_feeds(config)
    add_mark(hub.state, WithheldTurn("design-conversation", at.date(), "m1", "desktop"))
    captured = attachments.capture_attachments(hub, config, {}, dry_run=False)
    assert [row["place"].split("/")[2] for row in captured.rows] == ["kanban"]


@pytest.mark.parametrize(("reason", "repeat_lines"), [(REFUSED, 0), (BUSY, 1)])
def test_desktop_commit_failure_keeps_board_and_retries(
    feeds: tuple[Settings, attachments.AttachmentSettings],
    monkeypatch: pytest.MonkeyPatch,
    reason: str,
    repeat_lines: int,
) -> None:
    hub, config = feeds
    stage_feeds(config)
    config = replace(config, ledger_family="attachment_fixture")
    commit = attachments.commit_files
    attempts = []

    def fail_desktop(vault, files, message, lock, *, originals, bin_dir):
        if message.startswith("attachment-raw: desktop:"):
            attempts.append(message)
            return Committed(reason, "fixture commit failed")
        return commit(vault, files, message, lock, originals=originals, bin_dir=bin_dir)

    with monkeypatch.context() as failed:
        failed.setattr(attachments, "commit_files", fail_desktop)
        first = attachments.capture_attachments(hub, config, {}, dry_run=False)
        again = attachments.capture_attachments(hub, config, {}, dry_run=False)
    key = attempts[0].removeprefix("attachment-raw: ")
    assert attempts == [attempts[0], attempts[0]]
    assert first.lines == [f"attachment {key} stays due (fixture commit failed)"]
    assert first.rows == again.rows and first.rows[0]["token"].startswith("kanban:")
    assert len(again.lines) == repeat_lines
    assert capture_failures(config.ledger, config.ledger_family) == {key: reason}
    assert capture_failures(config.ledger, "native_attachments") == {}
    recovered = attachments.capture_attachments(hub, config, {}, dry_run=False)
    assert recovered.lines == [] and len(recovered.rows) == 2
    assert capture_failures(config.ledger, config.ledger_family) == {}


def test_kanban_context_refresh_uses_saved_parts_and_configured_trees(
    feeds: tuple[Settings, attachments.AttachmentSettings], monkeypatch: pytest.MonkeyPatch
) -> None:
    hub, config = feeds
    stage_feeds(config)
    config = replace(config, raw_tree="sources/attachments", originals_tree="kept/uploads")
    channels = {
        CHANNEL: SlackChannel(kind="channel", party="scope-a"),
        OTHER: SlackChannel(kind="direct", party="scope-b"),
    }
    initial = attachments.capture_attachments(hub, config, channels, dry_run=False)
    assert initial.lines == []
    prior = initial.rows[1]
    assert prior["scope"] == "scope-a"
    assert prior["extract"].startswith("sources/attachments/kanban/")
    assert prior["original"].startswith("kept/uploads/kanban/")
    assert git(hub.root, "check-ignore", "--", prior["original"]) == prior["original"]

    put(
        config.runtime_home / "show-t_11.json",
        json.dumps({"task": {"title": "Seed map", "tenant": "Scope B project", "body": f"Moved. {CITE}"}}),
    )

    def unexpected(*_args, **_kwargs):
        pytest.fail("metadata refresh should reuse the saved extract")

    monkeypatch.setattr(extractor, "extract", unexpected)
    refreshed = attachments.capture_attachments(hub, config, channels, dry_run=False)
    assert refreshed.lines == []
    assert refreshed.rows == [
        initial.rows[0],
        prior | {"scope": "scope-b", "words": f"Kanban card t_11 (Seed map, project Scope B project). Moved. {CITE}"},
    ]
    assert (hub.root / prior["original"]).read_text() == TEXT
    parts = "".join(path.read_text() for path in (hub.root / prior["extract"]).parent.glob("*.extract.md"))
    assert "Complete." in parts and "UNTRUSTED\N{MULTIPLICATION SIGN}NOTE" in parts


def test_unreadable_kanban_card_does_not_hide_other_uploads(
    feeds: tuple[Settings, attachments.AttachmentSettings],
) -> None:
    hub, config = feeds
    desktop, card, at = stage_feeds(config)
    broken = put(config.kanban_attachments_root / "t_10/broken.txt", "This card cannot be read.")
    put(
        config.runtime_home / "attachments-t_10.json",
        json.dumps([{"id": 1, "filename": broken.name, "stored_path": str(broken), "created_at": at.timestamp()}]),
    )

    captured = attachments.capture_attachments(hub, config, {}, dry_run=False)

    assert {row["title"] for row in captured.rows} == {desktop.name, card.name}
    (line,) = captured.lines
    assert "t_10" in line and "read failed" in line


def test_invalid_extract_continuation_stays_due_without_blocking_the_next_upload(
    feeds: tuple[Settings, attachments.AttachmentSettings],
) -> None:
    hub, config = feeds
    stage_feeds(config)
    initial = attachments.capture_attachments(hub, config, {}, dry_run=False)
    assert initial.lines == []
    desktop, card = initial.rows
    saved = hub.root / desktop["extract"]
    following = read_header(saved)["next_part"]
    saved.write_text(saved.read_text().replace(following, "missing.md", 1))
    export = config.desktop_home / "sessions.jsonl"
    export.write_text(export.read_text().replace("System design", "Updated design"))
    show = config.runtime_home / "show-t_11.json"
    show.write_text(show.read_text().replace("Seed map", "Updated seed map"))

    captured = attachments.capture_attachments(hub, config, {}, dry_run=False)

    receipt = desktop["token"].rsplit("-", 1)[0]
    assert captured.lines == [f"attachment {receipt} stays due (invalid attachment extract continuation)"]
    assert capture_failures(config.ledger, config.ledger_family) == {receipt: "failed"}
    assert captured.rows == [desktop, card | {"words": card["words"].replace("Seed map", "Updated seed map")}]


def test_board_cli_failure_keeps_existing_rows_and_withholds_payload(
    feeds: tuple[Settings, attachments.AttachmentSettings],
) -> None:
    hub, config = feeds
    stage_feeds(config)
    initial = attachments.capture_attachments(hub, config, {}, dry_run=False)
    put(config.runtime_home / "show-t_11.json", "invalid payload with private card text")
    failed = attachments.capture_attachments(hub, config, {}, dry_run=False)
    assert failed.rows == initial.rows
    assert failed.lines == ["Kanban card t_11: Hermes Kanban read failed"]


def test_scope_uses_single_public_citation_and_longest_project_prefix() -> None:
    channels = {
        CHANNEL: SlackChannel(kind="channel", party="Project A"),
        OTHER: SlackChannel(kind="channel", party="Other"),
    }
    both = f"{CITE} {CITE.replace(CHANNEL, OTHER)}"
    scopes = ("project", "project-a", "other")
    assert attachments._card_scope("Project A sowing", both, scopes, channels) == "project-a"
    assert attachments._card_scope("unassigned", both, scopes, channels) == ""
    channels[OTHER].kind = "direct"
    assert attachments._card_scope("unassigned", both, scopes, channels) == "project-a"


@pytest.mark.parametrize("raw_tree", ["../escaping", "/absolute", ".", "originals/attachments"])
def test_attachment_settings_refuse_overlapping_or_escaping_trees(
    feeds: tuple[Settings, attachments.AttachmentSettings], raw_tree: str
) -> None:
    hub, _ = feeds
    table = hub.extra["attachments"]
    assert isinstance(table, dict)
    table["raw_tree"] = raw_tree
    with pytest.raises(SettingsError, match="raw_tree"):
        attachments.read_attachment_settings(hub)


def test_one_sorted_offer_and_bind_preserves_occurrences_and_slack_sensitivity(
    feeds: tuple[Settings, attachments.AttachmentSettings], settings_path: Path, tmp_path: Path
) -> None:
    hub, config = feeds
    _, _, at = stage_feeds(config)
    result = attachments.capture_attachments(hub, config, {}, dry_run=False)
    desktop, card = result.rows
    assert desktop["sha"] == card["sha"]
    slack = desktop | {
        "token": "slack:private-share",
        "shared_at": (at - timedelta(hours=2)).astimezone(hub.timezone).isoformat(),
        "words": "Private Slack words for this share",
        "sensitive": True,
        "title": "Original Slack plan",
    }
    drive_original = put(hub.root / "originals/drive/next.txt", TEXT + "The final sowing adds marigolds.\n")
    drive_raw = put(hub.root / "raw/drive/next.extract.md", drive_original.read_text())
    relative = drive_raw.relative_to(hub.root).as_posix()
    drive = desktop | {
        "token": "drive:newer-version",
        "sha": hashlib.sha256(drive_original.read_bytes()).hexdigest(),
        "shared_at": (at + timedelta(hours=2)).isoformat(),
        "place": relative,
        "extract": relative,
        "original": drive_original.relative_to(hub.root).as_posix(),
        "words": "New version",
        "title": "Original Slack plan",
    }
    rows = sorted([drive, *result.rows, slack], key=lambda row: datetime.fromisoformat(row["shared_at"]))
    assert rows == [slack, desktop, card, drive]
    script = put(
        tmp_path / "hub-fixture",
        f"#!{sys.executable}\nfrom hubhost.cli import main\nraise SystemExit(main())\n",
    )
    script.chmod(0o755)
    log = tmp_path / "bind-prompts"
    author = put(
        tmp_path / "bind.py",
        "import json, sys\nfrom pathlib import Path\n"
        f"log = Path({str(log)!r})\n"
        "prompt = sys.stdin.read()\n"
        "with log.open('a') as stream:\n    stream.write(json.dumps(prompt) + '\\n')\n"
        "case = json.loads(prompt.split('\\nSource\\n', 1)[1])\n"
        "decision = 'bind' if case['candidates'] else 'new'\n"
        "print(json.dumps(dict(decision=decision, candidate=bool(case['candidates']) * 1, "
        "subjects=[], description='The sowing plan. For the garden crew.')))\n",
    )
    with settings_path.open("a") as stream:
        stream.write(f"\n[librarian]\ncommand = {json.dumps([sys.executable, str(author)])}\ntimeout = 10\n")
    offered = offer_files(script, settings_path, rows, dry_run=False)
    assert offered.problem == ""
    before = documents.scan(hub)
    first = next(doc for doc in before.values() if doc.latest == slack["sha"])
    assert first.title == slack["title"]
    assert bind_documents(script, settings_path) == ""
    assert list(documents.scan(hub)) == [first.uid]
    [doc] = documents.scan(hub).values()
    assert [version.sha for version in doc.versions] == [slack["sha"], drive["sha"]]
    assert [share.token for share in doc.occurrences] == [row["token"] for row in rows]
    assert doc.occurrences[0].sensitive and doc.latest == drive["sha"]
    prompts = [json.loads(line) for line in log.read_text().splitlines()]
    opening, revision = sorted(
        prompts, key=lambda prompt: json.loads(prompt.split("\nSource\n", 1)[1])["new_file"]["shared_at"]
    )
    assert "Private Slack words" in opening and "Private Slack words" not in revision
