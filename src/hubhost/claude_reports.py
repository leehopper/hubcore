"""Prepare and stage Claude reports for MCP connectors."""

from __future__ import annotations

from datetime import UTC, date, datetime
from pathlib import Path
from typing import Annotated

from pydantic import BaseModel, Field

from hubcore.layout import scopes, subjects
from hubcore.rundown_report import Report, ReportTurn
from hubcore.settings import Settings, load
from hubhost.rundowns import stage_report

REPORT_TOOL = "file_claude_report"
ReportKind = Annotated[
    str, Field(description="App chat, Classic project, Code thread, Code session, Cowork task or Claude Duet channel.")
]
ReportDay = Annotated[
    str | None,
    Field(description="Day in YYYY-MM-DD in the hub's time zone. Defaults to today. Other days require turn times."),
]
ReportSummary = Annotated[str, Field(description="What a reader who never sees this conversation needs.")]


class ClaudeTurnInput(BaseModel):
    time: Annotated[str | None, Field(description="ISO 8601 timestamp with a UTC offset, if known.")] = None
    text: str


def report_setup(
    hub_settings: Path | None, *, allowed_scopes: tuple[str, ...] | None = None
) -> tuple[Settings | None, str]:
    """Read the report's hub and scope choices, failing closed on unreadable settings or subject pages."""
    if hub_settings is None:
        return None, ""
    try:
        settings = load(hub_settings)
        known = subjects(settings)
        titles = {
            subject.scope: subject.title
            for subject in known.values()
            if subject.type == "root" and subject.status == "active"
        }
        choices = []
        for scope in scopes(settings, known):
            if allowed_scopes is not None and scope not in allowed_scopes:
                continue
            title = settings.roots.get(scope, scope)
            if title == scope:
                title = titles.get(scope, scope)
            choices.append(f"{scope} ({title})")
    except (OSError, ValueError, RuntimeError):
        return None, ""
    return settings, f" Choose the scope by subject from {', '.join(choices)}." if choices else ""


def file_claude_report(
    hub_settings: Path | None,
    *,
    kind: str,
    project: str = "",
    title: str,
    day: str | None = None,
    scope: str,
    summary: str,
    turns: list[ClaudeTurnInput],
    conversation_id: str | None = None,
    allowed_scopes: tuple[str, ...] | None = None,
    received_at: datetime | None = None,
) -> dict[str, str]:
    received_at = received_at or datetime.now(UTC)
    settings, _ = report_setup(hub_settings, allowed_scopes=allowed_scopes)
    if settings is None:
        return {"status": "refused", "reason": "invalid_settings"}
    receipt = received_at.astimezone(settings.timezone)
    today = receipt.date()
    if day is None:
        day = today.isoformat()
    try:
        report_day = date.fromisoformat(day)
    except ValueError:
        return {"status": "refused", "reason": "invalid_day"}
    if report_day.isoformat() != day:
        return {"status": "refused", "reason": "invalid_day"}
    if report_day != today and any(turn.time is None for turn in turns):
        return {"status": "refused", "reason": "invalid_turn_time"}
    try:
        spoken = tuple(
            ReportTurn(
                datetime.fromisoformat(turn.time) if turn.time is not None else receipt, turn.text, turn.time is None
            )
            for turn in turns
        )
    except ValueError:
        return {"status": "refused", "reason": "invalid_turn_time"}
    if any(turn.time.utcoffset() is None for turn in spoken):
        return {"status": "refused", "reason": "invalid_turn_time"}
    if allowed_scopes is not None and scope not in allowed_scopes:
        return {"status": "refused", "reason": "unknown_scope"}
    report = Report(kind, project, title, report_day, scope, summary, spoken, conversation_id)
    result = stage_report(settings, report)
    if result.status == "refused":
        response = {"status": result.status, "reason": result.code}
        if result.scope is not None:
            response["scope"] = result.scope
        return response
    return {"status": result.status, "conversation_id": report.identity}
