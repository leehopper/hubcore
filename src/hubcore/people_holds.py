"""Pending person offers in hub state. Writers hold the publish lock."""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile

from hubcore.layout import Subject, identifier_key, topic_key
from hubcore.settings import Settings

STATE = "held-people.json"


@dataclass(frozen=True)
class HeldOffer:
    name: str
    keys: tuple[str, ...]
    source: str
    scope: str
    namesakes: tuple[str, ...]


def _keys(keys: tuple[str, ...]) -> frozenset[str]:
    return frozenset(identifier_key(f"key:{key}") for key in keys)


def _read(path: Path) -> list[HeldOffer]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    if not isinstance(raw, list):
        raise ValueError(f"{STATE}: expected a list of held offers")
    offers = []
    for row in raw:
        if (
            not isinstance(row, dict)
            or not all(isinstance(row.get(field), str) for field in ("name", "source", "scope"))
            or not all(
                isinstance(row.get(field), list) and all(isinstance(item, str) for item in row[field])
                for field in ("keys", "namesakes")
            )
            or not row["keys"]
        ):
            raise ValueError(f"{STATE}: invalid held offer")
        offers.append(HeldOffer(row["name"], tuple(row["keys"]), row["source"], row["scope"], tuple(row["namesakes"])))
    return offers


def _save(path: Path, offers: tuple[HeldOffer, ...]) -> None:
    if not offers:
        path.unlink(missing_ok=True)
        return
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            json.dump([asdict(offer) for offer in offers], stream, ensure_ascii=False)
            stream.write("\n")
            stream.close()
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)


def _pending(offers: list[HeldOffer], known: dict[str, Subject], landed: tuple[str, ...] = ()) -> tuple[HeldOffer, ...]:
    if not offers:
        return ()
    owned = [_keys(person.keys) for person in known.values() if person.type == "person" and person.status == "active"]
    accepted = _keys(landed)
    pending = {}
    for offer in offers:
        keys = _keys(offer.keys)
        if keys == accepted or any(keys <= person_keys for person_keys in owned):
            continue
        identity = (topic_key(offer.name), keys, offer.source, offer.scope)
        pending.setdefault(identity, offer)
    return tuple(pending.values())


def pending(settings: Settings, known: dict[str, Subject]) -> tuple[HeldOffer, ...]:
    """Read unresolved offers from the last atomically saved state."""
    return _pending(_read(settings.state / STATE), known)


def pending_count(settings: Settings, known: dict[str, Subject]) -> int:
    return len(pending(settings, known))


def reconcile(
    settings: Settings,
    known: dict[str, Subject],
    *,
    held: HeldOffer | None = None,
    landed: tuple[str, ...] = (),
) -> tuple[HeldOffer, ...]:
    """Register new evidence once and clear offers resolved by a landing or an active holder."""
    path = settings.state / STATE
    previous = _read(path)
    remaining = _pending(previous if held is None else [*previous, held], known, landed)
    if remaining != tuple(previous):
        _save(path, remaining)
    return remaining
