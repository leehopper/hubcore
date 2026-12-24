"""Meeting identities backed by a hub's person subjects."""

from __future__ import annotations

import hashlib
import json
import re
from collections import defaultdict
from collections.abc import Mapping
from dataclasses import replace
from types import MappingProxyType

from hubcore.layout import Subject, identifier_key, subjects
from hubcore.mail_keys import outside_party
from hubcore.settings import Settings
from hubhost.mail_keys import PUBLIC_MAIL, People, domain_key, mail_domain, owner_frame
from hubhost.meeting_identity import MeetingPeople, match_label


def display_address(value: str) -> tuple[str, str]:
    """Split a filed display-name/address string, or return a bare address with no name."""
    value = value.strip()
    name, opening, address = value.rpartition("<")
    return (name.strip(), address[:-1].strip()) if opening and address.endswith(">") else ("", value)


def address_party(settings: Settings, email: str, *, known: dict[str, Subject] | None = None) -> tuple[str, str] | None:
    """Return an address's filing scope and org from the configured owner and settled outside domains."""
    own = owner_frame(settings)
    domain = mail_domain(email)
    if domain in own.own_domains:
        return "shared", own.own_org
    return outside_party(subjects(settings) if known is None else known, domain)


def _organization(person: Subject, own: People) -> str:
    if person.org:
        return own.own_org if person.org.casefold() == own.own_org.casefold() else person.org
    if not own.own_domains:
        return ""
    domains = {
        domain
        for key in person.keys
        if key.lower().startswith("email:") and (domain := mail_domain(key.partition(":")[2]))
    }
    if domains & own.own_domains:
        return own.own_org
    outside = domains - PUBLIC_MAIL
    if len(outside) == 1:
        return domain_key(next(iter(outside))).partition("=")[2]
    return ""


class SubjectPeople(MeetingPeople):
    """Take a snapshot of the hub's people and resolve them by subject id."""

    def __init__(self, settings: Settings, own: People, *, known: dict[str, Subject] | None = None) -> None:
        known = subjects(settings) if known is None else known
        self._people = MappingProxyType(
            {uid: person for uid, person in known.items() if person.type == "person" and person.status == "active"}
        )
        self._folded = {
            uid: person.into
            for uid, person in known.items()
            if person.type == "person" and person.status == "folded" and person.into in self._people
        }
        self._names: dict[str, list[str]] = {}
        self._keys: dict[str, str | None] = {}
        for uid, person in self._people.items():
            title = person.title
            names = list(person.aliases)
            if "@" not in title and any(char.isalpha() for char in title):
                names.insert(0, title)
            self._names[uid] = names
            for key in person.keys:
                match = identifier_key(f"key:{key}")
                self._keys[match] = uid if self._keys.get(match, uid) == uid else None
        self._own = own

    @property
    def people(self) -> Mapping[str, Subject]:
        """The active person subjects by id from this lookup's snapshot."""
        return self._people

    def resolve_key(self, key: str) -> str | None:
        return self._keys.get(identifier_key(f"key:{key}"))

    def resolve_email(self, address: str) -> str | None:
        return self.resolve_key(f"email:{address.strip()}")

    def resolve_label(self, label: str) -> dict:
        if re.fullmatch(r"[^@\s]+@[^@\s]+", label.strip()):
            # An unknown address must stay unresolved even if it resembles a name.
            return match_label(label, {}, keyed_person=self.resolve_email(label), email_label=True)
        return match_label(label, self._names)

    def person_id(self, person: str) -> str | None:
        return person if person in self._people else self._folded.get(person)

    def key_people(self) -> People:
        ids = {uid: uid for uid in self._people} | self._folded
        orgs = {uid: _organization(person, self._own) for uid, person in self._people.items()}
        orgs.update({uid: orgs[survivor] for uid, survivor in self._folded.items()})
        return People(
            ids=ids,
            orgs=orgs,
            own_org=self._own.own_org,
            own_domains=self._own.own_domains,
            own_mail=self._own.own_mail,
        )

    def identity_digest(self) -> str:
        facts = [
            (uid, person.keys, person.title, person.aliases, person.org) for uid, person in sorted(self._people.items())
        ]
        return hashlib.sha256(json.dumps(facts, ensure_ascii=False).encode()).hexdigest()


class PagePeople(MeetingPeople):
    """Project subject ids to legacy meeting page slugs and back to queue keys."""

    def __init__(self, settings: Settings, own: People) -> None:
        self._lookup = SubjectPeople(settings, own)
        projection = self._lookup.key_people()
        self._page_slugs: dict[str, str] = {}
        holders: dict[str, set[str]] = defaultdict(set)
        for uid, target in projection.ids.items():
            holders[uid].add(target)
        for uid, person in self._lookup.people.items():
            slugs = [key[5:] for key in person.keys if key.startswith("slug:") and key[5:]]
            self._page_slugs[uid] = next(iter(slugs), uid)
            for slug in slugs:
                holders[slug].add(uid)
        ids = {slug: next(iter(owners)) for slug, owners in holders.items() if len(owners) == 1}
        self._people = replace(projection, ids=ids, orgs={slug: projection.orgs[uid] for slug, uid in ids.items()})

    def _page_slug(self, uid: str) -> str | None:
        slug = self._page_slugs[uid]
        return slug if self.person_id(slug) == uid else None

    def resolve_email(self, address: str) -> str | None:
        uid = self._lookup.resolve_email(address)
        return self._page_slug(uid) if uid is not None else None

    def resolve_label(self, label: str) -> dict:
        result = self._lookup.resolve_label(label)
        if "slug" in result:
            slug = self._page_slug(result["slug"])
            if slug is None:
                return {"label": result["label"], "tier": "unresolved"}
            result["slug"] = slug
        return result

    def person_id(self, person: str) -> str | None:
        return self._people.ids.get(person)

    def key_people(self) -> People:
        return self._people

    def identity_digest(self) -> str:
        # Match the hash already stored with captures and holds by the legacy job.
        facts = json.dumps([self._lookup.identity_digest(), self._people.ids], sort_keys=True)
        return hashlib.sha256(facts.encode()).hexdigest()
