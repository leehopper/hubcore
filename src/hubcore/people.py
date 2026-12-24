from __future__ import annotations

import fcntl
import re
import subprocess
import unicodedata
from collections.abc import Callable, Iterable, Sequence
from contextlib import nullcontext
from dataclasses import dataclass, field, replace
from pathlib import Path

from hubcore import retirement
from hubcore.activity import map_content
from hubcore.layout import (
    Subject,
    identifier_key,
    prepare_subject,
    subjects,
    topic_key,
    update_subject_header,
    valid_org,
)
from hubcore.mail_keys import PUBLIC_MAIL, ROBOT_SENDER, People, mail_domain, outside_party, owner_frame
from hubcore.people_holds import HeldOffer, reconcile
from hubcore.publish import repository_branch, write_commit, write_failure_detail
from hubcore.scope import FoldedPerson, Key, area_key, scope_named
from hubcore.settings import Settings

_PLACEHOLDER = re.compile(
    r"(?:speaker|(?:external )?guest(?: user| speaker)?|"
    r"(?:unknown|anonymous|unidentified)(?: speaker| attendee| participant)?|"
    r"unattributed|participant|attendee)(?:[\s_#-]*\d+)?",
    re.IGNORECASE,
)
_ROLE_MAILBOXES = {
    "abuse",
    "admin",
    "billing",
    "contact",
    "help",
    "info",
    "office",
    "postmaster",
    "sales",
    "support",
    "team",
}


@dataclass(frozen=True)
class Offer:
    name: str
    keys: tuple[str, ...]
    scope: str
    source: str
    org: str = ""
    aliases: tuple[str, ...] = ()
    update_keyed: bool = field(default=True, kw_only=True)


@dataclass(frozen=True)
class Offered:
    code: str
    uid: str = ""
    others: tuple[str, ...] = ()
    detail: str = ""


def _key(key: str) -> str:
    return identifier_key(f"key:{key}")


def _keys(keys: Iterable[str]) -> dict[str, str]:
    matched: dict[str, str] = {}
    for key in keys:
        matched.setdefault(_key(key), key)
    return matched


def _valid_key(key: str) -> bool:
    kind, _, value = key.partition(":")
    return bool(kind and value) and valid_org(key)


def _kind(key: str) -> str:
    return _key(key).split(":", 2)[1]


def _active_survivor(known: dict[str, Subject], person: Subject) -> Subject | None:
    seen: set[str] = set()
    while person.status == "folded" and person.uid not in seen:
        seen.add(person.uid)
        target = known.get(person.into)
        if target is None or target.type != "person":
            return None
        person = target
    return person if person.status == "active" else None


def _name_matches(person: Subject, name: str) -> bool:
    return bool(name) and any(topic_key(label) == name for label in (person.title, *person.aliases))


def normalize_full_name(name: str) -> str:
    """Reorder surname-first names while preserving uppercase credential suffixes."""
    last, comma, given = name.partition(",")
    if not comma or "," in given or not name.isprintable() or len(last.split()) != 1:
        return name
    given_words = given.split(maxsplit=1)
    if not given_words:
        return name
    first = given_words[0]
    if first.isupper() or not any(char.isalpha() for char in first):
        return name
    return f"{given.strip()} {last.strip()}"


def full_name(name: str) -> bool:
    """Whether a display name meets the capture rule for a person's full name."""
    return (
        len(name.split()) >= 2
        and name.isprintable()
        and "|" not in name
        and "@" not in name
        and any(char.isalpha() for char in name)
        and not any(char.isdigit() for char in name)
        and not _PLACEHOLDER.fullmatch(topic_key(name))
    )


def role_mailbox(key: str) -> bool:
    if _kind(key) != "email":
        return False
    local, at, _ = key.partition(":")[2].lower().rpartition("@")
    return bool(at and (local.partition("+")[0] in _ROLE_MAILBOXES or ROBOT_SENDER.search(local)))


def _email_domains(keys: Iterable[str]) -> set[str]:
    return {domain for key in keys if _kind(key) == "email" and (domain := mail_domain(key.partition(":")[2]))}


def _colleague(person: Subject, own: People, domains: set[str]) -> bool:
    if person.org:
        return person.org.casefold() == own.own_org.casefold()
    return bool(domains & own.own_domains)


