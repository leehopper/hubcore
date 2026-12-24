from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
from slack_fixtures import check, config_at

from hubhost.slack_coverage import (
    channel_coverage,
    coverage_snapshot,
    coverage_warnings,
)

SCRIPTS = Path(__file__).resolve().parents[1] / "profile/scripts"
NOW = datetime(2026, 10, 30, 10, tzinfo=UTC)


def write_json(path: Path, data: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data))


def home_at(path: Path) -> Path:
    (path / "garden").mkdir(parents=True)
    (path / "capture").mkdir(exist_ok=True)
    (path / "capture/channels.md").write_text("## pin\n## block\n")
    return path


def test_every_seen_channel_has_one_explained_state(tmp_path: Path) -> None:
    home = home_at(tmp_path)
    (home / "capture").mkdir(exist_ok=True)
    (home / "capture/channels.md").write_text(
        "## pin\nCPENDING1 # wanted-updates\n## block\nCBLOCK1 # Too busy to capture\n"
    )
    write_json(
        home / "cache/intake/allowlist.json",
        {
            "detected": ["CEMPTY1", "CFAIL1", "CMIRROR1", "CBLOCK1", "CNEW1"],
            "adds": ["CNEW1"],
            "membership": ["CQUIET1", "CPROBE1"],
            "channel_probe_errors": {"CPROBE1": "conversations.history: missing_scope"},
            "dm_meta": {"CSECRETDM1": {"kind": "mpim"}},
        },
    )
    write_json(
        home / "cache/intake/source-tombstones.json",
        {
            "CGONE1": {"kind": "ch", "reason": "channel_not_found"},
        },
    )
    write_json(home / "slack/channels_cache_v2.json", [{"id": "CFAIL1", "name": "#beds"}])
    status = {
        "channels": {
            "CEMPTY1": {"reason": "read"},
            "CFAIL1": {"reason": "read_error", "error": "conversations.history: ratelimited"},
        }
    }
    rows = channel_coverage(config_at(home), ["CMIRROR1", "CBLOCK1", "CSECRETDM1"], status)
    snapshot = coverage_snapshot(rows)
    check(
        {cid: (r["state"], r["reason"]) for cid, r in snapshot.items()},
        {
            "CBLOCK1": ("excluded", "blocked"),
            "CEMPTY1": ("excluded", "no_eligible_messages"),
            "CFAIL1": ("fetch_failing", "read_error"),
            "CGONE1": ("excluded", "source_gone"),
            "CMIRROR1": ("mirrored", "mirror_present"),
            "CNEW1": ("excluded", "awaiting_first_fetch"),
            "CPENDING1": ("excluded", "not_attempted"),
            "CPROBE1": ("fetch_failing", "probe_error"),
            "CQUIET1": ("excluded", "outside_active_set"),
        },
    )
    check(snapshot["CBLOCK1"]["detail"], "Too busy to capture")
    text = "\n".join(coverage_warnings(rows, str))
    check("#beds (CFAIL1): read_error: conversations.history: ratelimited" in text, True)
    check("Repair the read, or ask the owner whether to exclude it." in text, True)
    check("CGONE1" in text or "CEMPTY1" in text, False)


def test_a_lane_failure_does_not_hide_behind_an_old_mirror(tmp_path: Path) -> None:
    home = home_at(tmp_path)
    write_json(home / "cache/intake/allowlist.json", {"detected": ["CBEDS1"]})
    rows = channel_coverage(config_at(home), ["CBEDS1"], {"state": "error", "detail": "network unavailable"})
    check([(row.state, row.detail) for row in rows], [("fetch_failing", "network unavailable")])


@pytest.mark.parametrize(
    "cache",
    [
        "cache/intake/allowlist.json",
        "cache/intake/source-tombstones.json",
        "slack/channels_cache_v2.json",
    ],
)
def test_unreadable_cache_records_unknown_coverage_without_exposing_channels(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    cache: str,
) -> None:
    home = home_at(tmp_path)
    (home / "capture").mkdir(exist_ok=True)
    (home / "capture/channels.md").write_text("## pin\nCBEDS1\n")
    unreadable = home / cache
    read_text = Path.read_text

    def read(path: Path, *args, **kwargs) -> str:
        if path == unreadable:
            raise PermissionError("cache cannot be read")
        return read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read)
    rows = channel_coverage(config_at(home), ["CBEDS1", "CSECRETDM1"], {})
    check(
        [(row.channel, row.state, row.reason) for row in rows],
        [("unknown", "fetch_failing", "coverage_unreadable")],
    )
    check(str(unreadable) in rows[0].detail and "PermissionError" in rows[0].detail, True)
    check("CSECRETDM1" in "\n".join(coverage_warnings(rows, str)), False)
