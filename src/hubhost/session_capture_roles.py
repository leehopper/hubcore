"""Recover owner wording and reference spans from stored session messages."""

from __future__ import annotations

import json
import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Literal

from hubcore.settings import HermesSessions


def is_api_session_id(session_id: str) -> bool:
    return re.fullmatch(r"phone-[A-Za-z0-9_-]+", session_id) is not None


DESKTOP_SOURCES = ("local", "tui", "gui", "desktop")
API_REQUEST = re.compile(r"[0-9a-f]{32}")


def authenticated_api_turn(display_kind: str | None, platform_message_id: str | None) -> bool:
    return display_kind == "internal_notification" and bool(API_REQUEST.fullmatch(platform_message_id or ""))


def owner_direct_session(source: str, session_id: str, user_id: str, config: HermesSessions) -> bool:
    return (
        (source in {"cli", "acp"} and source in config.inputs)
        or (source in DESKTOP_SOURCES and "desktop" in config.inputs and user_id == f"uid:{config.desktop_uid}")
        or (source == "slack" and "slack" in config.inputs and user_id in config.slack_owner_ids)
        or (
            source == "api_server"
            and "phone" in config.inputs
            and session_id.startswith("phone-")
            and is_api_session_id(session_id)
        )
    )


def export_sources(config: HermesSessions) -> tuple[str, ...]:
    inputs = config.inputs
    sources = [source for source in ("cli", "acp") if source in inputs]
    if "desktop" in inputs:
        sources.extend(DESKTOP_SOURCES)
    if "slack" in inputs:
        sources.append("slack")
    if "phone" in inputs:
        sources.append("api_server")
    return tuple(sources)


Speaker = Literal["owner", "assistant", "agent", "relay"]
Role = Literal[Speaker, "user", "drop"]
_HUMAN_PROMPTS = {"typed", "queued", "suggestion_accepted"}
_WRAPPER = re.compile(
    r"^\s*(?:<(?:bash-(?:input|stdout|stderr)|local-command-[\w-]+|command-(?:name|message))\b"
    r"|\[Request interrupted by user(?:\]| for tool use\])"
    r"|Base directory for this skill:)"
)
_COMMAND_ARGS = re.compile(r"<command-args>(.*?)</command-args>", re.DOTALL)
_GATEWAY_ENVELOPES = (
    "[Thread context",
    "[Replying to",
    "[The user sent",
    "[CONTEXT COMPACTION",
    "[System note",
    "[Content of",
    "[ASYNC DELEGATION",
)
_AGENT_TEXT = (
    "Another Claude session sent a message:",
    "<task-notification>",
    "<teammate-message",
    "<agent-message",
)


def claude_text(record: Mapping) -> str:
    """Only text blocks are prose; tool results never confer human authority."""
    if record.get("type") == "ai-title":
        title = record.get("title") or (record.get("message") or {}).get("title")
        return f"title: {' '.join(str(title).split())}" if title else ""
    if record.get("type") == "pr-link":
        url = record.get("url") or record.get("prUrl")
        return f"pr: {' '.join(str(url).split())}" if url else ""
    content = (record.get("message") or {}).get("content", "")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            str(block.get("text") or "") for block in content if isinstance(block, dict) and block.get("type") == "text"
        )
    return ""


def claude_role(record: Mapping) -> Role:
    """Wrappers and injected user records take precedence over human metadata."""
    kind = record.get("type")
    if kind in ("assistant", "ai-title", "pr-link"):
        return "assistant" if kind == "assistant" else "agent"
    if kind != "user" or record.get("isCompactSummary"):
        return "drop"
    text = claude_text(record)
    origin = record.get("origin")
    has_args = bool(_COMMAND_ARGS.search(text)) and isinstance(origin, dict) and origin.get("kind") == "human"
    if _WRAPPER.match(text) and not has_args:
        return "drop"
    return _claude_input_role(record, text)


def _claude_input_role(record: Mapping, text: str) -> Role:
    origin = record.get("origin")
    if record.get("isMeta") or str(record.get("entrypoint", "")).startswith("sdk"):
        return "agent"
    if isinstance(origin, dict):
        return "owner" if origin.get("kind") == "human" else "agent"
    if record.get("promptSource") in _HUMAN_PROMPTS:
        return "owner"
    if record.get("promptSource") or text.lstrip().startswith(_AGENT_TEXT):
        return "agent"
    return "user"


@dataclass(frozen=True)
class MessagePart:
    role: Role
    text: str
    paste_unresolved: bool = False


def _envelope_end(text: str) -> int:
    """Unterminated injected bodies fail closed instead of borrowing the owner's identity."""
    if text.startswith("[Thread context"):
        # Gateway context entries are each collapsed to one prefixed line.
        end = re.search(r"(?m)^\[End of thread context\]\r?$", text)
        return end.end() if end and text[end.end() :].strip() else len(text)
    for prefix, pattern in (
        ("[CONTEXT COMPACTION", r"(?m)^--- END OF CONTEXT SUMMARY[^\n]*---"),
        # A quote can hold its own closing mark, so the last one ends it.
        ("[Replying to", r'(?s).*"\](?=\s*(?:\n|$))'),
    ):
        if text.startswith(prefix):
            end = re.search(pattern, text)
            return end.end() if end else len(text)
    if text.startswith(("[Content of", "[ASYNC DELEGATION", "Another Claude session sent a message:")):
        end = re.search(r"(?m)^\[New message\](?:\n|$)", text)
        return end.start() if end else len(text)
    if text.startswith("<"):
        tag = re.match(r"<([\w-]+)\b", text)
        marker = f"</{tag[1]}>" if tag else ""
        end = text.find(marker) if marker else -1
        return end + len(marker) if end >= 0 else len(text)
    # Image descriptions can contain brackets of their own.
    depth = 0
    for index, char in enumerate(text):
        if char == "[":
            depth += 1
        elif char == "]":
            depth -= 1
            if depth == 0:
                return index + 1
    return len(text)


