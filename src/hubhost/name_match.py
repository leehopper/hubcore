#!/usr/bin/env python3
"""Resolve names only within a caller-supplied candidate set.

Ambiguous or out-of-roster names fail closed with a reason, never a guessed identity.
The matcher performs no I/O and never widens the roster.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Mapping, Sequence

TIER_EXACT = "exact"
TIER_ALIAS = "alias"
TIER_PHONETIC = "phonetic"
TIER_NONE = "none"

_TOKEN_RE = re.compile(r"[^A-Za-z0-9]+")


def _fold(s: str) -> str:
    s = unicodedata.normalize("NFKD", s or "")
    return "".join(c for c in s if not unicodedata.combining(c))


def norm_tokens(s: str) -> list[str]:
    """'Jordan Ellis' -> ['jordan', 'ellis']. ASCII-folded, lowercased."""
    return [t for t in _TOKEN_RE.split(_fold(s).lower()) if t]


# ── Phonetic shape ──────────────────────────────────────────────────────────
_VOWELS = frozenset("aeiouy")
# ASR-confusable consonant classes, collapsed to one tag apiece. Coarse by
# design: it exists to survive a mis-hearing (voiced/voiceless swaps,
# sibilant confusion), not to model real phonology.
_CONSONANT_GROUPS = ("bp", "dt", "gkcq", "vf", "sz", "j", "mn", "l", "r", "h", "w", "x")
_CONSONANT_CLASS = {ch: chr(ord("A") + i) for i, group in enumerate(_CONSONANT_GROUPS) for ch in group}
_VOWEL_CLASS = {"a": "1", "e": "1", "i": "2", "y": "2", "o": "3", "u": "4"}

MIN_TOKEN_LEN = 2


def syllable_shape(token: str) -> tuple[str, list[str]]:
    """(type_seq, run_sigs). `type_seq` is the run-length-encoded V/C
    sequence ('ollie' -> 'VCV'). `run_sigs` holds, per run, the vowel class
    of that run's first letter for a vowel run (free to differ between two
    tokens), or the joined consonant-class sequence of that run's letters
    for a consonant run (must match exactly for a phonetic hit)."""
    runs: list[tuple[str, list[str]]] = []
    cur_type: str | None = None
    cur_letters: list[str] = []
    for ch in token:
        t = "V" if ch in _VOWELS else "C"
        if t != cur_type:
            if cur_type is not None:
                runs.append((cur_type, cur_letters))
            cur_type, cur_letters = t, []
        cur_letters.append(ch)
    if cur_type is not None:
        runs.append((cur_type, cur_letters))
    type_seq = "".join(t for t, _ in runs)
    sigs: list[str] = []
    for t, letters in runs:
        if t == "V":
            sigs.append(_VOWEL_CLASS.get(letters[0], "0"))
        else:
            classes: list[str] = []
            prev = None
            for ch in letters:
                c = _CONSONANT_CLASS.get(ch, ch)
                if c != prev:
                    classes.append(c)
                prev = c
            sigs.append("".join(classes))
    return type_seq, sigs


def phonetic_compatible(a: str, b: str) -> bool:
    """Same run shape, same consonant class at every consonant run. A
    single-run token (no internal shape at all) never qualifies: there is
    nothing structural left to gate a one-syllable-fragment guess."""
    ta, sa = syllable_shape(a)
    tb, sb = syllable_shape(b)
    if ta != tb or len(ta) < 2:
        return False
    return all(sa[i] == sb[i] for i, t in enumerate(ta) if t == "C")


def dl_distance(a: str, b: str) -> int:
    """Damerau-Levenshtein (transposition-aware). Pure python, bounded to the
    short strings this module ever sees (person-name tokens)."""
    la, lb = len(a), len(b)
    d = [[i + j if not i * j else 0 for j in range(lb + 1)] for i in range(la + 1)]
    for i in range(1, la + 1):
        for j in range(1, lb + 1):
            cost = 0 if a[i - 1] == b[j - 1] else 1
            d[i][j] = min(d[i - 1][j] + 1, d[i][j - 1] + 1, d[i - 1][j - 1] + cost)
            if i > 1 and j > 1 and a[i - 1] == b[j - 2] and a[i - 2] == b[j - 1]:
                d[i][j] = min(d[i][j], d[i - 2][j - 2] + 1)
    return d[la][lb]


# Confidence band: phonetic hits always score below the alias tier (0.85) and
# above zero, so a caller can order results without re-deriving tier rank.
_PHONETIC_FLOOR = 0.5
_PHONETIC_CEIL = 0.75
_ALIAS_CONFIDENCE = 0.85
_EXACT_CONFIDENCE = 1.0


def phonetic_score(a: str, b: str) -> float | None:
    """None when the pair does not qualify at all (shape/consonant-class
    mismatch), or when the edit distance drifted past the length-scaled cap
    once it did qualify. The cap scales with the length gap: a short vowel
    swap ('ollie'/'ali', gap 2) is cheap; a same-shape pair whose lengths
    diverge further needs a correspondingly close raw match to still count
    as one plausible mishearing rather than two different names that happen
    to scan the same."""
    if len(a) < MIN_TOKEN_LEN or len(b) < MIN_TOKEN_LEN:
        return None
    if not phonetic_compatible(a, b):
        return None
    dist = dl_distance(a, b)
    cap = abs(len(a) - len(b)) + 2
    if dist > cap:
        return None
    return round(min(_PHONETIC_FLOOR + 0.2 * (1 - dist / cap), _PHONETIC_CEIL), 4)


# ── Public API ───────────────────────────────────────────────────────────────
_Candidates = Mapping[str, Sequence[str]]
_Result = tuple[str | None, str, float, str]


def _surface_tokens(surfaces: Sequence[str]) -> list[tuple[str, list[str]]]:
    return [(surf, norm_tokens(surf)) for surf in surfaces]


def _step_exact(norm_name: str, candidates: _Candidates) -> _Result | None:
    hits: list[tuple[str, str]] = []
    for slug, surfaces in candidates.items():
        for surf, stoks in _surface_tokens(surfaces):
            if " ".join(stoks) == norm_name:
                hits.append((slug, surf))
                break
    uniq = {slug for slug, _ in hits}
    if len(uniq) == 1:
        slug, surf = hits[0]
        return slug, TIER_EXACT, _EXACT_CONFIDENCE, f"exact match against '{surf}'"
    if len(uniq) > 1:
        names = ", ".join(sorted(uniq))
        return (
            None,
            TIER_NONE,
            0.0,
            f"ambiguous: exactly matches {len(uniq)} candidates ({names})",
        )
    return None


def _step_alias_token(tok: str, candidates: _Candidates) -> _Result | None:
    """A single-token name equal to one token of a candidate surface (a
    first or last name embedded in a fuller surface, like 'Tim' in 'Tim
    Alderton')."""
    hits: list[tuple[str, str]] = []
    for slug, surfaces in candidates.items():
        for surf, stoks in _surface_tokens(surfaces):
            if tok in stoks:
                hits.append((slug, surf))
                break
    uniq = {slug for slug, _ in hits}
    if len(uniq) == 1:
        slug, surf = hits[0]
        return slug, TIER_ALIAS, _ALIAS_CONFIDENCE, f"exact token match '{tok}' in surface '{surf}'"
    if len(uniq) > 1:
        names = ", ".join(sorted(uniq))
        return (
            None,
            TIER_NONE,
            0.0,
            f"ambiguous: exactly matches a token of {len(uniq)} candidates ({names})",
        )
    return None


def _step_phonetic_single(tok: str, candidates: _Candidates) -> _Result | None:
    best: dict[str, tuple[float, str]] = {}
    for slug, surfaces in candidates.items():
        for _surf, stoks in _surface_tokens(surfaces):
            for stok in stoks:
                score = phonetic_score(tok, stok)
                if score is not None and (slug not in best or score > best[slug][0]):
                    best[slug] = (score, stok)
    if len(best) == 1:
        slug, (score, stok) = next(iter(best.items()))
        return slug, TIER_PHONETIC, score, f"phonetic match '{tok}' ~ '{stok}'"
    if len(best) > 1:
        detail = ", ".join(f"{s}={v[0]}" for s, v in sorted(best.items()))
        msg = f"ambiguous: phonetically matches {len(best)} candidates ({detail}), refusing to guess"
        return None, TIER_NONE, 0.0, msg
    return None


def _component_score(a: str, b: str) -> float | None:
    if a == b:
        return _EXACT_CONFIDENCE
    return phonetic_score(a, b)


def _step_phonetic_multi(tokens: list[str], candidates: _Candidates) -> _Result | None:
    """Multi-token name vs. same-length surfaces, component-wise: every
    position must be exact or phonetic, and at least one position must be
    non-exact (an all-exact match already hit the exact-tier step)."""
    best: dict[str, tuple[float, str]] = {}
    for slug, surfaces in candidates.items():
        for surf, stoks in _surface_tokens(surfaces):
            if len(stoks) != len(tokens):
                continue
            scores = [_component_score(a, b) for a, b in zip(tokens, stoks, strict=True)]
            if any(sc is None for sc in scores) or all(sc == _EXACT_CONFIDENCE for sc in scores):
                continue
            conf = round(min(sc for sc in scores if sc is not None), 4)
            if slug not in best or conf > best[slug][0]:
                best[slug] = (conf, surf)
    if len(best) == 1:
        slug, (conf, surf) = next(iter(best.items()))
        return slug, TIER_PHONETIC, conf, f"component phonetic match against '{surf}'"
    if len(best) > 1:
        detail = ", ".join(f"{s}={v[0]}" for s, v in sorted(best.items()))
        msg = f"ambiguous: phonetically matches {len(best)} candidates ({detail}), refusing to guess"
        return None, TIER_NONE, 0.0, msg
    return None


def match_within(name: str, candidates: _Candidates) -> _Result:
    """Resolve `name` against an explicit candidate set only.

    `candidates`: slug -> known surfaces (display name, aliases: the
    caller's choice of what counts). Never widened, never re-derived here.

    Returns (slug_or_None, tier, confidence, reason). `slug` is None
    whenever the match is ambiguous (two or more candidates tie at the same
    tier) or nothing in the set is close enough; both render as tier
    `none`, confidence 0.0, with a reason a caller can log or surface.
    Ties leave the name unresolved."""
    tokens = norm_tokens(name)
    if not tokens:
        return None, TIER_NONE, 0.0, "empty input"
    norm_name = " ".join(tokens)

    steps = [lambda: _step_exact(norm_name, candidates)]
    if len(tokens) == 1:
        steps.append(lambda: _step_alias_token(tokens[0], candidates))
        steps.append(lambda: _step_phonetic_single(tokens[0], candidates))
    else:
        steps.append(lambda: _step_phonetic_multi(tokens, candidates))

    for step in steps:
        hit = step()
        if hit is not None:
            return hit
    return None, TIER_NONE, 0.0, f"'{name}' matches no candidate surface within the roster"
