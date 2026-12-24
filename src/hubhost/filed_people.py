"""Use the organization's roster to build offers from captured meetings and Slack authors."""

from __future__ import annotations

import json
import re
from collections import defaultdict
from collections.abc import Iterator, Mapping, Sequence
from contextlib import closing
from dataclasses import dataclass
from functools import cache
from pathlib import Path

from hubcore import queue
from hubcore.layout import Subject, identifier_key, scopes, subjects, topic_key
from hubcore.people import _PLACEHOLDER, Offer, full_name
from hubcore.records import citations
from hubcore.settings import Settings
from hubhost.hub_thread import read_header
from hubhost.mail_keys import People, mail_domain, owner_frame
from hubhost.people import SubjectPeople, address_party
from hubhost.roster import Profile, normalize_key
from hubhost.slack_author_cache import OwnerNames, SlackAuthor, load_authors
from hubhost.slack_author_names import EMAIL_RE, name_tokens, normalize_email
from hubhost.slack_identity import mirror_authors
from hubhost.slack_settings import SlackSettings

_SOURCE = "meetings"
_SLUG = re.compile(r"^[a-z0-9][a-z0-9-]{0,80}$")


@dataclass(frozen=True)
class Attendee:
    label: str
    emails: tuple[str, ...]
    slug: str = ""


@dataclass(frozen=True)
class Meeting:
    path: str
    source_id: str
    attendees: tuple[Attendee, ...]


@dataclass(frozen=True)
class PeopleSnapshot:
    settings: Settings
    own: People
    known: dict[str, Subject]
    outside: set[str]
    lookup: SubjectPeople
    owner_labels: set[str]


@dataclass(frozen=True)
class FiledOffer:
    offer: Offer
    path: Path
    reason: str


@dataclass(frozen=True)
class MeetingOffers:
    addresses: list[FiledOffer]
    names: list[FiledOffer]
    pages: int


@dataclass(frozen=True)
class SlackOffers:
    offers: list[FiledOffer]
    pages: int


def _normalize_name(s: str) -> str:
    return "-".join(name_tokens(s))


def _email_localpart(email: str) -> str:
    return normalize_email(email).split("@", 1)[0]


def _display_name_slug(name: str) -> str:
    tokens = name_tokens(name)
    slug = f"{tokens[0]}-{tokens[-1]}" if len(tokens) >= 2 else ""
    return slug if _SLUG.fullmatch(slug) else ""


def _structural_link(name: str, email: str) -> bool:
    """Check whether a name matches the structure of an email local part."""
    lpt = name_tokens(_email_localpart(email))
    nt = name_tokens(name)
    if not nt or not lpt:
        return False
    if lpt == nt:
        return True
    if len(nt) == 1:
        return False
    first, last = nt[0], nt[-1]
    flat = "".join(lpt)
    # A nickname can differ from the local part when the initial and surname agree.
    return flat in (first + last, first[:1] + last, last) or (lpt[-1] == last and lpt[0][:1] == first[:1])


def _attendee(row: object) -> Attendee:
    if not isinstance(row, dict):
        row = {"label": row} if isinstance(row, str) else {}
    label = str(row.get("label") or "").strip()
    raw_emails = row.get("emails")
    addresses = raw_emails if isinstance(raw_emails, list) else []
    emails = (
        email
        for value in (*addresses, label)
        if isinstance(value, str) and EMAIL_RE.fullmatch(email := normalize_email(value))
    )
    return Attendee(label, tuple(dict.fromkeys(emails)), str(row.get("slug") or "").strip())


def _owner_labels(owner_name: str, own: People, lookup: SubjectPeople) -> set[str]:
    labels = {owner_name, *(_email_localpart(email) for email in own.own_mail)}
    for email in own.own_mail:
        if person := lookup.people.get(lookup.resolve_email(email) or ""):
            labels.update((person.title, *person.aliases))
    return {_normalize_name(label) for label in labels} - {""}


def _meetings(root: Path, trees: Sequence[str], own: People, owner_labels: set[str]) -> Iterator[Meeting]:
    for tree in trees:
        for path in sorted((root / tree).rglob("*.md")):
            if path.name.endswith("-transcript.md") or not path.is_file() or not path.resolve().is_relative_to(root):
                continue
            header = read_header(path)
            rows = header.get("attendees")
            if not isinstance(rows, list):
                continue
            attendees = tuple(map(_attendee, rows))
            labels = owner_labels | {
                label
                for attendee in attendees
                if not own.own_mail.isdisjoint(attendee.emails) and (label := _normalize_name(attendee.label))
            }
            meeting_id = header.get("meeting_id")
            yield Meeting(
                path.relative_to(root).as_posix(),
                f"meeting:{meeting_id}" if meeting_id else "",
                tuple(
                    attendee
                    for attendee in attendees
                    if _normalize_name(attendee.label) not in labels and own.own_mail.isdisjoint(attendee.emails)
                ),
            )


