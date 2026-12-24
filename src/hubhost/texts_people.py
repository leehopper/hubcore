"""Identify people from contact cards and direct conversations."""

from __future__ import annotations

import json
import re
import sqlite3
from collections import defaultdict
from collections.abc import Collection, Iterable, Iterator
from dataclasses import dataclass, replace

from hubcore.layout import Subject, identifier_key, scopes, subjects, topic_key
from hubcore.people import Offer, offer_people, role_mailbox
from hubcore.settings import Settings, SettingsError

DEFAULT_COUNTRY_CODE = "1"


@dataclass(frozen=True)
class PeopleOptions:
    country_code: str
    scope: str


@dataclass(frozen=True)
class Contact:
    uid: str
    first: str
    last: str
    nickname: str
    organization: str
    phones: tuple[str, ...]
    emails: tuple[str, ...]


@dataclass(frozen=True)
class Card:
    key: str
    title: str
    names: tuple[str, ...]
    handles: tuple[str, ...]


@dataclass(frozen=True)
class PeopleFailure:
    card: str
    error: Exception


def people_options(settings: Settings) -> PeopleOptions:
    table = settings.extra.get("texts")
    code = table.get("default_country_code", DEFAULT_COUNTRY_CODE) if isinstance(table, dict) else DEFAULT_COUNTRY_CODE
    scope = table.get("people_scope", "shared") if isinstance(table, dict) else "shared"
    if not isinstance(code, str) or not re.fullmatch(r"[1-9][0-9]{0,2}", code):
        raise SettingsError("[texts] default_country_code: expected 1 to 3 digits without a leading zero")
    if not isinstance(scope, str) or (scope not in settings.scopes and scope not in scopes(settings)):
        raise SettingsError("[texts] people_scope: expected a hub scope")
    return PeopleOptions(code, scope)


def handle_key(handle: str, country_code: str) -> str:
    handle = handle.strip()
    if handle.isprintable() and re.fullmatch(r"[^\s@]+@[^\s@]+", handle):
        return f"email:{handle.lower()}"
    if not re.fullmatch(r"\+?[0-9().\s-]+", handle):
        return ""
    digits = re.sub(r"[^0-9]", "", handle)
    if not digits:
        return ""
    if handle.startswith("+") or (len(digits) == 10 + len(country_code) and digits.startswith(country_code)):
        return f"phone:+{digits}"
    return f"phone:+{country_code}{digits}" if len(digits) == 10 else f"phone:{digits}"


def _direct_keys(db: sqlite3.Connection, country_code: str, as_of: float) -> set[str]:
    rows = db.execute(
        """SELECT DISTINCT json_extract(payload, '$.chat_guid'),
        json_extract(payload, '$.sender'), json_extract(payload, '$.participants'),
        json_extract(payload, '$.is_from_me'), json_extract(payload, '$.is_reaction')
        FROM messages WHERE at <= ? AND NOT coalesce(json_extract(payload, '$.is_group'), 0)""",
        (as_of,),
    )
    authored: set[str] = set()
    own: set[str] = set()
    peers: dict[str, set[str]] = defaultdict(set)
    for chat, sender, participants, from_me, reaction in rows:
        if not chat:
            continue
        if from_me and not reaction:
            authored.add(chat)
        if sender:
            (own if from_me else peers[chat]).add(handle_key(sender, country_code))
        peers[chat].update(
            handle_key(handle, country_code) for handle in (json.loads(participants) if participants else [])
        )
    return {key for chat in authored for key in peers[chat] if key and key not in own}


def _cards(contacts: Iterable[Contact], country_code: str) -> list[Card]:
    by_uid: dict[str, list[Contact]] = defaultdict(list)
    for contact in contacts:
        by_uid[contact.uid].append(contact)
    cards: list[Card] = []
    names_by_handle: dict[str, set[tuple[str, str]]] = defaultdict(set)
    for uid, copies in by_uid.items():
        handles = dict.fromkeys(handle for copy in copies for handle in (*copy.phones, *copy.emails))
        keys = tuple(
            dict.fromkeys(
                key for handle in handles if (key := handle_key(handle, country_code)) and not role_mailbox(key)
            )
        )
        names = tuple(
            dict.fromkeys(
                line
                for copy in copies
                for name in (f"{copy.first} {copy.last}", copy.nickname)
                if (line := " ".join(name.split()))
            )
        )
        if not names:
            company = next((line for copy in copies if (line := " ".join(copy.organization.split()))), "")
            if company:
                names = (company,)
        title = names[0] if names else next(iter(handles), "")
        cards.append(Card(f"contact:{uid}", title, names, keys))
        # An unnamed card has no name evidence tying it to a copy from another source.
        identity = (names[0].casefold(), "") if names else ("", uid)
        for key in keys:
            names_by_handle[key].add(identity)
    return [
        replace(card, handles=tuple(key for key in card.handles if len(names_by_handle[key]) == 1)) for card in cards
    ]


def _eligible_cards(cards: list[Card], direct: set[str], known: Collection[str]) -> Iterator[Card]:
    by_handle: dict[str, list[Card]] = defaultdict(list)
    for card in cards:
        for key in card.handles:
            by_handle[key].append(card)
    seen: set[str] = set()
    for card in sorted(cards, key=lambda card: card.key not in known):
        if card.key not in known and direct.isdisjoint(card.handles):
            continue
        pending = [card]
        while pending:
            copy = pending.pop()
            if copy.key in seen:
                continue
            seen.add(copy.key)
            yield copy
            # A copy can add handles even when the owner only wrote to another copy.
            for key in copy.handles:
                pending.extend(by_handle.pop(key, ()))


def sync_people(
    settings: Settings, db: sqlite3.Connection, contacts: Iterable[Contact], options: PeopleOptions, *, as_of: float
) -> list[PeopleFailure]:
    cards = _cards(contacts, options.country_code)
    if not cards:
        return []
    direct = _direct_keys(db, options.country_code, as_of)
    known: dict[str, Subject] = {}
    held: dict[str, set[str]] = defaultdict(set)
    for subject in subjects(settings).values():
        if subject.type != "person":
            continue
        for key in subject.keys:
            held[identifier_key(f"key:{key}")].add(subject.uid)
            if subject.status == "active" and key.startswith("contact:"):
                known[key] = subject
    offers: list[Offer] = []
    for card in _eligible_cards(cards, direct, known.keys()):
        subject = known.get(card.key)
        keys = (card.key, *card.handles)
        offered_keys = {identifier_key(f"key:{key}") for key in keys}
        if subject:
            retired = set(map(identifier_key, subject.retired))
            saved = {identifier_key(f"key:{key}") for key in subject.keys} | retired
            names = {topic_key(name) for name in (subject.title, *subject.aliases)}
            names.update(topic_key(item.removeprefix("alias:")) for item in retired if item.startswith("alias:"))
            if (
                f"key:{card.key}" not in retired
                and offered_keys <= saved
                and all(held[key] <= {subject.uid} for key in offered_keys - retired)
                and all(topic_key(name) in names for name in card.names)
            ):
                continue
        offers.append(Offer(card.title, keys, options.scope, "contacts", aliases=card.names[1:]))
    failures: list[PeopleFailure] = []
    for offer, outcome in zip(offers, offer_people(settings, offers), strict=True):
        if outcome.code in {"key_held_elsewhere", "refused", "write_failed"}:
            detail = outcome.detail or ", ".join(outcome.others)
            error = ValueError(f"{outcome.code}: {detail}" if detail else outcome.code)
            failures.append(PeopleFailure(offer.keys[0].removeprefix("contact:"), error))
    return failures
