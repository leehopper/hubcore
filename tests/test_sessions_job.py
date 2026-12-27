from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
from contextlib import closing
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest
from test_capture_vault import git
from test_hub import commit_path
from test_sessions_plugin import AT, EXPORT_ARGS, _busy_text, _row
from test_sessions_plugin import plugin as plugin

from hubcore import queue, versions
from hubcore.layout import subjects
from hubcore.publish import PublishResult, drop_withheld, publish
from hubcore.records import Record, cited_lines, record_id
from hubcore.settings import Settings
from hubhost import session_capture_export, sessions_job
from hubhost.hub_thread import read_header
from hubhost.process import CommandResult
from hubhost.session_days import TURN_ID, WITHHELD_BY_REQUEST, render_turn, turn_id

WINDOW = ("--since", "2026-10-29", "--until", "2026-10-30")
FIRST_DAY = "raw/session-days/2026/10/29/hermes-chat-owner.md"
NEXT_DAY = "raw/session-days/2026/10/30/hermes-chat-owner.md"
DESKTOP_DAY = "raw/session-days/2026/10/29/hermes-desktop-owner.md"
DESKTOP_UID = 501
SETTINGS = """
[sessions]
profile = "source-profile"
platform = "telegram"
owner_user_ids = ["101"]
excluded_user_ids = ["202"]
"""


def _executable(path: Path, program: str) -> None:
    path.write_text(program)
    path.chmod(0o755)