def _label_hits(label: str, roster: Mapping[str, Profile]) -> set[str]:
    key = topic_key(label)
    if "@" in label or _PLACEHOLDER.fullmatch(key):
        return set()
    return ({key} if key in roster else set()) | {
        slug for slug, row in roster.items() if key and topic_key(row["name"]) == key
    }


def _roster_email_forms(name: str) -> set[str]:
    words = name_tokens(name)
    if len(words) < 2:
        return set()
    first, last = words[0], words[-1]
    canonical = normalize_key(f"{first} {last}")
    return {first + last, first[0] + last, canonical, canonical.replace("-", "."), canonical.replace("-", "_")}


def _roster_slug(email: str, label: str, label_hits: set[str], roster: Mapping[str, Profile]) -> str:
    local = _email_localpart(email)
    hits = label_hits.copy()
    unknown_name = (
        label.casefold() in {"", local}
        or EMAIL_RE.fullmatch(normalize_email(label))
        or _PLACEHOLDER.fullmatch(topic_key(label))
    )
    words = name_tokens(label)
    for slug, row in roster.items():
        name = row["name"]
        if local != slug and local not in _roster_email_forms(name):
            continue
        if unknown_name:
            hits.add(slug)
            continue
        roster_words = name_tokens(name)
        if len(words) >= 2 and len(roster_words) >= 2 and words[-1] == roster_words[-1]:
            first, roster_first = words[0], roster_words[0]
            if first == roster_first or (min(len(first), len(roster_first)) == 1 and first[0] == roster_first[0]):
                hits.add(slug)
    return next(iter(hits)) if len(hits) == 1 else ""


def _address_name(label: str, roster_slug: str, roster: Mapping[str, Profile]) -> str:
    # Use the hub's guard before offering so rejected labels can fall back to recovered names.
    if full_name(label):
        return label
    name = roster[roster_slug]["name"] if roster_slug else ""
    return name if full_name(name) else ""


def _meeting_name(email: str, names: tuple[str, ...]) -> str:
    matches = {_normalize_name(name): name for name in names if _structural_link(name=name, email=email)}
    return next(iter(matches.values())) if len(matches) == 1 else ""


def _colleague_scope(name: str, people: Mapping[str, Subject], own_org: str) -> str:
    key = topic_key(name)
    matched = [
        person
        for person in people.values()
        if any(topic_key(label) == key for label in (person.title, *person.aliases))
    ]
    if len(matched) == 1 and matched[0].org.casefold() in ("", own_org.casefold()):
        return matched[0].scope
    return "shared"


def _filing_party(email: str, name: str, roster_slug: str, people: PeopleSnapshot) -> tuple[str, str] | None:
    party = address_party(people.settings, email, known=people.known)
    if party is None:
        return None
    scope, _ = party
    if scope != "shared":
        if scope not in people.outside:
            return None
        if not roster_slug:
            return party
    return _colleague_scope(name, people.lookup.people, people.own.own_org), people.own.own_org


def _address_offers(meeting: Meeting, roster: Mapping[str, Profile], people: PeopleSnapshot) -> Iterator[Offer]:
    names = tuple(attendee.label for attendee in meeting.attendees if not attendee.emails and full_name(attendee.label))
    for attendee in meeting.attendees:
        if not attendee.emails:
            continue
        label_hits = _label_hits(attendee.label, roster)
        grouped: dict[tuple[str, str, str], list[str]] = defaultdict(list)
        for email in attendee.emails:
            roster_slug = _roster_slug(email, attendee.label, label_hits, roster)
            name = _address_name(attendee.label, roster_slug, roster) or _meeting_name(email, names)
            if not name or _normalize_name(name) in people.owner_labels:
                continue
            if party := _filing_party(email, name, roster_slug, people):
                grouped[(name, *party)].append(f"email:{email}")
        for (name, scope, org), keys in grouped.items():
            yield Offer(name, tuple(keys), scope, _SOURCE, org)


