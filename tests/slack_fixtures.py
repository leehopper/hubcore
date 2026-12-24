"""Synthetic Slack capture fixtures."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

from hubcore.settings import load
from hubhost.slack_settings import SlackSettings, read_slack_settings

DETECT_RULE = "activity_v3_orchard"
AUTHOR_CACHE = "roster/slack-authors.json"
FETCHLOG_REL = "cache/intake/fetch-log.jsonl"
USERS_CACHE = "slack/users_cache.json"
OWNER_ID = "U000000001"
AGENT_DM = "D000000001"
FORMER_AGENT_DM = "D000000002"


def check(actual: object, expected: object) -> None:
    # Failing capture assertions must not echo message text.
    if actual != expected:
        raise AssertionError("fixture output differed from expected")


def git(repo: Path, *args: str) -> str:
    result = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=False)
    if result.returncode:
        raise AssertionError(f"git {args[0]} failed with code {result.returncode}")
    return result.stdout.strip()


def write_settings(home: Path, vault: Path | None = None) -> Path:
    path = home / "hub.toml"
    quote = json.dumps
    path.write_text(
        f'''[hub]
name = "slack-fixture"
root = {quote(str(vault or home / "vault"))}
state = {quote(str(home / "state"))}
branch = "main"
timezone = "America/New_York"
[owner]
name = "Fixture Owner"
agent = "Fixture Agent"
[scopes]
names = ["example"]
[slack]
workspace_url = "https://workspace.example.test"
token_env = "SLACK_USER_TOKEN"
bot_token_env = "SLACK_BOT_TOKEN"
allowlist = {quote(str(home / "capture/channels.md"))}
cache_dir = {quote(str(home / "cache/intake"))}
channels_cache = {quote(str(home / "slack/channels_cache_v2.json"))}
users_cache = {quote(str(home / USERS_CACHE))}
author_cache = {quote(str(home / "garden" / AUTHOR_CACHE))}
fetch_lock = {quote(str(home / "garden/fetch.lock"))}
ledger = {quote(str(home / "garden/cache/slack-artifacts.sqlite"))}
detect_rule = "{DETECT_RULE}"
coverage_segments = ["orchard"]
coverage_aliases = ["bed-rows-3-5", "bed-shared-seed-shed"]
''',
        encoding="utf-8",
    )
    return path


def config_at(home: Path) -> SlackSettings:
    path = home / "hub.toml"
    return read_slack_settings(load(path if path.exists() else write_settings(home)))