def _domain_fits(
    domain: str, person: Subject, offer: Offer, held: set[str], own: People, known: dict[str, Subject]
) -> bool:
    if domain in PUBLIC_MAIL:
        return True
    colleague = _colleague(person, own, held)
    if domain in own.own_domains:
        if colleague or (person.scope == "shared" and not person.org):
            return True
        party = None
    else:
        party = outside_party(known, domain)
    outside = party[0] if party else ""
    roster_colleague = bool(own.own_org) and offer.org.casefold() == own.own_org.casefold()
    if colleague and outside and (offer.scope == outside or roster_colleague):
        return True
    if person.scope != "shared" and offer.scope not in ("", "shared", person.scope):
        return False
    return domain in held or outside == person.scope


def _unaccented(text: str) -> str:
    return "".join(char for char in unicodedata.normalize("NFD", text.casefold()) if not unicodedata.combining(char))


def _email_fits(key: str, names: tuple[str, ...]) -> bool:
    forms: set[str] = set()
    for name in names:
        words = [word for word in _unaccented(name).split() if word.isalpha()]
        if len(words) < 2:
            continue
        first, *later = words
        for word in later:
            forms.update((first + word, first[0] + word))
            forms.update(first + separator + word for separator in (".", "_", "-"))
    local, _, _ = key.partition(":")[2].rpartition("@")
    return _unaccented(local) in forms


def _can_extend_by_name(
    person: Subject, offer: Offer, keys: tuple[str, ...], own: People, known: dict[str, Subject]
) -> bool:
    emails = tuple(key for key in keys if _kind(key) == "email")
    held_kinds = {_kind(key) for key in person.keys}
    names = (offer.name, person.title, *person.aliases)
    if emails:
        held = _email_domains(person.keys)
        for key in emails:
            domain = mail_domain(key.partition(":")[2])
            if not domain or not _domain_fits(domain, person, offer, held, own, known):
                return False
            if "email" in held_kinds and not _email_fits(key, names):
                return False
    kinds = {_kind(key) for key in keys} - {"slug"}
    return (
        kinds.isdisjoint(held_kinds)
        or ("email" in held_kinds and bool(emails))
        or any(_email_fits(key, names) for key in emails)
    )


def _match_keys(
    known: dict[str, Subject], keys: dict[str, str], archived: frozenset[str]
) -> tuple[Offered | None, tuple[str, ...]]:
    identity = next(iter(keys))
    detached: set[str] = set()
    matches: list[tuple[Subject | None, set[str]]] = []
    for page in known.values():
        if page.type != "person" or not (held := keys.keys() & set(map(_key, page.keys))):
            continue
        if page.status != "active":
            held.difference_update(archived)
            if not held:
                continue
        person = _active_survivor(known, page)
        if identity in map(identifier_key, (person or page).retired):
            detached.update(held)
        else:
            matches.append((person, held))

    # A retirement only suppresses a key if its person still matches after detaching former owners.
    retired = {
        identifier_key(item)
        for person, held in matches
        if person is not None and held - detached
        for item in person.retired
    }
    blocked = detached | retired
    available = tuple(key for match, key in keys.items() if match not in blocked)
    holders: set[str] = set()
    for person, held in matches:
        if held <= blocked:
            continue
        if person is None:
            return Offered("inactive"), available
        holders.add(person.uid)
    if len(holders) > 1:
        return Offered("key_held_elsewhere", others=tuple(sorted(holders))), available
    if holders:
        return Offered("joined", next(iter(holders))), available
    return None, available


def _match_name(known: dict[str, Subject], offer: Offer, keys: tuple[str, ...], own: People) -> Offered:
    if not keys:
        return Offered("retired")
    offered = set(map(_key, offer.keys))
    namesakes: list[Subject] = []
    name = topic_key(offer.name)
    full_name = len(name.split()) >= 2
    for person in known.values():
        if person.type != "person":
            continue
        if person.status == "active" and _name_matches(person, name):
            if not offered.isdisjoint(map(identifier_key, person.retired)):
                return Offered("retired")
            if full_name:
                namesakes.append(person)

    named = [person for person in namesakes if person.keys and person.scope == offer.scope]
    if all(_kind(key) == "slug" for key in keys):
        if not full_name:
            return Offered("bad_name")
        if offer.org:
            return Offered("name_only_with_org")
        if len(named) == 1:
            return Offered("joined", named[0].uid)
        if named:
            return Offered("ambiguous_name", others=tuple(sorted(person.uid for person in named)))
    else:
        domains = _email_domains(keys)
        if domains & PUBLIC_MAIL and len(namesakes) > 1:
            return Offered("name_held", others=tuple(sorted(person.uid for person in namesakes)))
        if domains:
            named = [
                person
                for person in namesakes
                if person.scope == offer.scope or _colleague(person, own, _email_domains(person.keys))
            ]
        if len(named) == 1 and _can_extend_by_name(named[0], offer, keys, own, known):
            return Offered("extended", named[0].uid)
    if namesakes:
        return Offered("name_held", others=tuple(sorted(person.uid for person in namesakes)))
    return Offered("made" if name else "no_name")