def _queued_meetings(settings: Settings) -> dict[str, tuple[str, str]]:
    # A hub can have captured meetings or recovered records before it has a queue.
    if not (settings.state / "queue.sqlite").exists():
        return {}
    found: dict[str, tuple[str, str]] = {}
    with closing(queue.open_db(settings, readonly=True)) as db:
        for row in db.execute(
            """SELECT path, source_id, scope FROM source_versions
               WHERE family = 'meeting' ORDER BY seen_at DESC, rowid DESC"""
        ):
            path = row["path"]
            note = path.removesuffix("-transcript.md") + ".md" if path.endswith("-transcript.md") else path
            found.setdefault(note, (row["source_id"], row["scope"]))
    return found


def _meeting_scopes(
    settings: Settings, known: dict[str, Subject], outside: set[str], meetings: list[Meeting]
) -> dict[str, str]:
    queued = _queued_meetings(settings)
    found: dict[str, str] = {}
    fallback: dict[str, str] = {}
    for meeting in meetings:
        source_id, scope = queued.get(meeting.path, (meeting.source_id, ""))
        if scope in outside:
            found[meeting.path] = scope
        elif source_id:
            fallback[meeting.path] = source_id
    if not fallback:
        return found

    wanted = set(fallback.values())
    filed: dict[str, set[str]] = defaultdict(set)
    for (source_id, _), files in citations(settings).items():
        if source_id in wanted:
            for file in files:
                subject = known.get(file.parent.parent.name)
                filed[source_id].add(subject.scope if subject else "")
    for path, source_id in fallback.items():
        choices = filed[source_id]
        if len(choices) == 1 and choices <= outside:
            found[path] = next(iter(choices))
    return found


def _name_offer(attendee: Attendee, scope: str, addresses: list[Offer]) -> Offer:
    name = _normalize_name(attendee.label)
    matches = [
        offer
        for offer in addresses
        if _normalize_name(offer.name) == name
        and any(_structural_link(name=attendee.label, email=key.removeprefix("email:")) for key in offer.keys)
    ]
    # A paired slug follows the address holder, which may have a different scope from the meeting.
    keys, org = (), ""
    if len(matches) == 1:
        (address,) = matches
        scope, org, keys = address.scope, address.org, address.keys
    slug = attendee.slug
    if not slug:
        slug = _display_name_slug(attendee.label) or "-".join(re.findall(r"[^\W_]+", attendee.label.casefold()))
        if scope not in {"shared", "owner"}:
            slug = f"{slug}-{scope}"
    return Offer(attendee.label, (*keys, f"slug:{slug}"), scope, _SOURCE, org)


def people_snapshot(settings: Settings, *, known: dict[str, Subject] | None = None) -> PeopleSnapshot:
    own = owner_frame(settings)
    known = subjects(settings) if known is None else known
    outside = set(scopes(settings, known)) - {"shared", "owner"}
    lookup = SubjectPeople(settings, own, known=known)
    owner_labels = _owner_labels(settings.owner.name, own, lookup)
    return PeopleSnapshot(settings, own, known, outside, lookup, owner_labels)


def meeting_offers(people: PeopleSnapshot, roster: Mapping[str, Profile], trees: Sequence[str]) -> MeetingOffers:
    """Return addresses and names in the phases in which the hub should see them."""
    resolve_label = cache(people.lookup.resolve_label)
    addressed: dict[Offer, FiledOffer] = {}
    named: dict[Offer, FiledOffer] = {}
    pages = 0
    pending: list[tuple[Meeting, list[Attendee], list[Offer]]] = []
    for meeting in _meetings(people.settings.root, trees, people.own, people.owner_labels):
        pages += 1
        path = Path(meeting.path)
        addresses = list(_address_offers(meeting, roster, people))
        for offer in addresses:
            addressed.setdefault(offer, FiledOffer(offer, path, "meeting_attendee"))
        outside_names: list[Attendee] = []
        for attendee in meeting.attendees:
            if attendee.emails or not full_name(attendee.label) or "slug" in resolve_label(attendee.label):
                continue
            if len(_label_hits(attendee.label, roster)) == 1:
                scope = _colleague_scope(attendee.label, people.lookup.people, people.own.own_org)
                offer = _name_offer(attendee, scope, addresses)
                named.setdefault(offer, FiledOffer(offer, path, "meeting_roster_name"))
            else:
                outside_names.append(attendee)
        if outside_names:
            pending.append((meeting, outside_names, addresses))
    if pending:
        settled = _meeting_scopes(people.settings, people.known, people.outside, [meeting for meeting, _, _ in pending])
        for meeting, attendees, addresses in pending:
            if scope := settled.get(meeting.path):
                for attendee in attendees:
                    offer = _name_offer(attendee, scope, addresses)
                    named.setdefault(offer, FiledOffer(offer, Path(meeting.path), "meeting_outside_name"))
    return MeetingOffers(list(addressed.values()), list(named.values()), pages)


