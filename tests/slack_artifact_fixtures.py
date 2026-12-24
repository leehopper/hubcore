"""Synthetic settings and mirrors for the Slack share collector."""

from __future__ import annotations

from pathlib import Path

from slack_fixtures import AGENT_DM, FORMER_AGENT_DM, OWNER_ID, write_settings

from hubcore.settings import load
from hubhost.slack_artifact_settings import SlackArtifactSettings, read_slack_artifact_settings


def artifact_settings(home: Path, vault: Path | None = None) -> Path:
    home.mkdir(parents=True, exist_ok=True)
    path = write_settings(home, vault)
    with path.open("a") as stream:
        stream.write(
            f'agent_dm_id = "{AGENT_DM}"\nowner_user_id = "{OWNER_ID}"\n'
            f'historical_agent_dm_ids = ["{FORMER_AGENT_DM}"]\n'
            f'\n[slack_artifacts]\ndrive_credentials = "{home / "fixture-google.json"}"\n'
            'sips = "/usr/bin/sips"\n'
        )
    return path


def config_at(home: Path) -> SlackArtifactSettings:
    path = home / "hub.toml"
    return read_slack_artifact_settings(load(path if path.is_file() else artifact_settings(home)))
