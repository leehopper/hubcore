"""Read redacted display transcripts and redact Claude Code text through Hermes."""

from __future__ import annotations

import json
import os
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from hubhost.process import run_process

EXPORT_TIMEOUT = 120
BACKFILL_TIMEOUT = 600


@dataclass(frozen=True)
class ExportProfile:
    binary: Path
    home: Path | None
    name: str
    timeout: int = EXPORT_TIMEOUT
    cwd: Path = Path(".")


@dataclass(frozen=True)
class ExportedMessage:
    uid: str
    role: str
    content: Any
    timestamp: float
    platform_message_id: str | None
    display_kind: str | None
    compressed_summary: bool


@dataclass(frozen=True)
class ExportedSession:
    id: str
    source: str
    profile_name: str
    user_id: str
    chat_id: str
    chat_type: str
    title: str
    started_at: float
    parent_id: str | None
    messages: tuple[ExportedMessage, ...]
    compacted_messages: tuple[ExportedMessage, ...] = ()


def _message(row: dict[str, Any]) -> ExportedMessage:
    return ExportedMessage(
        uid=row["uid"],
        role=row["role"],
        content=row.get("content"),
        timestamp=float(row["timestamp"]),
        platform_message_id=row.get("platform_message_id"),
        display_kind=row.get("display_kind"),
        compressed_summary=bool(row.get("compressed_summary")),
    )


def parse_session(row: dict[str, Any]) -> ExportedSession:
    return ExportedSession(
        id=row["id"],
        source=row["source"],
        profile_name=row.get("profile_name") or "default",
        user_id=row.get("user_id") or "",
        chat_id=row.get("chat_id") or "",
        chat_type=row.get("chat_type") or "",
        title=row.get("title") or "",
        started_at=float(row.get("started_at") or 0),
        parent_id=row.get("parent_session_id"),
        messages=tuple(_message(message) for message in row["messages"]),
        compacted_messages=tuple(_message(message) for message in row.get("compacted_messages", ())),
    )


def _request(profile: ExportProfile, operation: str, *selection: str, input_text: str = "") -> str:
    env = dict(os.environ)
    if profile.home is not None:
        env["HERMES_HOME"] = str(profile.home)
    result = run_process(
        [str(profile.binary), "-p", profile.name, "hub-sessions", operation, *selection],
        profile.cwd,
        input_text,
        env,
        profile.timeout,
    )
    if result.timed_out:
        raise OSError(f"Hermes {operation} timed out")
    if result.exit_code:
        raise OSError(f"Hermes {operation} failed (exit {result.exit_code})")
    return result.stdout


def export_history(
    profile: ExportProfile,
    sources: tuple[str, ...],
    *,
    since: datetime | None = None,
    include_compacted: bool = False,
) -> tuple[ExportedSession, ...]:
    selection = ["--since", since.isoformat()] if since is not None else []
    for source in sources:
        selection += ["--source", source]
    if include_compacted:
        selection.append("--include-compacted")
    try:
        text = _request(profile, "display", "--profile", profile.name, *selection)
        return tuple(parse_session(json.loads(line)) for line in text.split("\n") if line)
    except (AttributeError, KeyError, TypeError, ValueError):
        raise OSError("Hermes session display returned invalid JSONL") from None


def redact_batch(profile: ExportProfile, values: Sequence[str]) -> list[str]:
    if not values:
        return []
    try:
        result = json.loads(_request(profile, "redact", input_text=json.dumps(list(values))))
    except ValueError:
        raise OSError("Hermes redact returned an invalid batch") from None
    if not isinstance(result, list) or len(result) != len(values):
        raise OSError("Hermes redact returned an invalid batch")
    if not all(isinstance(value, str) for value in result):
        raise OSError("Hermes redact returned an invalid batch")
    return result
