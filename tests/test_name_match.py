from __future__ import annotations

import pytest

from hubhost.name_match import match_within


@pytest.mark.parametrize(
    ("name", "slug", "tier"),
    [("Áli Example", "ali", "exact"), ("Ali", "ali", "alias"), ("Ollie", "ali", "phonetic")],
)
def test_meeting_roster_resolves_known_name_variants(name: str, slug: str, tier: str) -> None:
    roster = {"ali": ["Ali Example"], "casey": ["Casey Demo"]}
    found, matched_tier, confidence, reason = match_within(name, roster)
    assert (found, matched_tier) == (slug, tier)
    assert 0 < confidence <= 1
    assert bool(reason)


@pytest.mark.parametrize("name", ["Tim", "Ollie", "Zephyr", ""])
def test_ambiguous_or_absent_name_never_acquires_an_identity(name: str) -> None:
    roster = {
        "tim-a": ["Tim Alpha"],
        "tim-b": ["Tim Beta"],
        "ali-a": ["Ali Alpha"],
        "ali-b": ["Ali Beta"],
    }
    found, tier, confidence, reason = match_within(name, roster)
    assert (found, tier, confidence) == (None, "none", 0.0)
    assert bool(reason)
