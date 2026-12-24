"""Resolve Slack author profiles and render mirror labels without changing their scaffolds."""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterator
from pathlib import Path

from hubhost.slack_author_cache import (
    AuthorMapping,
    MappingOptions,
    OwnerNames,
    configured_names,
    load_authors,
    map_authors,
)
from hubhost.slack_author_names import EMAIL_RE, SLACK_ID_PATTERN, SLACK_ID_RE, normalize_email
from hubhost.slack_names import SlackProfile, user_label

AUTHOR_HEADER = re.compile(rf"^\*\*(.*?) \(({SLACK_ID_PATTERN})\)( — [^\n*]+\*\*)$", re.MULTILINE)


def safe_name(name: str) -> str:
    return re.sub(r"[\x00-\x1f\x7f*<>]", " ", name).strip()[:120] or "someone"


def render_authors(text: str, names: dict[str, str]) -> str:
    """Change only author scaffold lines; retain IDs, dates, and source line offsets."""

    def label(match: re.Match[str]) -> str:
        sid = match[2]
        name = names.get(sid, "someone")
        return f"**{safe_name(name)} ({sid}){match[3]}"

    return AUTHOR_HEADER.sub(label, text)


def mirror_authors(vault: Path) -> Iterator[tuple[Path, set[str]]]:
    """Read each filed Slack page's author IDs with its hub-relative path."""
    tree = vault / "raw/slack"
    for path in sorted(tree.rglob("*.md")):
        # Never follow a mirror symlink into another data tree.
        if not path.is_file() or not path.resolve().is_relative_to(tree.resolve()):
            continue
        yield path.relative_to(vault), {match[2] for match in AUTHOR_HEADER.finditer(path.read_text(encoding="utf-8"))}


def mirror_author_ids(vault: Path) -> list[str]:
    return sorted({sid for _, authors in mirror_authors(vault) for sid in authors})


def profile_from_slack(sid: str, user: dict) -> SlackProfile | None:
    if user.get("id") != sid or user.get("is_bot") or user.get("is_app_user"):
        return None
    profile = user.get("profile") or {}
    name = user.get("real_name") or profile.get("real_name") or profile.get("display_name")
    if not isinstance(name, str) or not name.strip() or SLACK_ID_RE.fullmatch(name):
        return None
    if safe_name(name) == "someone":
        return None
    address = profile.get("email")
    email = normalize_email(address) if isinstance(address, str) else ""
    if email and not EMAIL_RE.fullmatch(email):
        email = ""
    stranger = user.get("is_stranger")
    return SlackProfile(
        sid,
        safe_name(name),
        email,
        str(user.get("team_id") or ""),
        stranger if isinstance(stranger, bool) else None,
    )


def fetch_profile(sid: str, lookup: Callable[[str], dict]) -> SlackProfile | None:
    try:
        return profile_from_slack(sid, lookup(sid))
    except Exception:  # Fail open: one unavailable profile must not hide others.
        return None


def resolve_mirror_authors(
    vault: Path,
    author_cache: Path,
    lookup: Callable[[str], dict],
    now: str,
    *,
    options: MappingOptions | None = None,
) -> list[AuthorMapping]:
    return map_authors(
        author_cache,
        mirror_author_ids(vault),
        lambda sid: fetch_profile(sid, lookup),
        now,
        options or MappingOptions(),
    )


def _workspace_names(users_cache: Path) -> dict[str, str]:
    try:
        users = json.loads(users_cache.read_text(encoding="utf-8"))
        return {user["id"]: user_label(user).removesuffix(f" ({user['id']})") for user in users}
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return {}  # Fail open: the workspace user list is a display aid.


def slack_user_names(cfg: dict, users_cache: Path, author_cache: Path) -> dict[str, str]:
    """Combine the workspace user list, known author labels, and configured aliases."""
    authors = load_authors(author_cache)
    owner = OwnerNames.from_config(cfg, authors)
    names = {sid: "someone" if owner.blocks(sid, name) else name for sid, name in _workspace_names(users_cache).items()}
    names.update({sid: row.name for sid, row in authors.items()})
    names.update(configured_names(cfg))
    return names


def display_name(slack_id: str, names: dict[str, str]) -> str:
    if not slack_id:
        return ""
    return names.get(slack_id) or user_label({"id": slack_id})


def resolve_mentions(text: str, names: dict[str, str]) -> str:
    """Replace each `<@U…>` with `@Real Name` where the name is known."""
    return re.sub(r"<@(U[A-Z0-9]+)>", lambda m: "@" + names.get(m.group(1), m.group(1)), text)
