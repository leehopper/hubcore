from __future__ import annotations

from pathlib import Path

import pytest
from slack_fixtures import check, config_at

from hubhost.intake_allowlist import load_allowlist, read_allowlist


def test_shared_allowlist_keeps_coverage_and_channel_labels(tmp_path: Path) -> None:
    (tmp_path / "garden").mkdir()
    (tmp_path / "capture").mkdir(exist_ok=True)
    (tmp_path / "capture/channels.md").write_text(
        "## pin\nCPIN123 # example-topic (notes)\nCPIN123 # duplicate\n@invalid\n"
        "## block\nCBLOCK123\n## dm\nD12345\n## personal-filter\nChoir time # comment\n"
        "## unknown\nCIGNORED\n"
    )
    check(
        load_allowlist(config_at(tmp_path)),
        {
            "pin": ["CPIN123"],
            "block": ["CBLOCK123"],
            "dm": ["D12345"],
            "personal-filter": ["choir time"],
        },
    )
    check(read_allowlist(config_at(tmp_path)).names, {"CPIN123": "example-topic"})


def test_missing_profile_allowlist_cannot_drop_an_existing_block(tmp_path: Path) -> None:
    (tmp_path / "garden").mkdir()
    (tmp_path / "garden/channels.md").write_text("## block\nCBLOCK123\n")

    with pytest.raises(FileNotFoundError):
        read_allowlist(config_at(tmp_path))
