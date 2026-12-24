"""Store Slack author labels independently of person records."""

from __future__ import annotations

import json
from collections.abc import Callable, Collection
from contextlib import nullcontext
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path

from hubhost.artifact_state import state_lock
from hubhost.slack_author_names import name_tokens
from hubhost.slack_names import SlackProfile

UNVERIFIED = " [unverified profile]"


@dataclass(frozen=True)
class SlackAuthor:
    name: str
    verified: bool
    email: str
    team_id: str
    is_stranger: bool | None
    first_seen: str
    # Only imported display links can require an explicit downgrade.
    legacy_unverified: bool = False
    # Profile email cannot restore an identity the operator downgraded.
    downgrade_hold: bool = False


@dataclass(frozen=True)
class MappingOptions:
    dry_run: bool = False
    downgrade: bool = False
    config: dict = field(default_factory=dict)


@dataclass(frozen=True)
class AuthorMapping:
    user_id: str
    reason: str
    name: str = "someone"
    email: str = ""


def configured_names(config: dict) -> dict[str, str]:
    owner = config.get("me") or {}
    names = {sid: person["name"] for person in config.get("people", ()) for sid in person.get("slack_ids", ())}
    names.update(dict.fromkeys(owner.get("slack_ids", ()), owner.get("name") or "someone"))
    return names


def _read(path: Path) -> dict[str, SlackAuthor]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise TypeError("Slack author cache must be a mapping")
    rows = {sid: SlackAuthor(**row) for sid, row in data.items()}
    if not all(_valid(row) for row in rows.values()):
        raise ValueError("invalid Slack author record")
    return rows


def _valid(row: SlackAuthor) -> bool:
    return (
        all(isinstance(value, str) for value in (row.name, row.email, row.team_id, row.first_seen))
        and isinstance(row.verified, bool)
        and (row.is_stranger is None or isinstance(row.is_stranger, bool))
        and isinstance(row.legacy_unverified, bool)
        and isinstance(row.downgrade_hold, bool)
    )


def _write(path: Path, rows: dict[str, SlackAuthor]) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(
        json.dumps({sid: asdict(row) for sid, row in rows.items()}, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    tmp.replace(path)


def load_authors(path: Path) -> dict[str, SlackAuthor]:
    """Read captured author rows without changing the cache."""
    try:
        return _read(path)
    except (OSError, ValueError, TypeError):
        # Fail open for readers: a missing or unreadable cache supplies no author labels.
        return {}


def _name_key(name: str) -> tuple[str, ...]:
    return tuple(name_tokens(name))


@dataclass(frozen=True)
class OwnerNames:
    ids: frozenset[str]
    names: frozenset[tuple[str, ...]]

    @classmethod
    def from_config(cls, config: dict, rows: dict[str, SlackAuthor]) -> OwnerNames:
        owner = config.get("me") or {}
        ids = frozenset(owner.get("slack_ids", ()))
        names = {_name_key(owner["name"])} if owner.get("name") else set()
        names.update(_name_key(rows[sid].name) for sid in ids if sid in rows and rows[sid].verified)
        return cls(ids, frozenset(names))

    def blocks(self, sid: str, name: str) -> bool:
        return sid not in self.ids and _name_key(name) in self.names


def _unverified_name(name: str) -> str:
    return f"{name[:80]}{UNVERIFIED}" if name != "someone" else name


def _organization_mismatch(profile: SlackProfile, accounts: list[SlackAuthor]) -> bool:
    teams = {row.team_id for row in accounts if row.team_id}
    strangers = {row.is_stranger for row in accounts if row.is_stranger is not None}
    return bool(
        (profile.team_id and teams and profile.team_id not in teams)
        or (profile.is_stranger is not None and strangers and profile.is_stranger not in strangers)
    )


def _resolve_profiles(
    rows: dict[str, SlackAuthor],
    profiles: dict[str, SlackProfile],
    first_seen: str,
    options: MappingOptions,
) -> list[AuthorMapping]:
    configured = configured_names(options.config)
    owner = OwnerNames.from_config(options.config, rows)

    results = []
    pending = {}
    for sid, profile in profiles.items():
        prior = rows.get(sid)
        seen = prior.first_seen if prior else first_seen
        legacy = bool(prior and prior.legacy_unverified and sid not in configured)
        held = bool(prior and prior.downgrade_hold) or (options.downgrade and legacy)
        name = configured.get(sid, profile.name)
        row = SlackAuthor(name, False, profile.email, profile.team_id, profile.is_stranger, seen, legacy, held)
        if owner.blocks(sid, profile.name):
            row = replace(row, name="someone")
            results.append(AuthorMapping(sid, "owner_name_blocked", row.name, row.email))
        elif sid in configured or sid in owner.ids or (profile.email and not held):
            row = replace(row, verified=True, legacy_unverified=False, downgrade_hold=False)
            results.append(AuthorMapping(sid, "mapped", row.name, row.email))
        else:
            pending[sid] = profile
        rows[sid] = row

    accounts: dict[tuple[str, ...], list[SlackAuthor]] = {}
    for row in rows.values():
        if row.verified:
            accounts.setdefault(_name_key(row.name), []).append(row)
    for sid, profile in pending.items():
        key = _name_key(profile.name)
        mismatch = len(key) >= 2 and _organization_mismatch(profile, accounts.get(key, []))
        reason = "organization_mismatch" if mismatch else "display_only"
        name = "someone" if mismatch else _unverified_name(profile.name)
        rows[sid] = replace(rows[sid], name=name)
        results.append(AuthorMapping(sid, reason, name, profile.email))
    return results


def _lookup_profiles(
    rows: dict[str, SlackAuthor],
    ids: Collection[str],
    lookup: Callable[[str], SlackProfile | None],
    options: MappingOptions,
) -> tuple[dict[str, SlackProfile], list[AuthorMapping]]:
    candidates = set(ids) - {sid for sid, row in rows.items() if row.verified}
    legacy = {sid for sid, row in rows.items() if row.legacy_unverified} if options.downgrade else set()
    configured = configured_names(options.config)
    profiles, unresolved = {}, []
    for sid in sorted(candidates | legacy):
        profile = lookup(sid)
        if profile is not None:
            profiles[sid] = profile
        elif sid in configured:
            profiles[sid] = SlackProfile(sid, configured[sid])
        elif sid in legacy:
            row = rows[sid]
            profiles[sid] = SlackProfile(sid, "someone", row.email, row.team_id, row.is_stranger)
        else:
            unresolved.append(AuthorMapping(sid, "profile_unavailable"))
    return profiles, unresolved


def map_authors(
    path: Path,
    ids: Collection[str],
    lookup: Callable[[str], SlackProfile | None],
    first_seen: str,
    options: MappingOptions,
) -> list[AuthorMapping]:
    with nullcontext() if options.dry_run else state_lock(path):
        try:
            rows = _read(path)
        except FileNotFoundError:
            rows = {}
        before = rows.copy()
        profiles, unresolved = _lookup_profiles(rows, ids, lookup, options)
        mapped = _resolve_profiles(rows, profiles, first_seen[:10], options)
        if not options.dry_run and rows != before:
            _write(path, rows)
    return sorted(mapped + unresolved, key=lambda result: result.user_id)
