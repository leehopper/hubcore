"""Keep only the owner's file-bearing messages in the agent DM."""

from __future__ import annotations

from collections.abc import Callable, Iterable

from hubhost.slack_settings import SlackOwner

AGENT_DM_LOOKBACK_SECONDS = 30 * 86400


def is_owner_file_message(msg: dict, owner_id: str, files_of: Callable[[dict], list[dict]]) -> bool:
    return msg.get("user") == owner_id and not msg.get("bot_id") and bool(files_of(msg))


def owner_file_messages(msgs: Iterable[dict], owner_id: str, files_of: Callable[[dict], list[dict]]) -> list[dict]:
    return [m for m in msgs if is_owner_file_message(m, owner_id, files_of)]


def with_agent_dms(
    dms: Iterable[str], blocks: Iterable[str], owner: SlackOwner, historical: frozenset[str]
) -> list[str]:
    """Include the configured agent DM unless blocked. Keep former agent DMs historical."""
    active = {owner.chat_id} if owner.chat_id else set()
    return sorted(((set(dms) - historical) | active) - set(blocks))


DM_CITE_PREFIXES = ("raw/slack/dm/", "raw/slack-artifacts/dm/")


# Mirror and artifact paths name the conversation as `/<id lowercased>-<ts>`.
def is_agent_dm_cite(path: str, agent_dms: frozenset[str]) -> bool:
    text = str(path)
    return text.startswith(DM_CITE_PREFIXES) and any(f"/{cid.lower()}-" in text for cid in agent_dms)


def is_private_dm_cite(path: str, agent_dms: frozenset[str]) -> bool:
    """Whether a share cites a private Slack conversation outside the owner's agent DM."""
    return str(path).startswith(DM_CITE_PREFIXES) and not is_agent_dm_cite(path, agent_dms)
