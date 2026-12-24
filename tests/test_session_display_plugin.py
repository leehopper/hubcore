"""Check display export and the redaction CLI against an isolated persistence fixture."""

from __future__ import annotations

import io
import json
import sys
from dataclasses import make_dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from test_sessions_plugin import AT, _row
from test_sessions_plugin import plugin as plugin

from hubcore.settings import HermesSessions
from hubhost import session_capture_export
from hubhost.process import CommandResult
from hubhost.session_capture import TURN_ID, day_path, hermes_sessions, plan_recaptures, plan_writes
from hubhost.session_capture_export import ExportProfile
from hubhost.session_days import turn_id


def test_display_export_recovers_archived_ids_and_keeps_resume_root(
    plugin, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    parser, invoke, store, homes = plugin
    archived = object()
    monkeypatch.setattr(sys.modules["persistence_assembly"], "store_location", lambda _scope: None, raising=False)
    persistence = sys.modules["persistence"]
    monkeypatch.setattr(persistence, "RowVisibility", SimpleNamespace(COMPACTION_ARCHIVED=archived), raising=False)

    root, tip = store.records["root"], store.records["tip"]
    for row in (root, tip):
        row.source = "slack"
        row.title = "Fixture title"
    reads = []
    rows = [
        _row("root", 1, "user", "A fixture-private-value.", message_uid="durable", visibility=archived),
        _row("root", 2, "user", "A fixture-private-value.", message_uid="durable", platform_message_id=None),
        _row("root", 3, "user", "An earlier receipt.", visibility=archived),
        _row("root", 4, "user", "An earlier receipt.", platform_message_id=None),
        _row("tip", 5, "assistant", [{"type": "text", "text": "Reply."}, {"type": "image", "data": "omitted"}]),
        _row("tip", 6, "tool", "Tool output."),
    ]
    row_type = make_dataclass("TranscriptFixture", list(vars(rows[0])))
    transcript = tuple(row_type(**vars(row)) for row in rows)

    def read(session, options):
        reads.append((session, options.view, options.include_lineage))
        if options.view == "display":
            assert session == "tip" and options.include_lineage
            return tuple(row for row in transcript if row.visibility is not archived)
        return tuple(row for row in transcript if row.session_id == session)

    def search(*, sources, window):
        assert sources == ("slack",) and window.limit is None
        return [SimpleNamespace(session=root, last_active=AT - 1), SimpleNamespace(session=tip, last_active=AT)]

    store.sessions.search_sessions = search
    store.messages.read_transcript = read
    stamp = datetime.fromtimestamp(AT, UTC)
    invoke(
        parser.parse_args(
            [
                "display",
                "--profile",
                "source-profile",
                "--since",
                stamp.isoformat(),
                "--source",
                "slack",
            ]
        )
    )
    assert len(homes) == 1
    assert reads == [("tip", "display", True), ("root", "all", False), ("tip", "all", False)]
    output = capsys.readouterr().out
    rendered = json.loads(output)
    assert rendered["id"] == "root" and rendered["lineage_ids"] == ["root", "tip"]
    assert [(row["uid"], row["platform_message_id"]) for row in rendered["messages"]] == [
        ("durable", "1"),
        ("msg-4", "3"),
        ("msg-5", None),
    ]
    assert rendered["messages"][0]["content"] == "A [redacted]."
    assert rendered["messages"][2]["content"] == [{"type": "text", "text": "Reply."}]


def test_redact_command_keeps_batch_order_and_fails_closed(
    plugin, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    parser, invoke, _, homes = plugin
    args = parser.parse_args(["redact"])
    monkeypatch.setattr(sys, "stdin", io.StringIO('["fixture-private-value", "plain", ""]'))
    invoke(args)
    assert json.loads(capsys.readouterr().out) == ["[redacted]", "plain", ""]
    monkeypatch.setattr(sys, "stdin", io.StringIO('["fixture-private-value",0]'))
    with pytest.raises(SystemExit, match="could not redact the text batch"):
        invoke(args)
    assert capsys.readouterr().out == "" and not homes


@pytest.mark.parametrize(
    ("case", "expected"),
    [
        ("archived-copy", (101, 102, 103)),
        ("later-copy", ()),
        ("undo", ()),
        ("missing-delivery-id", (118,)),
        ("missing-replies", (104, 105)),
        ("no-compaction", ()),
    ],
)
def test_session_capture_recovers_only_compaction_losses(
    case: str,
    expected: tuple[int, ...],
    plugin,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    parser, invoke, store, _ = plugin
    active, archived, rewound = object(), object(), object()
    monkeypatch.setattr(sys.modules["persistence_assembly"], "store_location", lambda _scope: None, raising=False)
    monkeypatch.setattr(
        sys.modules["persistence"],
        "RowVisibility",
        SimpleNamespace(COMPACTION_ARCHIVED=archived, REWOUND=rewound),
        raising=False,
    )
    zone = ZoneInfo("America/New_York")
    first, last = date(2026, 10, 7), date(2026, 12, 3)
    local = case in {"undo", "missing-delivery-id"}
    source = "local" if local else "slack"
    session_id = "root" if local else "slack-D01"
    root, tip = store.records["root"], store.records["tip"]
    for record in (root, tip):
        record.source, record.title, record.chat_id = source, "Fixture", "D01"
        record.user_id = "uid:501" if local else "U01"
        record.rewind_count = 0

    def row(label, when, role="user", *, segment="root", **options):
        return _row(
            segment,
            label,
            role,
            "fixture-private-value",
            **{
                "timestamp": datetime.fromisoformat(when).replace(tzinfo=zone).timestamp(),
                "visibility": active,
                **options,
            },
        )

    if case == "archived-copy":
        rows = [
            row(106, "2026-10-07T16:15", visibility=archived),
            row(101, "2026-10-07T19:30", visibility=rewound),
            row(102, "2026-10-07T19:35", "assistant", visibility=rewound),
            row(103, "2026-10-07T19:40", visibility=rewound),
            row(107, "2026-10-07T16:15", platform_message_id=None),
            row(108, "2026-10-07T20:00", compressed_summary=True),
        ]
    elif case == "later-copy":
        rows = [
            row(109, "2026-11-10T17:35", "assistant", visibility=rewound),
            row(110, "2026-11-10T17:40", "assistant", visibility=rewound),
            row(111, "2026-11-11T08:00", compressed_summary=True),
            row(112, "2026-11-11T08:01", "assistant", message_uid="msg-109"),
            row(113, "2026-11-11T08:02", "assistant", message_uid="msg-110"),
        ]
    elif case == "undo":
        root.rewind_count = 3
        rows = [
            row(114, "2026-11-23T12:25", visibility=rewound),
            row(115, "2026-11-23T12:30", "assistant", visibility=rewound),
            row(116, "2026-11-24T22:30", visibility=rewound),
            # A subsequent summary still cannot make an explicit rewind eligible.
            row(117, "2026-11-24T23:00", compressed_summary=True),
        ]
    elif case == "missing-delivery-id":
        rows = [
            row(118, "2026-12-01T15:30", visibility=rewound),
            row(119, "2026-12-01T15:35", compressed_summary=True),
            row(120, "2026-12-01T15:30", message_uid="msg-118", platform_message_id=None),
        ]
    elif case == "missing-replies":
        rows = [
            row(104, "2026-12-03T12:35", "assistant", visibility=rewound),
            row(105, "2026-12-03T12:40", "assistant", visibility=rewound),
            row(121, "2026-12-03T18:00", compressed_summary=True),
        ]
    else:
        rows = [
            row(1, "2026-12-03T12:00", visibility=rewound),
            row(2, "2026-12-03T13:00", segment="tip", compressed_summary=True),
        ]
    display = [row.id for row in rows if row.visibility is active]
    rows.append(row(122, "2026-12-03T20:00", segment="tip"))
    display.append(122)
    row_type = make_dataclass("TranscriptFixture", list(vars(rows[0])))
    transcript = tuple(row_type(**vars(item)) for item in rows)
    store.messages.read_transcript = lambda segment, read: tuple(
        item for item in transcript if (item.id in display if read.view == "display" else item.session_id == segment)
    )
    store.sessions.search_sessions = lambda **_: [SimpleNamespace(session=tip, last_active=rows[-1].timestamp)]

    profile = ExportProfile(Path("fixture-hermes"), None, "source-profile")
    config = HermesSessions(("desktop" if local else "slack",), ("U01",), 501)
    display_args = ["display", "--profile", profile.name, "--source", source]
    invoke(parser.parse_args(display_args))
    legacy_output = capsys.readouterr().out
    invoke(parser.parse_args([*display_args, "--include-compacted"]))
    output = capsys.readouterr().out
    fields = json.loads(output)
    recovered = fields.pop("compacted_messages", [])
    assert tuple(item["row_id"] for item in recovered) == expected
    assert fields == json.loads(legacy_output)
    if not expected:
        assert output == legacy_output
    if case == "archived-copy":
        assert fields["messages"][0]["platform_message_id"] == "106"

    def export(command, *_args):
        invoke(parser.parse_args(command[4:]))
        return CommandResult(capsys.readouterr().out, "", 0, 0)

    def apply(writes):
        for write in writes:
            file = tmp_path / write.path
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text(write.text, encoding="utf-8")

    monkeypatch.setattr(session_capture_export, "run_process", export)
    legacy = hermes_sessions(profile, config, zone, recapture=True, since=first)
    apply(plan_writes(tmp_path, legacy, first, last))
    baseline = {file: file.read_bytes() for file in tmp_path.rglob("*.md")}
    sessions = hermes_sessions(profile, config, zone, since=first)
    writes = plan_writes(tmp_path, sessions, first, last)
    by_id = {item.id: item for item in rows}
    expected_files = {}
    for label in expected:
        item = by_id[label]
        at = datetime.fromtimestamp(item.timestamp, zone)
        relative = day_path("hermes", session_id, at.date())
        expected_files.setdefault(relative, []).append((turn_id(item.message_uid, 0), at.strftime("%H:%M")))
    assert [write.path for write in writes] == list(expected_files)
    for write in writes:
        for (block, _), (identifier, clock) in zip(write.turns, expected_files[write.path], strict=True):
            assert TURN_ID.findall(block) == [identifier] and f"### {clock} " in block
            assert "[redacted]" in block
    apply(writes)
    assert all(file.read_bytes().startswith(before) for file, before in baseline.items())
    assert not plan_writes(tmp_path, sessions, first, last)
    assert not plan_recaptures(tmp_path, legacy, first, last)

    if case == "later-copy":
        # Even after the later copy disappears, the earlier original is already filed elsewhere.
        display.remove(112)
        sessions = hermes_sessions(profile, config, zone, since=first)
        assert any(turn.recovered for session in sessions for turn in session.turns)
        assert not plan_writes(tmp_path, sessions, first, last)