def _lookup_name(
    known: dict[str, Subject], offer: Offer, matched: Offered | None, keys: tuple[str, ...], own: People
) -> Offered:
    if not keys:
        return Offered("retired")
    name = topic_key(offer.name)
    if len(name.split()) < 2:
        return Offered("unmatched")
    matches = [
        person.uid
        for person in known.values()
        if person.type == "person" and person.status == "active" and _name_matches(person, name)
    ]
    if len(matches) != 1:
        return Offered("ambiguous_name", others=tuple(sorted(matches))) if matches else Offered("unmatched")
    (uid,) = matches
    if matched is not None and matched.uid != uid:
        return Offered("key_held_elsewhere", others=(matched.uid,)) if matched.uid else matched
    person = known[uid]
    if not set(map(_key, keys)).isdisjoint(map(identifier_key, person.retired)):
        return Offered("retired")
    held = set(map(_key, person.keys))
    if any(not _can_extend_by_name(person, offer, (key,), own, known) for key in keys if _key(key) not in held):
        return Offered("unmatched")
    return Offered("joined", uid)


def _aliases(
    names: Iterable[str],
    title: str,
    keys: tuple[str, ...],
    existing: tuple[str, ...] = (),
    retired: tuple[str, ...] = (),
) -> tuple[str, ...]:
    seen = {topic_key(name) for name in (title, *existing)}
    seen.update(topic_key(item.removeprefix("alias:")) for item in retired if item.startswith("alias:"))
    seen.update(topic_key(key.removeprefix("slug:")) for key in keys if key.startswith("slug:"))
    added: list[str] = []
    for raw in names:
        if not raw.isprintable():
            continue
        name = " ".join(raw.split())
        match = topic_key(name)
        if (
            not any(char.isalpha() for char in name)
            or match in seen
            or "@" in name
            or match.startswith("slug:")
            or re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)+", name)
        ):
            continue
        seen.add(match)
        added.append(name)
    return (*existing, *added)


def _changes(before: Subject | None, after: Subject) -> str:
    return " ".join(
        word
        for word, changed in (
            ("made", before is None),
            ("keys", after.keys != (before.keys if before else ())),
            ("aliases", after.aliases != (before.aliases if before else ())),
            ("org", after.org != (before.org if before else "")),
            ("scope", before is not None and after.scope != before.scope),
        )
        if changed
    )


def _person_scope(known: dict[str, Subject], org: str, own_org: str) -> str:
    if not org:
        return ""
    if org.casefold() == own_org.casefold():
        return "shared"
    scope = scope_named(known, Key("", org))
    return "" if scope == "owner" else scope


def _archived_identifiers(settings: Settings, known: dict[str, Subject]) -> frozenset[str]:
    retired = set()
    for uid, page in retirement.archived_subjects(settings).items():
        if uid in known or page.kind != "person":
            continue
        for identifier in page.retired:
            if identifier.startswith("alias:"):
                name = identifier.removeprefix("alias:")
                retired.update((f"alias:{topic_key(name)}", f"alias:{topic_key(normalize_full_name(name))}"))
            else:
                retired.add(identifier_key(identifier))
    return frozenset(retired)


