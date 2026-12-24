from __future__ import annotations

import fcntl
import re
import subprocess
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass, replace
from typing import Literal

from hubcore.activity import write_map
from hubcore.layout import (
    Subject,
    alias_update,
    identifier_key,
    key_update,
    missing_roots,
    subjects,
    update_subject_header,
    valid_org,
    write_subject,
)
from hubcore.people_holds import reconcile
from hubcore.publish import commit_files, git, repository_branch, write_commit, write_failure_detail
from hubcore.settings import Settings


@dataclass(frozen=True)
class Key:
    """A first-party fact about where a source came from, such as a channel id or a mail domain."""

    value: str
    # Set when the key names an outside party by itself. Such a key always ends in a scope:
    # one whose name it starts with, or a new one. It never leaves the source unsettled alone.
    name: str = ""


@dataclass(frozen=True)
class Settled:
    # One scope, or "shared" when the keys name no scope or more than one.
    scope: str
    made: tuple[str, ...] = ()


def _from(source: str) -> str:
    """The end of a commit message that names the feed, or nothing when no feed is given."""
    if source and (not source.isprintable() or source != source.strip()):
        raise ValueError("subject: source must be one printable label")
    return f" from {source}" if source else ""


def commit_subjects(
    settings: Settings,
    wanted: list[tuple[str, str, str, tuple[str, ...]]],
    note: str = "",
    about: str = "",
    *,
    org: str = "",
    source: str = "",
) -> list[Subject]:
    """Write subject pages and the map in one commit, or leave nothing behind. The caller holds the lock.

    `about` and `org` apply to every subject written.
    """
    suffix = _from(source)
    if repository_branch(settings) != settings.branch:
        raise ValueError("hub.branch: repository is not ready")
    map_path = settings.root / "map.md"
    before = map_path.read_bytes() if map_path.exists() else None
    written: list[Subject] = []
    try:
        for title, kind, scope, keys in wanted:
            written.append(write_subject(settings, title, kind, scope, keys, about, org=org))
        write_map(settings)
        message = f"subject: {note or written[0].uid}{suffix}"
        commit_files(settings, [*(subject.path for subject in written), map_path], message)
    except (OSError, ValueError, subprocess.CalledProcessError):
        for subject in written:
            subject.path.unlink()
        if before is None:
            map_path.unlink(missing_ok=True)
        else:
            map_path.write_bytes(before)
        git(settings, "reset", "--", *(str(subject.path.relative_to(settings.root)) for subject in written), "map.md")
        raise
    return written


def make_roots(settings: Settings) -> None:
    with (settings.state / "publish.lock").open("a+b") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        missing = missing_roots(settings)
        if missing:
            wanted = [(settings.roots[scope], "root", scope, ()) for scope in missing]
            commit_subjects(settings, wanted, f"roots for {', '.join(missing)}")


def add_subject(
    settings: Settings,
    title: str,
    kind: str,
    scope: str,
    keys: tuple[str, ...],
    *,
    about: str = "",
    extend_keys: bool = False,
    preferred_key: str = "",
    org: str = "",
    source: str = "",
) -> str:
    if org and (kind != "person" or not valid_org(org)):
        raise ValueError("subject: org must be one printable token on a person")
    suffix = _from(source)
    with (settings.state / "publish.lock").open("a+b") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        wanted = set(keys)
        preferred_retirement = identifier_key(f"key:{preferred_key}") if preferred_key else ""
        known = subjects(settings)
        candidates = [
            subject
            for subject in known.values()
            if subject.type == kind
            and not wanted.isdisjoint(subject.keys)
            and preferred_retirement not in map(identifier_key, subject.retired)
        ]
        matched = None
        for subject in candidates:
            if subject.status != "active":
                continue
            if not preferred_key or preferred_key in subject.keys:
                matched = subject
                break
            if matched is None:
                matched = subject
        if matched is None:
            for subject in candidates:
                target = known.get(subject.into) if subject.status == "folded" else None
                if (
                    target is not None
                    and target.status == "active"
                    and preferred_retirement not in map(identifier_key, target.retired)
                ):
                    matched, extend_keys = target, False
                    break
        if matched is None:
            (made,) = commit_subjects(settings, [(title, kind, scope, keys)], about=about, org=org, source=source)
            if kind == "person" and keys:
                reconcile(settings, known | {made.uid: made})
            return made.uid
        new_org = org if org and matched.type == "person" and not matched.org else None
        content, keys_changed = key_update(matched, keys if extend_keys else None, org=new_org)
        if content is not None:
            if repository_branch(settings) != settings.branch:
                raise ValueError("hub.branch: repository is not ready")
            changes = (" keys" if keys_changed else "") + (" org" if new_org else "")
            write_commit(settings, {matched.path: content}, f"subject: {matched.uid}{changes}{suffix}")
            if matched.type == "person" and keys_changed:
                reconcile(settings, subjects(settings))
        return matched.uid