@pytest.fixture
def export_path(settings_path: Path, hub: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    exports = tmp_path / "exports.jsonl"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    settings_path.write_text(
        settings_path.read_text().replace('timezone = "Etc/UTC"', 'timezone = "America/New_York"')
        + SETTINGS
        + f'\n[capture]\nbin_dir = "{bin_dir}"\n'
    )
    _executable(
        bin_dir / "hermes",
        f"#!{sys.executable}\n"
        + f"""\
import sys
from pathlib import Path

assert sys.argv[1:9] == ['-p', 'source-profile', 'hub-sessions', 'export', '--profile', 'source-profile',
                         '--platform', 'telegram']
assert sys.argv[-2:] == ['--owner-user-id=101', '--excluded-user-id=202']
if sys.argv[10].startswith('2026-10-29'):
    assert sys.argv[9:13] == ['--since', '2026-10-29T00:00:00-04:00', '--before', '2026-10-31T00:00:00-04:00']
print(Path({str(exports)!r}).read_text(), end='')
refused = Path({str(exports.with_suffix(".refused"))!r})
if refused.exists():
    print(refused.read_text(), end='', file=sys.stderr)
    sys.exit(3)
""",
    )
    _executable(
        bin_dir / "gitleaks",
        f"#!{sys.executable}\n"
        + """\
import json
import sys
from pathlib import Path

path = Path(sys.argv[-1])
files = path.glob('*.md') if path.is_dir() else [path]
findings = [dict(File=str(file), RuleID='fixture') for file in files if 'fixture private text' in file.read_text()]
print(json.dumps(findings))
sys.exit(42 if findings else 0)
""",
    )
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    return exports


@pytest.fixture
def desktop_exports(settings_path: Path, export_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = export_path.with_name("display.jsonl")
    with settings_path.open("a") as stream:
        stream.write(f'\n[sessions.hermes]\ninputs = ["desktop"]\ndesktop_uid = {DESKTOP_UID}\n')
    monkeypatch.setenv("PYTHONPATH", str(Path(__file__).resolve().parents[1] / "src"))
    monkeypatch.setattr(session_capture_export, "run_process", lambda *_args: CommandResult(path.read_text(), "", 0, 0))
    return path


def _message(uid: str, role: str, content: str, at: str = "2026-10-30T00:15:00", **fields: object) -> dict:
    return {
        "uid": uid,
        "role": role,
        "content": content,
        "timestamp": datetime.fromisoformat(at).replace(tzinfo=UTC).timestamp(),
        "platform_message_id": uid if role == "user" else None,
        **fields,
    }


def _session(session: str, *messages: dict, **fields: object) -> dict:
    return {
        "id": session,
        "source": "telegram",
        "profile_name": "source-profile",
        "user_id": "101",
        "chat_type": "dm",
        "parent_session_id": None,
        "messages": messages,
        **fields,
    }


def _export(path: Path, *sessions: dict) -> None:
    path.write_text("".join(json.dumps(session) + "\n" for session in sessions))


def _run(settings: Path, *args: str) -> int:
    return sessions_job.main(["--settings", str(settings), *WINDOW, *args])


def _withhold(settings: Path, *args: str) -> int:
    return sessions_job.main(["withhold", "--settings", str(settings), *args])


def _versions(hub: Settings) -> list[tuple]:
    with closing(queue.open_db(hub, readonly=True)) as db:
        return db.execute(
            "SELECT family, source_id, path, version, fingerprint, context FROM source_versions ORDER BY rowid"
        ).fetchall()


def test_only_owner_direct_turns_are_filed_and_a_late_turn_is_a_new_version(
    hub: Settings, settings_path: Path, export_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    capsys.readouterr()
    first = _message(
        "owner-first", "user", '[Replying to your previous message: "Old words, ["a"]\nLabel it"]\n\nMy update'
    )
    reply = _message("tip-reply", "assistant", "Garden's reply\n\n[System note outer [nested] note]\nMore reply")
    another_day = _message("owner-next", "user", "Next day", "2026-10-30T04:01:00")
    selected = _session(
        "chat-owner",
        first,
        reply,
        another_day,
        _message("tool", "tool", "excluded tool"),
        _message("summary", "assistant", "excluded summary", compressed_summary=True),
        _message("notice", "assistant", "excluded notice", display_kind="internal_notification"),
        _message("untyped", "user", "excluded untyped", platform_message_id=None),
    )
    rejected = [
        _session(f"chat-{name}", _message(name, "user", f"excluded {name}"), **fields)
        for name, fields in {
            "guide": {"user_id": "202"},
            "unknown": {"user_id": "303"},
            "missing": {"user_id": None},
            "shared": {"chat_type": "group"},
            "ambiguous": {"chat_type": None},
            "cron": {"source": "cron"},
            "child": {"parent_session_id": "chat-owner"},
            "other-profile": {"profile_name": "other-profile"},
        }.items()
    ]
    del rejected[2]["user_id"]
    _export(export_path, *rejected[:4], selected, *rejected[4:])
    assert _run(settings_path) == 0
    assert capsys.readouterr() == ("", "")
    assert sorted(path.relative_to(hub.root).as_posix() for path in (hub.root / "raw/session-days").rglob("*.md")) == [
        FIRST_DAY,
        NEXT_DAY,
    ]
    path = hub.root / FIRST_DAY
    first_bytes = path.read_bytes()
    raw = first_bytes.decode()
    assert read_header(path)["source_id"] == "session:hermes:chat-owner:2026-10-29"
    assert (
        f'### 20:15 quoted: [id {hashlib.sha256(b"owner-first#0").hexdigest()[:12]}]\n> Old words, ["a"]\n> Label it\n'
        in raw
    )
    assert re.search(r"### 20:15 owner: \[id [a-f0-9]{12}\]\n> My update", raw)
    assert re.search(r"### 20:15 agent: \[id [a-f0-9]{12}\]\n> Garden's reply\n\n> More reply", raw)
    assert "excluded" not in raw and "System note" not in raw
    assert "> Next day" in (hub.root / NEXT_DAY).read_text()
    versions = _versions(hub)
    assert len(versions) == 2
    assert versions[0][:4] == ("session", "session:hermes:chat-owner:2026-10-29", FIRST_DAY, queue.file_version(path))
    assert "Quoted and pasted turns are reference material" in versions[0][5]
    head = git(hub.root, "rev-parse", "HEAD")

    assert _run(settings_path) == 0
    assert path.read_bytes() == first_bytes and _versions(hub) == versions
    assert git(hub.root, "rev-parse", "HEAD") == head

    late = _message("late", "user", "Late arrival", "2026-10-29T15:00:00")
    _export(export_path, {**selected, "messages": [late, *selected["messages"], late]})
    assert _run(settings_path) == 0
    assert path.read_bytes().startswith(first_bytes)
    assert path.read_text().count("> Late arrival") == 1
    assert "### 11:00 owner" in path.read_text()
    after = _versions(hub)
    assert after[:2] == versions and len(after) == 3
    assert after[2][:3] == versions[0][:3] and after[2][3:5] != versions[0][3:5]
    assert capsys.readouterr() == ("", "")


def test_turn_attribution_keeps_typed_skill_requests_and_marks_paste_and_ambiguous_material(
    hub: Settings, settings_path: Path, export_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    capsys.readouterr()
    _export(
        export_path,
        _session(
            "chat-owner",
            _message(
                "skill",
                "user",
                "[System note: injected model context]\n"
                '[IMPORTANT: The user has invoked the "sample" skill. The full skill content is loaded below.]\n'
                "Skill instructions\nThe user has provided the following instruction alongside the skill invocation: "
                "Typed words\n\n[Runtime note: injected reminder]",
            ),
            _message(
                "paste", "user", 'Read this\n<pasted_content id="p">Someone else wrote this</pasted_content id="p">'
            ),
            _message("ambiguous", "user", "[The user sent a text document.]\n[Content of a.txt]:\nUnclear caption"),
            _message("automation", "user", "[CONTEXT COMPACTION continued]\nOld summary"),
            _message("attached", "user", "Read @file:sample.txt\n\n--- Attached Context ---\n\nFile words"),
            _message("caption", "user", "The typed caption\n\nA second paragraph", attached_context=True),
            _message(
                "quoted-cron", "user", '[Replying to an earlier scheduled cron delivery: "Past report"]\nNew request'
            ),
        ),
    )
    assert _run(settings_path) == 0
    text = (hub.root / FIRST_DAY).read_text()
    for role, words in [
        ("owner", "Typed words"),
        ("pasted", "Someone else wrote this"),
        ("unattributed", "[the message contains an inlined attachment with no reliable caption boundary]"),
        ("quoted", "[the owner replied to a scheduled message]"),
        ("owner", "New request"),
        ("owner", "Read @file:sample.txt"),
        ("owner", "The typed caption"),
        ("attached context", "[file attachment body omitted]"),
    ]:
        assert re.search(rf"{role}: \[id [0-9a-f]{{12}}\]\n> {re.escape(words)}", text)
    assert not any(
        phrase in text
        for phrase in (
            "model context",
            "Skill instructions",
            "injected reminder",
            "Unclear caption",
            "Old summary",
            "Past report",
            "File words",
        )
    )
    assert text.count("[file attachment body omitted]") == 2
    assert capsys.readouterr() == ("", "")


@pytest.mark.parametrize("plugin_withheld", [False, True])
def test_secret_refusal_is_committed_only_as_a_marker_and_reported_once(
    hub: Settings, settings_path: Path, export_path: Path, capsys: pytest.CaptureFixture[str], plugin_withheld: bool
) -> None:
    capsys.readouterr()
    _export(
        export_path,
        _session(
            "chat-owner",
            _message("unsafe", "user", "" if plugin_withheld else "fixture private text", withheld=plugin_withheld),
            _message("good", "assistant", "Nearby reply"),
        ),
    )
    assert _run(settings_path) == 1
    assert capsys.readouterr() == (f"hub-sessions: {FIRST_DAY}: turn 1 was withheld by the secret scan\n", "")
    committed = git(hub.root, "show", f"HEAD:{FIRST_DAY}")
    assert "withheld:" in committed and "Nearby reply" in committed and "fixture private text" not in committed
    assert len(_versions(hub)) == 1
    assert _run(settings_path) == 0 and capsys.readouterr() == ("", "")


def test_withholding_a_named_turn_keeps_its_text_out_of_capture_and_output(
    hub: Settings, settings_path: Path, export_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    private = "unpatterned example phrase"
    _export(export_path, _session("chat-owner", _message("named", "user", private)))

    assert _withhold(settings_path, "--turn", "named") == 0
    out, err = capsys.readouterr()
    (line,) = out.splitlines()
    assert "chat-owner" in line and "2026-10-29" in line and not err
    match = re.search(r"turn ([a-f0-9]{12}) marked", line)
    assert match
    identifier = match[1]
    assert private not in line

    assert _run(settings_path, "--dry-run") == 0
    assert capsys.readouterr() == ("", "") and not (hub.root / FIRST_DAY).exists()
    assert _run(settings_path) == 0 and capsys.readouterr() == ("", "")
    day = (hub.root / FIRST_DAY).read_text()
    assert f"withheld: [id {identifier}]" in day and private not in day
    assert _run(settings_path) == 0 and capsys.readouterr() == ("", "")


def test_latest_owner_turn_excludes_newer_guide_and_assistant_turns(
    hub: Settings,
    settings_path: Path,
    export_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    class FixedClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 10, 30, 3, tzinfo=UTC).astimezone(tz)

    monkeypatch.setattr(sessions_job, "datetime", FixedClock)
    first = "owner's earlier message"
    tied = "owner's preceding message in the same second"
    newest = "owner's newest message"
    reply = "assistant's later reply"
    excluded = "guide's newest message"
    _export(
        export_path,
        _session(
            "chat-owner",
            _message("latest", "user", newest, "2026-10-30T01:00:00", admission_sequence=2),
            _message("earlier", "user", first, admission_sequence=3),
            _message("tied", "user", tied, "2026-10-30T01:00:00", admission_sequence=1),
            _message("reply", "assistant", reply, "2026-10-30T02:00:00"),
        ),
        _session("guide", _message("excluded", "user", excluded, "2026-10-30T03:00:00"), user_id="202"),
    )
    assert _withhold(settings_path, "--latest-owner-turn") == 0
    out, err = capsys.readouterr()
    assert "chat-owner" in out and "guide" not in out and not err
    assert _run(settings_path) == 0 and capsys.readouterr() == ("", "")
    text = (hub.root / FIRST_DAY).read_text()
    assert newest not in text and excluded not in text
    assert first in text and tied in text and reply in text and "withheld:" in text


def test_latest_owner_turn_withholds_the_newer_desktop_message(
    hub: Settings, settings_path: Path, export_path: Path, desktop_exports: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    private = "example private desktop wording"
    pasted = "example private desktop attachment"
    earlier = "Earlier Telegram message."
    reply = "Desktop assistant reply."
    other_user = "Another local user's message."
    _export(export_path, _session("chat-owner", _message("telegram", "user", earlier)))
    desktop_at = "2026-10-30T01:00:00"
    future = (datetime.now(UTC) + timedelta(days=1)).timestamp()
    _export(
        desktop_exports,
        _session(
            "desktop-owner",
            _message("private", "user", f"{private}\n--- Attached Context ---\n{pasted}", desktop_at),
            _message("reply", "assistant", reply, "2026-10-30T02:00:00"),
            _message("notice", "user", "Gateway notice.", "2026-10-30T03:00:00", display_kind="notice"),
            _message("summary", "user", "Compaction summary.", "2026-10-30T03:00:00", compressed_summary=True),
            _message("no-id", "user", "Missing message ID.", "2026-10-30T03:00:00", platform_message_id=None),
            _message("future", "user", "Future owner message.", desktop_at, timestamp=future),
            source="gui",
            user_id=f"uid:{DESKTOP_UID}",
            title=f"Conversation about {private}",
        ),
        _session(
            "desktop-machine",
            _message("local", "user", other_user, "2026-10-30T03:00:00"),
            source="desktop",
            user_id=f"uid:{DESKTOP_UID + 1}",
        ),
    )

    assert _withhold(settings_path, "--latest-owner-turn") == 0
    identifier = turn_id("private")
    assert capsys.readouterr() == (
        f"hub-sessions: session desktop-owner, day 2026-10-29, turn {identifier} marked for withholding\n",
        "",
    )
    assert json.loads((hub.state / "session-withholds.json").read_text()) == [
        {"session": "desktop-owner", "day": "2026-10-29", "uid": "private", "source": "desktop"},
    ]
    assert _run(settings_path) == 0 and capsys.readouterr() == ("", "")
    file = hub.root / DESKTOP_DAY
    desktop = file.read_text()
    assert f"withheld: [id {identifier}]" in desktop and WITHHELD_BY_REQUEST in desktop and reply in desktop
    assert "title" not in read_header(file)
    assert turn_id("private", 1) not in desktop
    assert earlier in (hub.root / FIRST_DAY).read_text()
    assert _run(settings_path, "--recapture") == 0 and capsys.readouterr() == ("", "")
    assert file.read_text() == desktop
    history = git(hub.root, "log", "-p", "--", "raw/session-days")
    hub_text = "".join(file.read_text() for file in (hub.root / "raw/session-days").rglob("*.md"))
    for text in (private, pasted, other_user):
        assert text not in hub_text and text not in history
    assert DESKTOP_DAY in {row[2] for row in _versions(hub)}


def test_a_desktop_turn_marked_after_filing_leaves_the_day(
    hub: Settings, settings_path: Path, export_path: Path, desktop_exports: Path
) -> None:
    private, kept, later = "example private wording", "Assistant reply that stays.", "A later owner message."
    turns = [_message("private", "user", private), _message("reply", "assistant", kept, "2026-10-30T00:20:00")]
    late = _message("late", "user", later, "2026-10-30T00:40:00")
    fields = {"source": "gui", "user_id": f"uid:{DESKTOP_UID}", "title": f"Conversation about {private}"}
    _export(export_path)
    _export(desktop_exports, _session("desktop-owner", *turns, **fields))
    assert _run(settings_path) == 0
    file = hub.root / DESKTOP_DAY
    assert private in file.read_text()

    assert _withhold(settings_path, "--turn", "private") == 0
    _export(desktop_exports, _session("desktop-owner", *turns, late, **fields))
    assert _run(settings_path) == 0
    day = file.read_text()
    assert private not in day and WITHHELD_BY_REQUEST in day and kept in day and later in day
    assert [row[3] for row in _versions(hub)][1:] == [queue.file_version(file)]
    settled = git(hub.root, "rev-parse", "HEAD")
    assert _run(settings_path) == 0
    assert git(hub.root, "rev-parse", "HEAD") == settled and len(_versions(hub)) == 2


def test_a_withheld_turn_takes_its_records_and_its_words_out_of_waiting_reads(
    hub: Settings, settings_path: Path, export_path: Path, desktop_exports: Path
) -> None:
    private, kept = "We will sell the northern greenhouse", "We will plant the ferns in the spring"
    first = [_message("private", "user", private), _message("kept", "assistant", kept, "2026-10-30T00:20:00")]
    second = _message("next", "user", "Go ahead with that.", "2026-10-31T00:20:00")
    fields = {"source": "gui", "user_id": f"uid:{DESKTOP_UID}"}
    _export(export_path)
    _export(desktop_exports, _session("desktop-owner", *first, second, **fields))
    window = ("--since", "2026-10-28", "--until", "2026-10-31")
    assert sessions_job.main(["--settings", str(settings_path), *window]) == 0
    subject = next(
        subject.uid for subject in subjects(hub).values() if subject.type == "root" and subject.scope == "shared"
    )
    with closing(queue.open_db(hub)) as db:
        day, following = sorted(queue.due(db, -1), key=lambda source: source.path)
        records = [
            Record(
                subject, date(2026, 10, 29), "decision", f"{words}.", words, day.source_id, day.version, topic="Plants"
            )
            for words in (private, kept)
        ]
        assert publish(hub, db, day, records) == PublishResult("landed", committed=True)
        assert private in following.context
    assert queue.reopen(hub, following.source_id, following.version, ["bad_reply"], context="Read it as a yes.")
    assert queue.reopen(hub, day.source_id, day.version, [record_id(records[1])])

    assert _withhold(settings_path, "--turn", "private") == 0
    assert sessions_job.main(["--settings", str(settings_path), *window]) == 0
    assert [line.split(" ")[1] for _, line, _ in cited_lines(hub)] == [record_id(records[1])]
    with closing(queue.open_db(hub)) as db:
        waiting = queue.due(db, -1)
        assert day.version in {source.version for source in waiting} and len(waiting) == 3
        for source in waiting:
            text = versions.cited_text(hub, source)
            assert text is not None and private not in text and private not in source.context
            assert ("Read it as a yes." in source.context) is (source.version == following.version)
    settled = git(hub.root, "rev-parse", "HEAD")
    assert sessions_job.main(["--settings", str(settings_path), *window]) == 0
    assert git(hub.root, "rev-parse", "HEAD") == settled


def test_withholding_a_turn_leaves_every_other_turn_as_it_was_filed(hub: Settings) -> None:
    turns = ["We will sell the northern greenhouse", "We will plant the ferns in the spring", "Order more pots"]
    file = hub.root / DESKTOP_DAY
    file.parent.mkdir(parents=True)

    def write(*blocks: str) -> queue.Source:
        file.write_text("---\ntitle: Plants\n---\n" + "".join(blocks))
        commit_path(hub, file)
        version = queue.file_version(file)
        return queue.Source("session:plants", version, "session", DESKTOP_DAY, "shared", datetime.now(UTC))

    first, other, later = (render_turn("09:00", "owner", text, turn_id(text)) for text in turns)
    source = write(first, other)
    subject = next(root.uid for root in subjects(hub).values() if root.type == "root" and root.scope == "shared")
    with closing(queue.open_db(hub)) as db:
        queue.enqueue(db, source)
        records = [
            Record(
                subject,
                date(2026, 10, 29),
                "decision",
                f"{text}.",
                text,
                source.source_id,
                source.version,
                topic="Plants",
            )
            for text in turns[:2]
        ]
        assert publish(hub, db, source, records).code == "landed"
    marker = render_turn("09:00", "withheld", WITHHELD_BY_REQUEST, turn_id(turns[0]))
    write(marker, other.replace("ferns", "palms"), later)

    assert drop_withheld(hub, {source.source_id: DESKTOP_DAY}) == 1
    assert [line.split(" ")[1] for _, line, _ in cited_lines(hub)] == [record_id(records[1])]
    text = versions.cited_text(hub, source)
    assert text is not None and turns[0] not in text and turns[1] in text and turns[2] not in text


@pytest.mark.parametrize("was_queued", [True, False])
def test_a_marked_desktop_day_outside_the_window_is_offered_only_when_the_queue_had_it(
    hub: Settings, settings_path: Path, export_path: Path, desktop_exports: Path, was_queued: bool
) -> None:
    private = "example private wording"
    fields = {"source": "gui", "user_id": f"uid:{DESKTOP_UID}"}
    _export(export_path)
    _export(desktop_exports, _session("desktop-owner", _message("private", "user", private), **fields))
    assert _run(settings_path, *(() if was_queued else ("--offer", "none"))) == 0
    assert _withhold(settings_path, "--turn", "private") == 0
    assert sessions_job.main(["--settings", str(settings_path), "--since", "2026-11-05", "--until", "2026-11-05"]) == 0
    file = hub.root / DESKTOP_DAY
    assert private not in file.read_text()
    assert (queue.file_version(file) in {row[3] for row in _versions(hub)}) is was_queued


@pytest.mark.usefixtures("desktop_exports")
def test_a_failed_desktop_export_still_allows_withholding_the_latest_telegram_turn(
    hub: Settings,
    settings_path: Path,
    export_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _export(export_path, _session("chat-owner", _message("telegram", "user", "Owner's Telegram message.")))
    monkeypatch.setattr(
        session_capture_export, "run_process", lambda *_args: CommandResult("", "display export failed", 1, 0)
    )
    assert _withhold(settings_path, "--latest-owner-turn") == 0
    assert capsys.readouterr() == (
        f"hub-sessions: session chat-owner, day 2026-10-29, turn {turn_id('telegram')} marked for withholding\n",
        "",
    )
    assert json.loads((hub.state / "session-withholds.json").read_text()) == [
        {"session": "chat-owner", "day": "2026-10-29", "uid": "telegram"},
    ]


def test_a_mark_rewrites_and_offers_an_already_committed_day_outside_the_window(
    hub: Settings, settings_path: Path, export_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    words = "example full turn"
    quote = "example quoted part"
    paste = "example pasted part"
    other = "neighboring words"
    _export(
        export_path,
        _session(
            "chat-owner",
            _message("filed", "user", f'{words}\n<pasted_content id="p">{paste}</pasted_content id="p">', quoted=quote),
            _message("keep", "assistant", other),
        ),
    )
    assert _run(settings_path) == 0
    old = _versions(hub)[-1]
    old_commit = git(hub.root, "rev-parse", "HEAD").strip()
    assert _withhold(settings_path, "--turn", "filed") == 0
    capsys.readouterr()
    _export(export_path)

    assert sessions_job.main(["--settings", str(settings_path), "--since", "2026-11-01", "--until", "2026-11-01"]) == 0
    assert capsys.readouterr() == ("", "")
    current = git(hub.root, "show", f"HEAD:{FIRST_DAY}")
    prior = git(hub.root, "show", f"{old_commit}:{FIRST_DAY}")
    for part in (words, quote, paste):
        assert part in prior and part not in current
    assert "withheld:" in current and other in current
    new = _versions(hub)[-1]
    assert new[:3] == old[:3] and new[3:5] != old[3:5]
    assert new[3] == queue.file_version(hub.root / FIRST_DAY)


def test_withholding_an_unknown_turn_reports_one_line_and_writes_no_state(
    hub: Settings, settings_path: Path, export_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _export(export_path, _session("chat-owner", _message("existing", "user", "An eligible message")))
    before = set(hub.state.iterdir())
    assert _withhold(settings_path, "--turn", "missing-turn") != 0
    out, err = capsys.readouterr()
    (line,) = out.splitlines()
    assert "no eligible turn" in line and "missing-turn" not in line and not err
    assert set(hub.state.iterdir()) == before


@pytest.mark.parametrize("already_filed", [False, True])
def test_failed_commit_restores_the_day_and_retries(
    hub: Settings, settings_path: Path, export_path: Path, capsys: pytest.CaptureFixture[str], already_filed: bool
) -> None:
    capsys.readouterr()
    first = _message("first", "user", "Before the change")
    if already_filed:
        _export(export_path, _session("chat-owner", first))
        assert _run(settings_path) == 0
    path = hub.root / FIRST_DAY
    before = path.read_bytes() if already_filed else None
    head = git(hub.root, "rev-parse", "HEAD")
    hook = hub.root / ".git/hooks/pre-commit"
    _executable(hook, "#!/bin/sh\necho 'fixture private text' >&2\nexit 1\n")
    _export(export_path, _session("chat-owner", first, _message("new", "assistant", "Added reply")))
    assert _run(settings_path) == 1
    assert capsys.readouterr() == (f"hub-sessions: {FIRST_DAY} was not committed: capture commit failed\n", "")
    assert git(hub.root, "status", "--porcelain") == ""
    assert git(hub.root, "rev-parse", "HEAD") == head
    assert (path.read_bytes() if path.exists() else None) == before
    assert len(_versions(hub)) == int(already_filed)
    hook.unlink()
    assert _run(settings_path) == 0 and capsys.readouterr() == ("", "")
    assert "Added reply" in path.read_text()
    assert len(_versions(hub)) == int(already_filed) + 1


def test_a_desktop_day_is_not_offered_while_its_withholding_cannot_be_committed(
    hub: Settings, settings_path: Path, export_path: Path, desktop_exports: Path
) -> None:
    private = "example private wording"
    desktop = {"source": "gui", "user_id": f"uid:{DESKTOP_UID}"}
    _export(export_path)
    turns = [_message("private", "user", private), _message("next", "user", "A second day.", "2026-10-30T15:00:00")]
    _export(desktop_exports, _session("desktop-owner", *turns, **desktop))
    assert _run(settings_path, "--offer", "none") == 0
    assert _withhold(settings_path, "--turn", "private") == 0
    hook = hub.root / ".git/hooks/pre-commit"
    _executable(hook, "#!/bin/sh\nexit 1\n")
    assert _run(settings_path) == 1
    file = hub.root / DESKTOP_DAY
    assert private in file.read_text()
    assert [row[2] for row in _versions(hub)] == [DESKTOP_DAY.replace("/29/", "/30/")]
    assert private not in _versions(hub)[0][5]
    hook.unlink()
    assert _run(settings_path) == 0
    assert private not in file.read_text() and queue.file_version(file) in {row[3] for row in _versions(hub)}


def test_capture_leaves_an_unstaged_session_day_out_of_the_commit(
    hub: Settings, settings_path: Path, export_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    first = _message("first", "user", "Original session wording")
    _export(export_path, _session("chat-owner", first))
    assert _run(settings_path) == 0
    capsys.readouterr()
    path = hub.root / FIRST_DAY
    head = git(hub.root, "rev-parse", "HEAD")
    edited = path.read_text().replace("Original session wording", "Local edit to preserve")
    path.write_text(edited)
    _export(export_path, _session("chat-owner", first, _message("second", "assistant", "New exported reply")))

    assert _run(settings_path) == 1
    assert f"{FIRST_DAY} has uncommitted changes" in capsys.readouterr().out
    assert path.read_text() == edited
    assert git(hub.root, "rev-parse", "HEAD") == head


def test_failed_offer_retries_from_committed_files_without_an_export(
    hub: Settings,
    settings_path: Path,
    export_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    capsys.readouterr()
    _export(export_path, _session("chat-owner", _message("first", "user", "Offer me")))
    legacy = hub.root / "raw/session-days/2026/10/29/hermes-other.md"
    legacy.parent.mkdir(parents=True)
    legacy.write_text("---\ntype: session-day\n---\nSomeone else's capture\n")
    git(hub.root, "add", str(legacy))
    git(hub.root, "commit", "-qm", "legacy capture")
    with monkeypatch.context() as patch:
        patch.setattr(sessions_job.offers, "offer", lambda *_args: "fixture private text")
        assert _run(settings_path) == 1
    assert capsys.readouterr() == ("hub-sessions: session days could not be queued\n", "")
    assert (hub.root / FIRST_DAY).exists() and _versions(hub) == []
    head = git(hub.root, "rev-parse", "HEAD")
    export_path.write_text("fixture invalid JSONL with private text")
    assert _run(settings_path) == 1
    assert capsys.readouterr() == ("hub-sessions: Hermes session export returned invalid JSONL or timestamps\n", "")
    assert git(hub.root, "rev-parse", "HEAD") == head
    assert [row[2] for row in _versions(hub)] == [FIRST_DAY]


@pytest.mark.parametrize("previous_version", [False, True])
def test_unoffered_commit_is_retried_after_its_day_ages_out(
    hub: Settings,
    settings_path: Path,
    export_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    previous_version: bool,
) -> None:
    capsys.readouterr()
    first = _message("first", "user", "Older turn")
    if previous_version:
        _export(export_path, _session("chat-owner", first))
        assert _run(settings_path) == 0
    second = _message("second", "assistant", "A later reply")
    _export(export_path, _session("chat-owner", first, second))
    with monkeypatch.context() as patch:
        patch.setattr(sessions_job.offers, "offer", lambda *_args: "queue offline")
        assert _run(settings_path) == 1
    assert "session days could not be queued" in capsys.readouterr().out
    assert len(_versions(hub)) == int(previous_version)

    _export(export_path)

    class FollowingMorning(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 11, 5, 11, 20, tzinfo=UTC).astimezone(tz)

    monkeypatch.setattr(sessions_job, "datetime", FollowingMorning)
    assert sessions_job.main(["--settings", str(settings_path)]) == 0
    assert capsys.readouterr() == ("", "")
    versions = _versions(hub)
    assert len(versions) == 1 + int(previous_version)
    assert versions[-1][2:4] == (FIRST_DAY, queue.file_version(hub.root / FIRST_DAY))


def test_reports_unverified_routing_and_still_files_the_verified_reset(
    hub: Settings,
    settings_path: Path,
    export_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    capsys.readouterr()
    reset = _session("fresh", _message("ask", "user", "Fresh request"), parent_session_id="old", reset_from="old")
    refused = _session("moved", _message("foreign", "user", "Unverified history"))
    _export(export_path, reset, refused)
    export_path.with_suffix(".refused").write_text("hub-sessions export: unverified routing for moved\n")
    assert _run(settings_path) == 1
    assert capsys.readouterr() == (
        "hub-sessions: session moved was omitted because transcript routing could not be verified\n",
        "",
    )
    (version,) = _versions(hub)
    assert version[1:3] == ("session:hermes:fresh:2026-10-29", "raw/session-days/2026/10/29/hermes-fresh.md")
    assert "Fresh request" in (hub.root / version[2]).read_text()


@pytest.mark.parametrize("missing_receipt", [False, True], ids=["routine", "missing-receipt"])
def test_capture_skips_mirrors_and_files_an_unreceipted_steer_without_reporting_it(
    hub: Settings,
    settings_path: Path,
    export_path: Path,
    plugin,
    missing_receipt: bool,
    capsys: pytest.CaptureFixture[str],
) -> None:
    parser, invoke, store, _ = plugin
    scheduled = "Scheduled words"
    steer = "Steered words"
    unknown = "Words without a receipt"
    store.transcripts["tip"] = (
        _row("root", 1, "user", "Dana's fixture-private-value"),
        _row("tip", 3, "assistant", "Garden's reply"),
        _row("tip", 4, "user", f"[Cron delivery: Evening note]\n{scheduled}", platform_message_id=None),
        _row("tip", 5, "user", _busy_text("5", steer, user="202"), platform_message_id=None, display_kind="steer"),
        _row("tip", 6, "user", f"[Cron delivery: Test job]\n{scheduled}", platform_message_id=None),
    )
    if missing_receipt:
        store.transcripts["tip"] += (_row("tip", 7, "user", unknown),)

    capsys.readouterr()
    invoke(parser.parse_args(EXPORT_ARGS))
    exported, err = capsys.readouterr()
    assert not err and all(text not in exported for text in (scheduled, steer, unknown))
    export_path.write_text(exported)

    expected = "hub-sessions: session root, day 2026-10-29: routing unverified for 1 turn\n" if missing_receipt else ""
    assert _run(settings_path, "--dry-run") == int(missing_receipt)
    assert capsys.readouterr() == (expected, "")
    assert _run(settings_path) == int(missing_receipt)
    assert capsys.readouterr() == (expected, "")
    filed = git(hub.root, "show", f"HEAD:{FIRST_DAY.replace('chat-owner', 'root')}")
    assert "Dana's [redacted]" in filed and "Garden's reply" in filed
    assert filed.count(" unattributed: [id ") == (2 if missing_receipt else 1)
    assert all(text not in filed for text in (scheduled, steer, unknown))


def test_capture_replaces_clarify_markers_in_place_and_offers_the_corrected_day_once(
    hub: Settings, settings_path: Path, export_path: Path, plugin, capsys: pytest.CaptureFixture[str]
) -> None:
    parser, invoke, store, _ = plugin
    answer = "Use the second option."
    reply = "I'll go with the second option."
    wrapped = _busy_text("5", answer)
    store.results["root:0"].result["result"]["messages"].extend(
        [
            {"role": "user", "display_kind": "steer", "content": wrapped},
            {"role": "assistant", "message_uid": "msg-6", "content": reply},
        ]
    )
    store.admit("tip", "7", "Later owner turn", timestamp=AT + 3)
    store.transcripts["tip"] = (
        _row("root", 1, "user", "Dana's fixture-private-value"),
        _row("tip", 5, "user", wrapped, display_kind="steer", platform_message_id=None, timestamp=AT + 1),
        _row("tip", 6, "assistant", reply, timestamp=AT + 2),
        _row("tip", 7, "user", "Later owner turn"),
    )

    invoke(parser.parse_args(EXPORT_ARGS))
    exported, err = capsys.readouterr()
    assert not err
    session = json.loads(exported)
    # Seed the day with the markers the old exporter produced for these same transcript rows.
    for message, reason in zip(session["messages"][1:3], ("unreceipted_steer", "unverified_routing"), strict=True):
        message.pop("content")
        message.pop("platform_message_id")
        message["reason"] = reason
    _export(export_path, session)
    assert _run(settings_path) == 0 and capsys.readouterr() == ("", "")
    path = hub.root / FIRST_DAY.replace("chat-owner", "root")
    before = path.read_text()
    assert before.count(" unattributed: [id ") == 2 and answer not in before and reply not in before

    export_path.write_text(exported)
    assert _run(settings_path) == 0 and capsys.readouterr() == ("", "")
    after = path.read_text()
    ids = [turn_id(uid) for uid in ("msg-1", "msg-5", "msg-6", "msg-7")]
    assert [match["identifier"] for match in TURN_ID.finditer(after)] == ids
    assert " unattributed: [id " not in after
    assert f"owner: [id {ids[1]}]\n> {answer}" in after
    assert f"agent: [id {ids[2]}]\n> {reply}" in after
    versions = _versions(hub)
    assert len(versions) == 2 and versions[0][1:3] == versions[1][1:3]
    head = git(hub.root, "rev-parse", "HEAD")
    assert _run(settings_path) == 0 and capsys.readouterr() == ("", "")
    assert git(hub.root, "rev-parse", "HEAD") == head and _versions(hub) == versions


def test_capture_recovers_compacted_originals_once_and_appends_them_to_their_day(
    hub: Settings, settings_path: Path, export_path: Path, plugin, capsys: pytest.CaptureFixture[str]
) -> None:
    parser, invoke, store, _ = plugin
    later = _row("tip", 40, "user", "Already filed turn", timestamp=AT + 3600, visibility="archived")
    store.admit("tip", "40", "Already filed turn", timestamp=later.timestamp)
    store.transcripts["tip"] = (later,)
    invoke(parser.parse_args(EXPORT_ARGS))
    exported, err = capsys.readouterr()
    assert not err
    export_path.write_text(exported)
    assert _run(settings_path) == 0 and capsys.readouterr() == ("", "")
    path = hub.root / FIRST_DAY.replace("chat-owner", "root")
    before = path.read_bytes()

    request = "Which date looks better?"
    answer = "Use the earlier date."
    reply = "I'll use the earlier date."
    wrapped = _busy_text("28", answer)
    store.admit("root", "27", request)
    store.results["root:1"].result["result"]["messages"] = [
        {"role": "user", "display_kind": "steer", "content": wrapped},
        {"role": "assistant", "message_uid": "msg-29", "content": reply},
    ]
    store.transcripts["tip"] = (
        _row("root", 27, "user", request, visibility="rewound"),
        _row(
            "root",
            28,
            "user",
            wrapped,
            platform_message_id=None,
            display_kind="steer",
            timestamp=AT + 1,
            visibility="rewound",
        ),
        _row("root", 29, "assistant", reply, timestamp=AT + 2, visibility="rewound"),
        _row("root", 30, "user", "[CONTEXT COMPACTION — REFERENCE ONLY]\nAn injected summary", compressed_summary=True),
        _row("root", 31, "user", wrapped, platform_message_id=None, message_uid="msg-28", visibility="archived"),
        _row("root", 32, "user", answer, platform_message_id=None, message_uid="msg-28", visibility="archived"),
        _row("tip", 33, "assistant", "Later copy of the reply", message_uid="msg-29", timestamp=AT + 80000),
        _row("tip", 34, "user", "Mirrored scheduled delivery", platform_message_id=None),
        later,
    )
    invoke(parser.parse_args(EXPORT_ARGS))
    exported, err = capsys.readouterr()
    assert not err
    messages = json.loads(exported)["messages"]
    assert [(message["uid"], message["content"], message["timestamp"]) for message in messages] == [
        ("msg-27", request, AT),
        ("msg-28", answer, AT + 1),
        ("msg-29", reply, AT + 2),
        ("msg-40", "Already filed turn", later.timestamp),
    ]
    assert messages[1]["role"] == "user" and messages[1]["platform_message_id"] == "28"

    export_path.write_text(exported)
    assert _run(settings_path) == 0 and capsys.readouterr() == ("", "")
    after = path.read_bytes()
    assert after.startswith(before)
    assert [match["identifier"] for match in TURN_ID.finditer(after.decode())] == [
        turn_id(f"msg-{row}") for row in (40, 27, 28, 29)
    ]
    assert all(
        f"### 20:00 {speaker}: [id {turn_id(uid)}]\n> {words}" in after.decode()
        for speaker, uid, words in (
            ("owner", "msg-27", request),
            ("owner", "msg-28", answer),
            ("agent", "msg-29", reply),
        )
    )
    versions = _versions(hub)
    assert len(versions) == 2
    head = git(hub.root, "rev-parse", "HEAD")
    assert _run(settings_path) == 0 and capsys.readouterr() == ("", "")
    assert path.read_bytes() == after and git(hub.root, "rev-parse", "HEAD") == head and _versions(hub) == versions


def test_unverified_owner_rows_report_per_local_day_and_a_held_reply_stays_quiet(
    hub: Settings, settings_path: Path, export_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    secret = "source text of the unverified rows"
    _export(
        export_path,
        _session(
            "chat-owner",
            _message("ask", "user", "Ordinary owner request"),
            _message(
                "steer",
                "user",
                secret,
                "2026-10-30T03:59:59.500",
                platform_message_id=None,
                reason="unreceipted_steer",
                quoted=secret,
            ),
            _message("reply", "assistant", "Verified reply"),
            _message("unknown-reply", "assistant", secret, reason="unverified_routing"),
            _message("next", "user", secret, "2026-10-30T04:00:00.125", reason="unverified_routing"),
        ),
    )

    assert _run(settings_path) == 1
    assert capsys.readouterr() == (
        "hub-sessions: session chat-owner, day 2026-10-30: routing unverified for 1 turn\n",
        "",
    )
    first = git(hub.root, "show", f"HEAD:{FIRST_DAY}")
    second = git(hub.root, "show", f"HEAD:{NEXT_DAY}")
    assert "Ordinary owner request" in first and "Verified reply" in first
    assert first.count(" unattributed: [id ") == 2 and second.count(" unattributed: [id ") == 1
    assert secret not in first + second
    assert {row[2] for row in _versions(hub)} == {FIRST_DAY, NEXT_DAY}

    _export(export_path, _session("chat-owner", _message("unknown-reply", "assistant", "Settled reply")))
    assert _run(settings_path) == 0 and capsys.readouterr() == ("", "")
    updated = git(hub.root, "show", f"HEAD:{FIRST_DAY}")
    assert "Ordinary owner request" in updated and "Settled reply" in updated
    assert updated.count(" unattributed: [id ") == 1
    assert _run(settings_path) == 0 and capsys.readouterr() == ("", "")
    assert len(_versions(hub)) == 3


def test_routing_alert_reports_an_unverified_turn_once_when_it_is_filed(
    hub: Settings, settings_path: Path, export_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    capsys.readouterr()
    marker = _message("unknown", "user", "", reason="unverified_routing")
    alert = ("hub-sessions: session chat-owner, day 2026-10-29: routing unverified for 1 turn\n", "")
    _export(export_path, _session("chat-owner", marker))
    assert _run(settings_path) == 1 and capsys.readouterr() == alert
    assert _run(settings_path) == 0 and capsys.readouterr() == ("", "")
    assert _run(settings_path, "--dry-run") == 1 and capsys.readouterr() == alert

    _export(export_path, _session("chat-owner", marker, _message("new", "assistant", "New reply")))
    assert _run(settings_path) == 0 and capsys.readouterr() == ("", "")
    assert len(_versions(hub)) == 2

    second = _message("unknown-2", "user", "", reason="unverified_routing")
    _export(export_path, _session("chat-owner", marker, _message("new", "assistant", "New reply"), second))
    assert _run(settings_path) == 1 and capsys.readouterr() == alert
    assert _run(settings_path) == 0 and capsys.readouterr() == ("", "")


def test_a_day_left_unqueued_is_offered_again_without_a_second_routing_alert(
    hub: Settings,
    settings_path: Path,
    export_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    capsys.readouterr()
    _export(export_path, _session("chat-owner", _message("unknown", "user", "", reason="unverified_routing")))
    with monkeypatch.context() as patch:
        patch.setattr(sessions_job.offers, "offer", lambda *_args: "queue offline")
        assert _run(settings_path) == 1
    capsys.readouterr()
    head = git(hub.root, "rev-parse", "HEAD")
    assert (hub.root / FIRST_DAY).is_file() and _versions(hub) == []

    assert _run(settings_path) == 0 and capsys.readouterr() == ("", "")
    assert git(hub.root, "rev-parse", "HEAD") == head
    assert len(_versions(hub)) == 1
    assert _run(settings_path) == 0 and capsys.readouterr() == ("", "")


def test_a_steer_without_proof_can_be_named_but_is_ineligible_as_latest_owner_turn(
    hub: Settings, settings_path: Path, export_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    uid = "steer"
    identifier = turn_id(uid)
    _export(
        export_path,
        _session("chat-owner", _message(uid, "user", "", platform_message_id=None, reason="unreceipted_steer")),
    )

    assert _withhold(settings_path, "--latest-owner-turn") == 1
    assert capsys.readouterr() == ("hub-sessions: no eligible owner turn was found\n", "")
    assert _withhold(settings_path, "--turn", identifier) == 0
    assert capsys.readouterr() == (
        f"hub-sessions: session chat-owner, day 2026-10-29, turn {identifier} marked for withholding\n",
        "",
    )
    assert json.loads((hub.state / "session-withholds.json").read_text()) == [
        {"session": "chat-owner", "day": "2026-10-29", "uid": uid},
    ]
    assert _run(settings_path) == 0 and capsys.readouterr() == ("", "")
    assert f"withheld: [id {identifier}]" in git(hub.root, "show", f"HEAD:{FIRST_DAY}")


def test_entry_dry_run_reads_the_export_with_no_capture_queue_or_lock(
    hub: Settings, settings_path: Path, export_path: Path
) -> None:
    _export(export_path, _session("chat-owner", _message("first", "user", "Dry run turn")))
    head = git(hub.root, "rev-parse", "HEAD")
    state = {path.relative_to(hub.state): path.read_bytes() for path in hub.state.iterdir() if path.is_file()}
    script = Path(__file__).resolve().parents[1] / "profile/scripts/hub-sessions.sh"
    result = subprocess.run(
        [str(script), "--settings", str(settings_path), *WINDOW, "--dry-run"],
        env={**os.environ, "HUB_CORE": str(script.parents[2])},
        capture_output=True,
        text=True,
        check=False,
    )
    assert (result.returncode, result.stdout, result.stderr) == (0, "", "")
    assert not (hub.root / "raw/session-days").exists()
    assert state == {path.relative_to(hub.state): path.read_bytes() for path in hub.state.iterdir() if path.is_file()}
    assert git(hub.root, "rev-parse", "HEAD") == head


def test_default_window_covers_seven_local_days_across_a_clock_change(
    hub: Settings,
    settings_path: Path,
    export_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    capsys.readouterr()

    class FixedClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 11, 4, 0, 30, tzinfo=UTC).astimezone(tz)

    monkeypatch.setattr(sessions_job, "datetime", FixedClock)
    _export(
        export_path,
        _session(
            "chat-owner",
            _message("early", "user", "One second too early", "2026-10-28T03:59:59"),
            _message("first", "user", "Start of the first local day", "2026-10-28T04:00:00"),
            _message("last", "user", "End of the last local day", "2026-11-04T04:59:59"),
            _message("late", "user", "One second too late", "2026-11-04T05:00:00"),
        ),
    )
    assert sessions_job.main(["--settings", str(settings_path)]) == 0
    assert capsys.readouterr() == ("", "")
    assert [row[2] for row in _versions(hub)] == [
        "raw/session-days/2026/10/28/hermes-chat-owner.md",
        "raw/session-days/2026/11/03/hermes-chat-owner.md",
    ]


@pytest.mark.parametrize(
    "old,new,problem",
    [
        ("[sessions]", "[other]", "configure [sessions]"),
        ('"source-profile"', '"../another"', "sessions.profile"),
        ('"telegram"', '"slack"', "sessions.platform"),
        ('["101"]', "[]", "sessions.owner_user_ids"),
        ('["202"]', "[]", "sessions.excluded_user_ids"),
        ('["101"]', '["  "]', "sessions.owner_user_ids"),
        ('["101"]', '["@owner"]', "sessions.owner_user_ids"),
        ('["202"]', '["<verified-guide-id>"]', "sessions.excluded_user_ids"),
        ('["202"]', "[202]", "sessions.excluded_user_ids"),
        ('["202"]', '["101"]', "must be disjoint"),
    ],
)
def test_bad_configuration_exits_with_one_problem_line(
    settings_path: Path, old: str, new: str, problem: str, capsys: pytest.CaptureFixture[str]
) -> None:
    settings_path.write_text(settings_path.read_text() + SETTINGS.replace(old, new))
    assert _run(settings_path) == 1
    out, err = capsys.readouterr()
    (line,) = out.splitlines()
    assert line.startswith("hub-sessions: ") and problem in line and not err