def _land(
    settings: Settings,
    known: dict[str, Subject],
    own: People,
    pages: dict[str, bytes],
    offer: Offer,
    write: Callable[[Settings, dict[Path, bytes], str], None],
    *,
    lookup_only: bool,
    require_full_name: bool,
    update_keyed: bool,
    archived: frozenset[str],
) -> Offered:
    if not offer.keys:
        return Offered("no_key")
    if any(not _valid_key(key) for key in offer.keys):
        return Offered("refused", detail="subject: a key must be one printable kind:value token")
    if not valid_org(offer.source):
        return Offered("refused", detail="subject: source must be one printable token")
    eligible = tuple(key for key in offer.keys if not role_mailbox(key))
    if not eligible:
        return Offered("role_mailbox")
    name = normalize_full_name(offer.name) if require_full_name else offer.name
    offered_archives = frozenset(map(_key, eligible)) & archived
    if offered_archives:
        active = {
            _key(key)
            for person in known.values()
            if person.type == "person" and person.status == "active"
            for key in person.keys
        }
        blocked = offered_archives - active
        if _key(eligible[0]) in blocked:
            return Offered("retired")
        eligible = tuple(key for key in eligible if _key(key) not in blocked)
    offer = replace(offer, name=name, keys=eligible)
    matched, keys = _match_keys(known, _keys(offer.keys), offered_archives)
    if require_full_name and offer.name.strip() and not full_name(offer.name):
        return Offered("bad_name")
    offered_name = topic_key(offer.name)
    if (
        matched is None
        and f"alias:{offered_name}" in archived
        and not any(
            page.type == "person" and page.status == "active" and _name_matches(page, offered_name)
            for page in known.values()
        )
    ):
        return Offered("retired")
    lookup_only = lookup_only or (matched is None and not offer.scope and bool(offer.name.strip()))
    if lookup_only:
        result = _lookup_name(known, offer, matched, keys, own)
    else:
        result = matched if matched is not None else _match_name(known, offer, keys, own)
    if result.code not in {"joined", "extended", "made"}:
        return result
    if matched is not None and not (update_keyed and offer.update_keyed):
        return result
    if offer.org and not valid_org(offer.org):
        return Offered("refused", detail="subject: org must be one printable token on a person")

    before = known.get(result.uid)
    archived_names = tuple(item for item in archived if item.startswith("alias:"))
    try:
        if before is None:
            title = offer.name.strip()
            aliases = _aliases(offer.aliases, title, offer.keys, retired=archived_names)
            after, content = prepare_subject(
                settings,
                title,
                "person",
                _person_scope(known, offer.org, own.own_org) or offer.scope,
                keys,
                org=offer.org,
                aliases=aliases,
                subjects_known=known,
            )
        else:
            blocked = set(map(_key, before.keys)) | set(map(identifier_key, before.retired))
            org = offer.org
            if matched is None and _email_domains(keys) and _colleague(before, own, _email_domains(before.keys)):
                org = own.own_org
            org = before.org if lookup_only else before.org or org
            after = replace(
                before,
                keys=(*before.keys, *(key for key in keys if _key(key) not in blocked)),
                aliases=before.aliases
                if lookup_only
                else _aliases(
                    (offer.name, *offer.aliases),
                    before.title,
                    (*before.keys, *offer.keys),
                    before.aliases,
                    (*before.retired, *archived_names),
                ),
                org=org,
                scope=_person_scope(known, org, own.own_org) or before.scope,
            )
            if before == after:
                return Offered("joined", after.uid)
            content = update_subject_header(
                before,
                content=pages.get(before.uid),
                keys=after.keys,
                aliases=after.aliases,
                org=after.org,
                scope=after.scope,
            )
    except ValueError as error:
        return Offered("refused", detail=str(error))
    if repository_branch(settings) != settings.branch:
        raise ValueError("hub.branch: repository is not ready")
    files = {after.path: content}
    if before is None or after.scope != before.scope:
        files[settings.root / "map.md"] = map_content(settings, known | {after.uid: after})
    write(settings, files, f"subject: {after.uid} {_changes(before, after)} from {offer.source}")
    known[after.uid] = after
    pages[after.uid] = content
    return Offered("made" if before is None else "extended", after.uid)


def _nothing(settings: Settings, after: dict[Path, bytes], message: str) -> None:
    del settings, after, message


