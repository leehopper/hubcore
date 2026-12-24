"""One parser for intake coverage and pinned channel display names."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field

from hubhost.slack_settings import SlackSettings


@dataclass(frozen=True)
class IntakeAllowlist:
    sections: dict[str, list[str]]
    names: dict[str, str]
    reasons: dict[str, str] = field(default_factory=dict)


_ID_RE = re.compile(r"\A[A-Za-z0-9]+\Z")


def default_channels(membership: Mapping[str, str], segments: frozenset[str], aliases: frozenset[str]) -> set[str]:
    """Keep selected joined channels eligible even when all activity is in replies."""
    return {
        cid
        for cid, name in membership.items()
        if segments.intersection(re.split(r"[-_]", name.lstrip("#").lower())) or name.lstrip("#").lower() in aliases
    }


def parse_allowlist_details(text: str) -> IntakeAllowlist:
    """Parse coverage sections, preserving order and ignoring invalid ids.

    Pin comments start with a display name. Personal filters are whole phrases.
    """
    out: dict[str, list[str]] = {"pin": [], "block": [], "dm": [], "personal-filter": []}
    names: dict[str, str] = {}
    reasons: dict[str, str] = {}
    section: str | None = None
    for raw in (text or "").splitlines():
        line = raw.strip()
        if line.startswith("##"):
            name = line.lstrip("#").strip().lower()
            section = name if name in out else None
            continue
        if not line or line.startswith("#") or section is None:
            continue
        if section == "personal-filter":
            phrase = line.split(" #", 1)[0].strip().lower()
            if phrase and phrase not in out[section]:
                out[section].append(phrase)
            continue
        token = re.split(r"[\s#]", line, maxsplit=1)[0].strip()
        if token and _ID_RE.match(token) and token not in out[section]:
            out[section].append(token)
        if section == "block" and token in out[section]:
            reasons[token] = line.partition("#")[2].strip() or "Explicit block in the Slack allowlist"
        if section == "pin" and token in out[section]:
            comment = line.partition("#")[2].strip().lstrip("#")
            label = comment.split()[0] if comment else token
            names.setdefault(token, label)
    return IntakeAllowlist(out, names, reasons)


def parse_allowlist(text: str) -> dict[str, list[str]]:
    return parse_allowlist_details(text).sections


def read_allowlist(config: SlackSettings) -> IntakeAllowlist:
    """Read the existing policy file before adding inline rules. Missing files fail closed."""
    allow = parse_allowlist_details(config.allowlist.read_text() if config.allowlist else "")
    for section, entries in (
        ("pin", config.pins),
        ("block", config.blocks),
        ("dm", config.forced_dms),
        ("personal-filter", config.personal_phrases),
    ):
        allow.sections[section] = list(dict.fromkeys((*allow.sections[section], *entries)))
    for cid in config.blocks:
        allow.reasons.setdefault(cid, "Explicit block in Slack settings")
    return allow


def load_allowlist(config: SlackSettings) -> dict[str, list[str]]:
    return read_allowlist(config).sections
