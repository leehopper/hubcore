"""Explain Slack coverage without changing which conversations are fetched.

Unreadable evidence fails visibly; it must never become a policy exclusion.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from hubhost.intake_allowlist import read_allowlist
from hubhost.slack_settings import SlackSettings


@dataclass(frozen=True)
class ChannelFetch:
    reason: str
    error: str = ""


@dataclass(frozen=True)
class ChannelCoverage:
    channel: str
    name: str
    state: str
    reason: str
    detail: str


@dataclass(frozen=True)
class CoverageEvidence:
    detected: frozenset[str]
    membership: frozenset[str]
    probe_errors: dict[str, str]
    dm_ids: frozenset[str]
    tombstones: dict[str, str]
    fetched: dict[str, ChannelFetch]
    names: dict[str, str]
    lane_error: str
    newly_detected: frozenset[str]
    read_error: str


def _json(path: Path, default: object, errors: list[str]) -> Any:
    try:
        value = json.loads(path.read_text())
    except FileNotFoundError:
        return default
    except (OSError, ValueError) as exc:
        errors.append(f"{path}: {type(exc).__name__}: {exc}")
    else:
        if isinstance(value, type(default)):
            return value
        errors.append(f"{path}: unexpected cache structure")
    return default


def read_evidence(config: SlackSettings, slack_status: dict) -> CoverageEvidence:
    errors: list[str] = []
    cache = _json(config.cache_dir / "allowlist.json", {}, errors)
    tombs = _json(config.cache_dir / "source-tombstones.json", {}, errors)
    names = _json(config.channels_cache, [], errors)
    return CoverageEvidence(
        frozenset(cache.get("detected", [])),
        frozenset(cache.get("membership", [])),
        {str(cid): str(error) for cid, error in cache.get("channel_probe_errors", {}).items()},
        frozenset(cache.get("dm_meta", {})),
        {cid: str(row.get("reason", "source gone")) for cid, row in tombs.items() if row.get("kind") == "ch"},
        {
            cid: ChannelFetch(str(row["reason"]), str(row.get("error", "")))
            for cid, row in slack_status.get("channels", {}).items()
        },
        {str(row["id"]): str(row.get("name") or row["id"]) for row in names},
        str(slack_status.get("detail") or "Slack fetch failed") if slack_status.get("state") == "error" else "",
        frozenset(cache.get("adds", [])),
        "; ".join(errors),
    )


def _classify(
    cid: str,
    present: set[str],
    evidence: CoverageEvidence,
    pins: set[str],
    blocks: dict[str, str],
) -> tuple[str, str, str]:
    if cid in blocks:
        return "excluded", "blocked", blocks[cid]
    if cid in evidence.tombstones:
        return (
            "excluded",
            "source_gone",
            evidence.tombstones[cid] + "; automatic re-probe after 7 days; pin forces retry",
        )
    fetch = evidence.fetched.get(cid)
    if not fetch and evidence.lane_error and (cid in pins or cid in evidence.detected):
        fetch = ChannelFetch("fetch_error", evidence.lane_error)
    if fetch and fetch.reason != "read":
        state = "fetch_failing" if fetch.reason in {"read_error", "partial_read", "fetch_error"} else "excluded"
        return state, fetch.reason, fetch.error
    if cid in evidence.probe_errors and not fetch:
        return "fetch_failing", "probe_error", evidence.probe_errors[cid]
    if cid in present:
        return "mirrored", "mirror_present", "Raw Slack mirrors exist"
    return _unmirrored(cid, evidence, pins)


def _unmirrored(cid: str, evidence: CoverageEvidence, pins: set[str]) -> tuple[str, str, str]:
    if cid in evidence.fetched and evidence.fetched[cid].reason == "read":
        return (
            "excluded",
            "no_eligible_messages",
            "Fetch succeeded; no eligible messages produced a mirror in the fetched window",
        )
    if cid in evidence.newly_detected and cid not in evidence.fetched and cid not in pins:
        return (
            "excluded",
            "awaiting_first_fetch",
            "Detected after the run's source list was built; queued for the next scheduled Slack fetch",
        )
    if cid in pins or cid in evidence.detected:
        return (
            "excluded",
            "not_attempted",
            "Selected for fetch; no completed channel read recorded yet",
        )
    return (
        "excluded",
        "outside_active_set",
        "Absent from saved detection and pins; inspect membership, channel name and the "
        "30-day top-level activity probe",
    )


def channel_coverage(config: SlackSettings, present: Iterable[str], slack_status: dict) -> list[ChannelCoverage]:
    allow = read_allowlist(config)
    evidence = read_evidence(config, slack_status)
    if evidence.read_error:
        # Lost detection metadata cannot distinguish C-prefixed group DMs from public channels.
        return [
            ChannelCoverage(
                "unknown",
                "Slack coverage",
                "fetch_failing",
                "coverage_unreadable",
                evidence.read_error,
            )
        ]
    pins, blocks = set(allow.sections["pin"]), allow.reasons
    present = {cid.upper() for cid in present}
    known = (
        present
        | pins
        | set(blocks)
        | set(evidence.detected)
        | set(evidence.membership)
        | set(evidence.probe_errors)
        | set(evidence.tombstones)
        | set(evidence.fetched)
    )
    return [
        ChannelCoverage(
            cid,
            evidence.names.get(cid, allow.names.get(cid, cid)),
            *_classify(cid, present, evidence, pins, blocks),
        )
        for cid in sorted(known)
        if cid not in evidence.dm_ids and cid.startswith("C")
    ]


def coverage_snapshot(rows: Iterable[ChannelCoverage]) -> dict[str, dict]:
    return {row.channel: asdict(row) for row in rows}


def coverage_warnings(
    rows: Iterable[ChannelCoverage], scrub: Callable[[str], str], contact: str = "the owner"
) -> list[str]:
    return [
        f"⚠ Slack {scrub(row.name)} ({scrub(row.channel)}): {row.reason}: {scrub(row.detail)}. "
        f"Repair the read, or ask {contact} whether to exclude it."
        for row in rows
        if row.state == "fetch_failing"
    ]


FROZEN_NAME_CAP = 8


@dataclass(frozen=True)
class RunFacts:
    """What one Slack fetch run measured; `status` is the run's status row with its channel states."""

    sources_done: int
    sources_total: int
    frozen: tuple[str, ...]
    status: dict


