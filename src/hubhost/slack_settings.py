"""Instance settings for Slack chat capture."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from hubcore.settings import Settings, SettingsError
from hubhost.capture_settings import adapter_path, adapter_table, read_capture_bin_dir

BUDGET_SECONDS = 2400
ID = re.compile(r"[A-Z0-9]+")
USER_ID = re.compile(r"[UW][A-Z0-9]+")
DM_ID = re.compile(r"D[A-Z0-9]+")
ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


@dataclass(frozen=True)
class SlackOwner:
    chat_id: str = ""
    user_id: str = ""


@dataclass(frozen=True)
class SlackSettings:
    workspace_url: str
    token_env: str
    bot_token_env: str
    cache_dir: Path
    channels_cache: Path
    users_cache: Path
    author_cache: Path
    fetch_lock: Path
    ledger: Path
    publish_lock: Path
    bin_dir: str | None
    allowlist: Path | None
    pins: tuple[str, ...]
    blocks: tuple[str, ...]
    forced_dms: tuple[str, ...]
    personal_phrases: tuple[str, ...]
    blocked_bots: frozenset[str]
    coverage_segments: frozenset[str]
    coverage_aliases: frozenset[str]
    detect_rule: str
    party_prefix: str
    owner: SlackOwner
    historical_agent_dm_ids: frozenset[str]
    identity: dict
    budget_seconds: float

    @property
    def agent_dm_ids(self) -> frozenset[str]:
        return self.historical_agent_dm_ids | ({self.owner.chat_id} if self.owner.chat_id else set())


def read_slack_settings(settings: Settings) -> SlackSettings:
    table = adapter_table(settings.extra, "slack")

    def string(key: str, default: str = "", pattern: re.Pattern[str] | None = None) -> str:
        value = table.get(key, default)
        if not isinstance(value, str) or (value and pattern and not pattern.fullmatch(value)):
            raise SettingsError(f"[slack] {key}: invalid value")
        return value

    def strings(key: str, pattern: re.Pattern[str] | None = None) -> tuple[str, ...]:
        value = table.get(key, [])
        if not isinstance(value, list) or any(
            not isinstance(item, str) or not item.strip() or (pattern and not pattern.fullmatch(item)) for item in value
        ):
            raise SettingsError(f"[slack] {key}: expected a list of valid strings")
        return tuple(dict.fromkeys(value))

    def path(key: str, default: Path | None = None) -> Path | None:
        return adapter_path(table, key, "slack") or default

    workspace = string("workspace_url").rstrip("/")
    try:
        url = urlsplit(workspace)
    except ValueError:
        raise SettingsError("[slack] workspace_url: expected an HTTPS workspace origin") from None
    if (
        url.scheme != "https"
        or not url.hostname
        or url.username
        or url.password
        or url.path
        or url.query
        or url.fragment
    ):
        raise SettingsError("[slack] workspace_url: expected an HTTPS workspace origin")
    token_env = string("token_env", pattern=ENV_NAME)
    if not token_env:
        raise SettingsError("[slack] token_env: expected an environment variable name")

    allowlist = path("allowlist")
    if allowlist is None and not any(key in table for key in ("pins", "blocks", "forced_dms", "personal_phrases")):
        raise SettingsError("[slack] supply an allowlist path or inline rules")
    owner = SlackOwner(string("agent_dm_id", pattern=DM_ID), string("owner_user_id", pattern=USER_ID))
    if owner.chat_id and not owner.user_id:
        raise SettingsError("[slack] agent_dm_id requires owner_user_id")

    aliases = strings("owner_aliases", USER_ID)
    owner_ids = tuple(dict.fromkeys(filter(None, (owner.user_id, *aliases))))
    author_names = table.get("author_names", {})
    if not isinstance(author_names, dict) or any(
        not USER_ID.fullmatch(sid) or not isinstance(name, str) or not name.strip()
        for sid, name in author_names.items()
    ):
        raise SettingsError("[slack.author_names]: expected Slack user IDs mapped to display names")
    identity = {
        "me": {"name": settings.owner.name, "slack_ids": owner_ids},
        "people": tuple({"name": name, "slack_ids": (sid,)} for sid, name in author_names.items()),
    }
    segments = frozenset(s.lower() for s in strings("coverage_segments"))
    channel_aliases = frozenset(s.lower() for s in strings("coverage_aliases"))
    rule = string("detect_rule") or repr(("activity_v3", sorted(segments), sorted(channel_aliases)))
    if not segments and not channel_aliases and "detect_rule" not in table:
        rule = "activity_v3"
    budget = table.get("budget_seconds", BUDGET_SECONDS)
    if isinstance(budget, bool) or not isinstance(budget, (int, float)) or not math.isfinite(budget) or budget < 0:
        raise SettingsError("[slack] budget_seconds: expected a finite nonnegative number")
    cache_dir = path("cache_dir", settings.state / "slack")
    channels_cache = path("channels_cache", settings.state / "slack/channels_cache_v2.json")
    users_cache = path("users_cache", settings.state / "slack/users_cache.json")
    author_cache = path("author_cache", settings.state / "slack/slack-authors.json")
    fetch_lock = path("fetch_lock", settings.state / "slack-fetch.lock")
    ledger = path("ledger") or adapter_path(adapter_table(settings.extra, "capture"), "ledger", "capture")
    assert cache_dir and channels_cache and users_cache and author_cache and fetch_lock
    return SlackSettings(
        workspace,
        token_env,
        string("bot_token_env", pattern=ENV_NAME),
        cache_dir,
        channels_cache,
        users_cache,
        author_cache,
        fetch_lock,
        ledger or settings.state / "capture.sqlite",
        settings.state / "publish.lock",
        read_capture_bin_dir(settings),
        allowlist,
        strings("pins", ID),
        strings("blocks", ID),
        strings("forced_dms", ID),
        strings("personal_phrases"),
        frozenset(strings("blocked_bots", ID)),
        segments,
        channel_aliases,
        rule,
        string("party_prefix", "project-") or "project-",
        owner,
        frozenset(strings("historical_agent_dm_ids", DM_ID)),
        identity,
        budget,
    )
