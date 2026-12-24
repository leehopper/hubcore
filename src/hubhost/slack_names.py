"""Slack author enrichment fails open within a shared per-run time budget."""

from __future__ import annotations

import re
from dataclasses import dataclass


@dataclass(frozen=True)
class SlackProfile:
    user_id: str
    name: str
    email: str = ""
    team_id: str = ""
    is_stranger: bool | None = None


def user_label(user: dict) -> str:
    """Use Slack's own name or a label supported by its user flags."""
    sid = user["id"]
    profile = user.get("profile") or {}
    for value in (
        user.get("real_name"),
        profile.get("real_name"),
        profile.get("display_name"),
        user.get("name"),
    ):
        if isinstance(value, str) and value.strip() and not re.fullmatch(r"[UW][A-Z0-9]+", value):
            return value.strip()
    kind = "someone"
    if user.get("is_bot") or user.get("is_app_user"):
        kind = "bot or app"
    return f"{kind} ({sid})"