def hermes_parts(role: Role, text: str) -> tuple[MessagePart, ...]:
    """Separate gateway context from the authenticated user's new message."""
    if role != "owner":
        return (MessagePart(role, text),)
    parts = []
    rest = text.lstrip()
    while rest.startswith((*_GATEWAY_ENVELOPES, *_AGENT_TEXT, "[New message]")):
        end = len("[New message]") if rest.startswith("[New message]") else _envelope_end(rest)
        parts.append(MessagePart("agent", rest[:end]))
        rest = rest[end:].lstrip()
    if rest:
        parts.append(MessagePart(role, rest))
    return tuple(parts)


@dataclass(frozen=True)
class HistoryPrompt:
    timestamp: float
    pastes: Mapping[str, str | None]


def _timestamp(value: object) -> float:
    if isinstance(value, (int, float)):
        return value / 1000
    try:
        return datetime.fromisoformat(str(value)).timestamp()
    except ValueError:
        return 0


def _paste_body(paste: Mapping, cache: Path) -> str | None:
    if isinstance(paste.get("content"), str):
        return paste["content"] or None
    content_hash = paste.get("contentHash", "")
    if not isinstance(content_hash, str) or not re.fullmatch(r"[0-9a-f]+", content_hash):
        return None
    try:
        with (cache / (content_hash + ".txt")).open(newline="") as stream:
            return stream.read() or None
    except (OSError, UnicodeError):
        return None  # fail closed: the paste remains unresolved


def read_claude_history(path: Path, session_ids: Collection[str]) -> dict[str, tuple[HistoryPrompt, ...]]:
    """History is an optional hint; unreadable history leaves transcript roles unchanged."""
    prompts: dict[str, list[HistoryPrompt]] = {}
    try:
        with path.open() as stream:
            for line in stream:
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(row, dict) or row.get("sessionId") not in session_ids:
                    continue
                pastes = {
                    str(key): _paste_body(paste, path.parent / "paste-cache")
                    for key, paste in (row.get("pastedContents") or {}).items()
                    if isinstance(paste, dict) and paste.get("type") == "text"
                }
                prompt = HistoryPrompt(_timestamp(row.get("timestamp")), pastes)
                prompts.setdefault(row["sessionId"], []).append(prompt)
    except (OSError, UnicodeError):
        return {}  # intentional fail-open: optional history never blocks collection
    return {sid: tuple(rows) for sid, rows in prompts.items()}


def _matching_paste_body(text: str, body: str | None) -> str | None:
    if body and body in text:
        return body
    stripped = body.strip() if body else ""
    return stripped if stripped and stripped in text else None


def _paste_parts(text: str, prompt: HistoryPrompt, owner_paste_prefix: str) -> tuple[MessagePart, ...]:
    spans = []
    unresolved = False
    for resolved in prompt.pastes.values():
        body = _matching_paste_body(text, resolved)
        if body is None:
            unresolved = True
            continue
        start = text.find(body)
        while start >= 0:
            spans.append((start, start + len(body)))
            start = text.find(body, start + 1)
    parts = []
    cursor = 0
    for start, end in sorted(spans):
        if start > cursor:
            parts.append(MessagePart("owner", text[cursor:start], unresolved))
        if end > cursor:
            body = text[max(start, cursor) : end]
            first_line = next((line for line in body.splitlines() if line.strip()), "")
            part_role = "owner" if owner_paste_prefix and first_line.startswith(owner_paste_prefix) else "relay"
            parts.append(MessagePart(part_role, body))
            cursor = end
    if cursor < len(text) or not parts:
        parts.append(MessagePart("owner", text[cursor:], unresolved))
    return tuple(parts)


def claude_parts(
    record: Mapping, history: Sequence[HistoryPrompt] = (), owner_paste_prefix: str = ""
) -> tuple[MessagePart, ...]:
    """Use matching pastes or a hint within five seconds from session-scoped history."""
    role = claude_role(record)
    text = claude_text(record)
    args = _COMMAND_ARGS.search(text)
    if role == "owner" and args:
        text = args[1]
    if role == "owner" and history:
        timestamp = _timestamp(record.get("timestamp"))
        matches = [
            row
            for row in history
            if any(row.pastes.values())
            and all(_matching_paste_body(text, body) is not None for body in row.pastes.values() if body is not None)
        ]
        prompt = min(matches or history, key=lambda row: abs(row.timestamp - timestamp))
        if prompt.pastes and (matches or abs(prompt.timestamp - timestamp) <= 5):
            return _paste_parts(text, prompt, owner_paste_prefix)
    return (MessagePart(role, text),)