class FoldedPerson(ValueError):
    code = "folded_subject"

    def __init__(self, into: str) -> None:
        self.into = into
        super().__init__(f"subject: person was folded into {into}")


@dataclass(frozen=True)
class OrgUpdated:
    code: str
    detail: str = ""
    into: str = ""


def set_subject_org(settings: Settings, uid: str, org: str | None) -> OrgUpdated:
    """Set an active person's organization, or clear it when org is None."""
    if org is not None and not valid_org(org):
        return OrgUpdated("bad_org")
    code = "org_cleared" if org is None else "org_set"
    try:
        with (settings.state / "publish.lock").open("a+b") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            subject = subjects(settings).get(uid)
            if subject is not None and subject.type == "person" and subject.status == "folded":
                return OrgUpdated(FoldedPerson.code, into=subject.into)
            if subject is None or subject.type != "person" or subject.status != "active":
                return OrgUpdated("unknown_subject")
            if subject.org != (org or ""):
                if repository_branch(settings) != settings.branch:
                    return OrgUpdated("wrong_branch")
                content = update_subject_header(subject, org=org or "")
                write_commit(settings, {subject.path: content}, f"subject: {uid} {code}")
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        return OrgUpdated("write_failed", detail=write_failure_detail(error))
    return OrgUpdated(code)


def add_subject_aliases(
    settings: Settings, uid: str, names: list[str], *, skip_title: bool = False, source: str = ""
) -> str:
    suffix = _from(source)
    with (settings.state / "publish.lock").open("a+b") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        subject = subjects(settings).get(uid)
        if subject is not None and subject.type == "person" and subject.status == "folded":
            raise FoldedPerson(subject.into)
        if subject is None or subject.type != "person" or subject.status != "active":
            raise ValueError("subject: aliases require an active person subject id")
        if skip_title:
            names = [name for name in names if name.strip().casefold() != subject.title.casefold()]
        content = alias_update(subject, names)
        if content is not None:
            if repository_branch(settings) != settings.branch:
                raise ValueError("hub.branch: repository is not ready")
            write_commit(settings, {subject.path: content}, f"subject: {uid} aliases{suffix}")
        return subject.uid


@dataclass(frozen=True)
class Retired:
    code: str
    detail: str = ""
    into: str = ""


def retire_identifiers(subject: Subject, identifiers: Sequence[str], *, restore: bool = False) -> Subject:
    matches = set(map(identifier_key, identifiers))
    if restore:
        return replace(subject, retired=tuple(item for item in subject.retired if identifier_key(item) not in matches))
    retired = set(map(identifier_key, subject.retired))
    added = []
    for item in identifiers:
        match = identifier_key(item)
        if match not in retired:
            retired.add(match)
            added.append(item)
    return replace(
        subject,
        keys=tuple(key for key in subject.keys if identifier_key(f"key:{key}") not in matches),
        aliases=tuple(name for name in subject.aliases if identifier_key(f"alias:{name}") not in matches),
        retired=(*subject.retired, *added),
    )