def offer_people(
    settings: Settings,
    offers: Sequence[Offer],
    *,
    dry_run: bool = False,
    lookup_only: bool = False,
    require_full_name: bool = False,
    update_keyed: bool = True,
) -> list[Offered]:
    """Land people in order. A batch or single offer can preserve an existing holder of its only key."""
    if any(len(offer.keys) != 1 and not (update_keyed and offer.update_keyed) for offer in offers):
        raise ValueError("update_keyed=False requires exactly one key per offer")
    if not offers:
        return []
    landed: list[Offered] = []
    write = _nothing if dry_run else write_commit
    path = settings.state / "publish.lock"
    try:
        try:
            lock = path.open("rb" if dry_run else "a+b")
        except FileNotFoundError:
            if not dry_run:
                raise
            lock = None
        with lock if lock is not None else nullcontext():
            if lock is not None:
                fcntl.flock(lock, fcntl.LOCK_SH if dry_run else fcntl.LOCK_EX)
            known = subjects(settings)
            own = owner_frame(settings)
            archived = _archived_identifiers(settings, known)
            pages: dict[str, bytes] = {}
            for offer in offers:
                result = _land(
                    settings,
                    known,
                    own,
                    pages,
                    offer,
                    write,
                    lookup_only=lookup_only,
                    require_full_name=require_full_name,
                    update_keyed=update_keyed,
                    archived=archived,
                )
                if not dry_run and result.code in {"name_held", "made", "joined", "extended"}:
                    keys = tuple(key for key in offer.keys if not role_mailbox(key))
                    if result.code == "name_held":
                        reconcile(
                            settings, known, held=HeldOffer(offer.name, keys, offer.source, offer.scope, result.others)
                        )
                    else:
                        reconcile(settings, known, landed=keys)
                landed.append(result)
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        landed.append(Offered("write_failed", detail=write_failure_detail(error)))
        landed.extend(Offered("not_tried") for _ in range(len(offers) - len(landed)))
    return landed


@dataclass(frozen=True)
class Attached:
    code: str
    detail: str = ""
    into: str = ""
    others: tuple[str, ...] = ()


def attach_key(settings: Settings, uid: str, key: str) -> Attached:
    """Give a person a confirmed key, or an area's root the key that places its sources."""
    if not _valid_key(key):
        return Attached("bad_key")
    try:
        with (settings.state / "publish.lock").open("a+b") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            known = subjects(settings)
            person = known.get(uid)
            if person is not None and person.type == "person" and person.status == "folded":
                return Attached(FoldedPerson.code, into=person.into)
            if person is None or person.type not in {"person", "root"} or person.status != "active":
                return Attached("unknown_subject")
            if person.type == "root":
                if person.scope == "shared":
                    return Attached("shared_takes_no_key")
                key = area_key(key)
            match = _key(key)
            others = tuple(
                sorted(
                    other.uid
                    for other in known.values()
                    if other.uid != uid
                    and other.type == person.type
                    and other.status == "active"
                    and match in map(_key, other.keys)
                )
            )
            if others:
                return Attached("key_held_elsewhere", others=others)
            keys = person.keys if match in map(_key, person.keys) else (*person.keys, key)
            retired = tuple(item for item in person.retired if identifier_key(item) != match)
            if keys != person.keys or retired != person.retired:
                if repository_branch(settings) != settings.branch:
                    return Attached("wrong_branch")
                content = update_subject_header(person, keys=keys, retired=retired)
                write_commit(settings, {person.path: content}, f"subject: {uid} attached key")
                known[uid] = replace(person, keys=keys, retired=retired)
            if person.type == "person":
                reconcile(settings, known)
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        return Attached("write_failed", detail=write_failure_detail(error))
    return Attached("attached")


@dataclass(frozen=True)
class NamedPerson:
    uid: str
    title: str
    scope: str


@dataclass(frozen=True)
class NameGroup:
    name: str
    people: tuple[NamedPerson, ...]


@dataclass(frozen=True)
class SameNames:
    code: str
    groups: tuple[NameGroup, ...] = ()
    detail: str = ""
    held: tuple[HeldOffer, ...] = ()


def same_names(settings: Settings, scope: str | None = None) -> SameNames:
    by_name: dict[str, list[NamedPerson]] = {}
    try:
        try:
            lock = (settings.state / "publish.lock").open("rb")
        except FileNotFoundError:
            lock = None
        with lock if lock is not None else nullcontext():
            if lock is not None:
                fcntl.flock(lock, fcntl.LOCK_EX)
            known = subjects(settings)
            held = reconcile(settings, known) if lock is not None else ()
        for person in known.values():
            if person.type != "person" or person.status != "active" or (scope is not None and person.scope != scope):
                continue
            names = {topic_key(name) for name in (person.title, *person.aliases)}
            for name in names:
                if len(name.split()) >= 2:
                    by_name.setdefault(name, []).append(NamedPerson(person.uid, person.title, person.scope))
    except (OSError, ValueError) as error:
        return SameNames("read_failed", detail=str(error))
    return SameNames(
        "listed",
        tuple(
            NameGroup(name, tuple(sorted(people, key=lambda person: (person.scope, person.uid))))
            for name, people in sorted(by_name.items())
            if len(people) > 1
        ),
        held=tuple(offer for offer in held if scope is None or scope == offer.scope),
    )