def _workspace_members(path: Path) -> dict[str, str]:
    try:
        users = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}  # Fail closed for workspace membership when the cache is unreadable.
    if not isinstance(users, list):
        return {}
    excluded = (
        "deleted",
        "is_bot",
        "is_app_user",
        "is_restricted",
        "is_ultra_restricted",
        "is_stranger",
    )
    members: dict[str, str] = {}
    for user in users:
        if not isinstance(user, dict) or any(user.get(flag) for flag in excluded):
            continue
        sid, name = user.get("id"), user.get("real_name")
        if isinstance(sid, str):
            members[sid] = name.strip() if isinstance(name, str) else ""
    return members


def _slack_email_offer(
    author: SlackAuthor | None,
    slack_key: str,
    trusted_name: bool,
    people: PeopleSnapshot,
    roster: Mapping[str, Profile],
    held: set[str],
) -> Offer | None:
    if author is None or not author.verified:
        return None
    email = normalize_email(author.email)
    if not EMAIL_RE.fullmatch(email) or email in people.own.own_mail:
        return None
    label = author.name.strip()
    if _normalize_name(label) in people.owner_labels:
        return None
    owns_domain = mail_domain(email) in people.own.own_domains
    keys = (f"email:{email}", slack_key)
    identity = {identifier_key(f"key:{key}") for key in keys}
    roster_slug = ""
    if trusted_name or owns_domain:
        hits = _label_hits(label, roster) if trusted_name else set()
        roster_slug = _roster_slug(email, "", hits, roster)
    # An external display name may title a new page. Keyed joins carry only the identifiers.
    name = ""
    if trusted_name or identity.isdisjoint(held):
        name = _address_name(label, roster_slug, roster)
        if not name or _normalize_name(name) in people.owner_labels:
            return None
    if party := _filing_party(email, name, roster_slug, people):
        scope, org = party
        return Offer(name, keys, scope, "slack", org)
    return None


def _slack_roster_offer(
    label: str, slack_key: str, roster: Mapping[str, Profile], people: PeopleSnapshot
) -> Offer | None:
    if not full_name(label) or _normalize_name(label) in people.owner_labels:
        return None
    hits = _label_hits(label, roster)
    if len(hits) != 1:
        return None
    (slug,) = hits
    name = roster[slug]["name"]
    org = people.own.own_org
    scope = _colleague_scope(name, people.lookup.people, org)
    return Offer(name, (slack_key,), scope, "slack", org)


def slack_offers(
    people: PeopleSnapshot,
    roster: Mapping[str, Profile],
    config: SlackSettings,
    meeting_addresses: Sequence[FiledOffer] = (),
) -> SlackOffers:
    """Offer filed Slack authors by verified email or workspace roster match."""
    cached = load_authors(config.author_cache)
    members = _workspace_members(config.users_cache)
    if not cached and not members:
        return SlackOffers([], 0)
    paths: dict[str, Path] = {}
    pages = 0
    for path, authors in mirror_authors(people.settings.root):
        pages += 1
        for sid in authors:
            paths.setdefault(sid, path)
    owner = OwnerNames.from_config(config.identity, cached)
    held = {
        identifier_key(f"key:{key}")
        for person in people.known.values()
        if person.type == "person"
        for key in person.keys
    }
    held.update(identifier_key(f"key:{key}") for filed in meeting_addresses for key in filed.offer.keys)
    offers: list[FiledOffer] = []
    for sid in sorted(paths):
        if sid in owner.ids:
            continue
        slack_key = f"slack:{sid}"
        member_name = members.get(sid)
        offer = _slack_email_offer(cached.get(sid), slack_key, member_name is not None, people, roster, held)
        reason = "slack_verified_email"
        if offer is None and member_name and f"key:{slack_key}" not in held:
            offer = _slack_roster_offer(member_name, slack_key, roster, people)
            reason = "slack_roster_member"
        if offer is not None:
            offers.append(FiledOffer(offer, paths[sid], reason))
            held.update(identifier_key(f"key:{key}") for key in offer.keys)
    return SlackOffers(offers, pages)
