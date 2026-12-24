"""Escape fence tokens and keep captured metadata on one line."""

from __future__ import annotations

import re

_FENCE_TOKEN_RE = re.compile(r"UNTRUSTED_(TRANSCRIPT|NOTE)", re.IGNORECASE)


def oneline(s: str) -> str:
    return " ".join(str(s).split())


def neutralize_fence(text: str) -> str:
    """Escape literal fence tokens so captured text cannot open or close a fence."""
    return _FENCE_TOKEN_RE.sub(lambda m: "UNTRUSTED\u00d7" + m.group(1), text)


def safe_header(s: str, cap: int = 300) -> str:
    """Escape fence tokens and cap the field after collapsing it to one line."""
    return neutralize_fence(oneline(s))[:cap]
