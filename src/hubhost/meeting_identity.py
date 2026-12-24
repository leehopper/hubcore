"""Identity operations used by a meeting capture and its queue offer."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Protocol

from hubhost.mail_keys import People
from hubhost.name_match import TIER_EXACT, match_within


class MeetingPeople(Protocol):
    def resolve_email(self, address: str) -> str | None: ...

    def resolve_label(self, label: str) -> dict: ...

    def person_id(self, person: str) -> str | None: ...

    def key_people(self) -> People: ...

    def identity_digest(self) -> str: ...


def match_label(
    label: str,
    candidates: Mapping[str, Sequence[str]],
    *,
    keyed_person: str | None = None,
    email_label: bool = False,
) -> dict:
    """Prefer a first-party key, refusing ambiguous name surfaces even for keyed matches."""
    label = label.strip()
    if keyed_person:
        if not email_label:
            keyed_candidates = {**candidates, keyed_person: [*candidates.get(keyed_person, ()), label]}
            if match_within(label, keyed_candidates)[0] is None:
                return {"label": label, "tier": "unresolved"}
        return {"label": label, "slug": keyed_person, "tier": "exact", "confidence": 1.0}
    slug, tier, confidence, _ = match_within(label, candidates)
    if slug is not None and tier == TIER_EXACT:
        return {"label": label, "slug": slug, "tier": tier, "confidence": confidence}
    return {"label": label, "tier": "unresolved"}