def _frozen_names(frozen: Iterable[str]) -> str:
    channels = sorted({cid for cid in frozen if not cid.startswith("D")})
    dms = len({cid for cid in frozen if cid.startswith("D")})
    parts = [", ".join(channels[:FROZEN_NAME_CAP])] if channels else []
    if len(channels) > FROZEN_NAME_CAP:
        parts.append(f"and {len(channels) - FROZEN_NAME_CAP} more channel(s)")
    if dms:
        parts.append(f"and {dms} DM conversation(s)")
    return " ".join(parts)


def run_findings(config: SlackSettings, facts: RunFacts, scrub: Callable[[str], str]) -> list[str]:
    """Problem lines for the run. Hermes handles repeat incident notifications."""
    out = []
    if facts.sources_done == 0:
        out.append(
            f"⚠ slack-fetch read zero sources ({facts.sources_total} selected). "
            f"Inspect the Slack allowlist and repair detection, access or budget."
        )
    if facts.frozen:
        out.append(
            f"⚠ slack-fetch: mirror frozen on a blocked or errored thread in "
            f"{_frozen_names(facts.frozen)}; inspect slack-fetch and repair the freeze."
        )
    try:
        rows = channel_coverage(config, (), facts.status)
    except (OSError, ValueError, TypeError, KeyError) as exc:
        out.append(f"⚠ Slack channel states unreadable: {scrub(str(exc))}")
    else:
        owner = config.identity["me"]["name"].split(maxsplit=1)
        out += coverage_warnings(rows, scrub, scrub(owner[0]) if owner else "the owner")
    return out
