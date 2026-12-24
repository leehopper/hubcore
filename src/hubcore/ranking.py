"""Recency for a search's fused candidates, measured from the hub's own day, never the clock.

A file's day is the date in its path. A file with none, such as a maintained page, counts as current.
"""

from __future__ import annotations

import re
from datetime import date

from hubcore.settings import Ranking

PATH_DAY = re.compile(r"/(\d{4})/(\d{2})/(\d{2})/|/(\d{4})/(\d{2})-(\d{2})(?:/|(?:-[^/]*)?\.md$)")


def path_day(path: str) -> date | None:
    match = PATH_DAY.search(path)
    if not match:
        return None
    year, month, day = (int(part) for part in match.groups() if part)
    try:
        return date(year, month, day)
    except ValueError:
        return None


def recency(path: str, ranking: Ranking, as_of: date) -> float:
    """The factor a candidate's fused score is multiplied by: 1 plus the weight, halving each half-life."""
    day = path_day(path) or as_of
    if day > as_of:
        return 1.0
    return 1.0 + ranking.recency_weight * 0.5 ** ((as_of - day).days / ranking.recency_half_life)
