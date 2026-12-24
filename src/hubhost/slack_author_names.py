"""Normalize names and email addresses for Slack author labels."""

from __future__ import annotations

import re
import unicodedata

EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$")
SLACK_ID_PATTERN = r"[UW][A-Z0-9]{8,}"
SLACK_ID_RE = re.compile(rf"^{SLACK_ID_PATTERN}$")


def normalize_email(s: str) -> str:
    """Lowercase, strip. No plus-tag stripping and no dot-folding: those are
    provider-specific and would silently merge two real addresses."""
    return (s or "").strip().lower()


def name_tokens(s: str) -> list[str]:
    """ASCII-fold names and split on non-alphanumeric characters."""
    s = unicodedata.normalize("NFKD", s or "")
    s = "".join(c for c in s if not unicodedata.combining(c))
    return [t for t in re.split(r"[^A-Za-z0-9]+", s.lower()) if t]