def retire_identifier(
    settings: Settings, uid: str, kind: Literal["key", "alias"], value: str, *, restore: bool = False
) -> Retired:
    """Keep an identifier off a person or an area's root, or allow it again."""
    if kind == "alias":
        value = value.strip()
    if not value or not value.isprintable() or (kind == "key" and any(char.isspace() for char in value)):
        return Retired("bad_identifier")
    code = "restored" if restore else "retired"
    try:
        with (settings.state / "publish.lock").open("a+b") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            subject = subjects(settings).get(uid)
            if subject is not None and subject.type == "person" and subject.status == "folded":
                return Retired(FoldedPerson.code, into=subject.into)
            kinds = {"person", "root"} if kind == "key" else {"person"}
            if subject is None or subject.type not in kinds or subject.status != "active":
                return Retired("unknown_subject")
            if subject.type == "root":
                value = area_key(value)
                if not restore and value not in subject.keys:
                    return Retired("no_such_key")
            if not restore and kind == "alias" and value.casefold() == subject.title.strip().casefold():
                return Retired("alias_is_title")
            after = retire_identifiers(subject, (f"{kind}:{value}",), restore=restore)
            if after != subject:
                if repository_branch(settings) != settings.branch:
                    return Retired("wrong_branch")
                content = update_subject_header(subject, keys=after.keys, aliases=after.aliases, retired=after.retired)
                write_commit(settings, {subject.path: content}, f"subject: {uid} {code} {kind}")
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        return Retired("write_failed", detail=write_failure_detail(error))
    return Retired(code)


def area_key(key: str) -> str:
    """A key as capture writes it, which is how a source's key is matched to its area."""
    key = key.partition("=")[0]
    return key.lower() if key.startswith("domain:") else key


def unaccented(text: str) -> str:
    """Text for matching names, so that Café and cafe are one."""
    return "".join(char for char in unicodedata.normalize("NFD", text.casefold()) if not unicodedata.combining(char))


def _tokens(text: str) -> list[str]:
    return re.findall(r"[a-z0-9]+", unaccented(text))


def scope_slug(name: str) -> str:
    """The scope name a party's name gives, or an empty string when it gives none."""
    slug = "-".join(_tokens(name))
    return "" if slug == "shared" else slug


def scope_named(known: dict[str, Subject], key: Key) -> str:
    """The scope a key belongs to, or an empty string. The shared scope is never named by a key."""
    roots = [s for s in known.values() if s.type == "root" and s.status == "active" and s.scope != "shared"]
    for root in roots:
        if key.value in root.keys:
            return root.scope
    subject = known.get(key.value)
    if subject is not None and subject.status == "folded":
        subject = known.get(subject.into)
    if subject is not None and subject.status == "active" and subject.scope != "shared":
        return subject.scope
    wanted = _tokens(key.name)
    best, length = "", 0
    for root in roots:
        names = (root.scope, *(k.removeprefix("name:") for k in root.keys if k.startswith("name:")))
        for tokens in map(_tokens, names):
            if len(tokens) > length and wanted[: len(tokens)] == tokens:
                best, length = root.scope, len(tokens)
    return best


def settle(settings: Settings, keys: Sequence[Key]) -> Settled:
    """Settle a source's scope from its keys, making a scope for a name that fits none."""
    known = subjects(settings)
    found = {scope for scope in (scope_named(known, key) for key in keys) if scope}
    if all(scope_named(known, key) or not key.name for key in keys):
        return Settled(next(iter(found)) if len(found) == 1 else "shared")
    made: list[str] = []
    with (settings.state / "publish.lock").open("a+b") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        for key in keys:
            # Read again under the lock: another run, or an earlier key of this source, may have made it.
            scope = scope_named(subjects(settings), key)
            if not scope and key.name:
                scope = scope_slug(key.name)
                if not scope:
                    raise ValueError("key: a name must hold a letter or digit and cannot be shared")
                commit_subjects(settings, [(key.name, "root", scope, (key.value,))], f"scope {scope} from a key")
                made.append(scope)
            if scope:
                found.add(scope)
    return Settled(next(iter(found)) if len(found) == 1 else "shared", tuple(made))
