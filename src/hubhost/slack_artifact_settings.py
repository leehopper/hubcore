"""Settings for collecting Slack file shares from the existing chat mirrors."""

from __future__ import annotations

import math
from dataclasses import dataclass
from pathlib import Path

from hubcore.settings import Settings, SettingsError
from hubhost.capture_settings import adapter_path, adapter_table, read_extraction_tools
from hubhost.extractor import ExtractionTools
from hubhost.slack_settings import SlackSettings, read_slack_settings

SECTION = "slack_artifacts"
BUDGET_SECONDS = 600


@dataclass(frozen=True)
class SlackArtifactSettings:
    slack: SlackSettings
    ledger: Path
    lock: Path
    drive_credentials: Path | None
    tools: ExtractionTools
    budget_seconds: float
    image_command: tuple[str, ...] = ()
    image_home: Path | None = None
    sips: Path | None = None


def read_slack_artifact_settings(settings: Settings) -> SlackArtifactSettings:
    slack = read_slack_settings(settings)
    table = adapter_table(settings.extra, SECTION)
    budget = table.get("budget_seconds", BUDGET_SECONDS)
    if isinstance(budget, bool) or not isinstance(budget, (int, float)) or not math.isfinite(budget) or budget < 0:
        raise SettingsError(f"[{SECTION}] budget_seconds: expected a finite nonnegative number")
    command = table.get("image_command", [])
    if not isinstance(command, list) or any(not isinstance(arg, str) for arg in command):
        raise SettingsError(f"[{SECTION}] image_command: expected a list of command arguments")
    if command and (not command[0] or sum(arg.count("{image}") for arg in command) != 1):
        raise SettingsError(f"[{SECTION}] image_command: supply a command with one {{image}} placeholder")
    credentials = adapter_path(table, "drive_credentials", SECTION)
    if credentials is None:
        credentials = adapter_path(adapter_table(settings.extra, "drive"), "credentials", "drive")
    return SlackArtifactSettings(
        slack=slack,
        ledger=adapter_path(table, "ledger", SECTION) or slack.ledger,
        lock=adapter_path(table, "lock", SECTION) or settings.state / "slack-artifact-fetch.lock",
        drive_credentials=credentials,
        tools=read_extraction_tools(settings),
        budget_seconds=budget,
        image_command=tuple(command),
        image_home=adapter_path(table, "image_home", SECTION),
        sips=adapter_path(table, "sips", SECTION),
    )
