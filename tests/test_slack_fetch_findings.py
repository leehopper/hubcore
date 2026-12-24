from __future__ import annotations

from pathlib import Path

from slack_fixtures import check, config_at

from hubhost.slack_coverage import RunFacts, run_findings


def home_at(path: Path) -> Path:
    (path / "garden").mkdir(parents=True)
    (path / "capture").mkdir(exist_ok=True)
    (path / "capture/channels.md").write_text("## pin\nCPIN1 # wanted\n## block\n")
    return path


def test_healthy_run_has_no_findings(tmp_path: Path) -> None:
    home = home_at(tmp_path)
    status = {"state": "ok", "detail": "", "channels": {"CPIN1": {"reason": "read", "error": ""}}}
    check(run_findings(config_at(home), RunFacts(1, 1, (), status), str), [])


def test_zero_reads_frozen_mirrors_and_failing_channels_are_each_reported(tmp_path: Path) -> None:
    home = home_at(tmp_path)
    status = {
        "state": "error",
        "detail": "every allowlisted source read failed",
        "channels": {"CPIN1": {"reason": "read_error", "error": "channel_not_found"}},
    }
    lines = run_findings(config_at(home), RunFacts(0, 2, ("CPIN1", "D123"), status), str)
    check(len(lines), 3)
    check(lines[0].startswith("⚠ slack-fetch read zero sources (2 selected)"), True)
    check("CPIN1 and 1 DM conversation(s)" in lines[1], True)
    check("read_error: channel_not_found" in lines[2], True)


def test_a_frozen_watermark_stays_visible_until_the_thread_lands(tmp_path: Path) -> None:
    home = home_at(tmp_path)
    status = {"state": "ok", "detail": "", "channels": {}}
    frozen = run_findings(config_at(home), RunFacts(2, 2, ("COLD1",), status), str)
    check("mirror frozen" in frozen[0] and "COLD1" in frozen[0], True)
    check(run_findings(config_at(home), RunFacts(2, 2, (), status), str), [])
