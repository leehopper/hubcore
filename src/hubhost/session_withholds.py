"""Persist requested session withholds under the hub's publish lock."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Literal

from hubhost.session_days import SESSION_ID
from hubhost.vault_commit import held, write_file

STATE_FILE = "session-withholds.json"
Source = Literal["telegram", "desktop"]


@dataclass(frozen=True, order=True)
class WithheldTurn:
    session_id: str
    day: date
    uid: str
    source: Source = "telegram"


def read_marks(state: Path, *, source: Source | None = None) -> set[WithheldTurn]:
    try:
        rows = json.loads((state / STATE_FILE).read_text())
    except FileNotFoundError:
        return set()
    if not isinstance(rows, list):
        raise ValueError("invalid withholding state")
    marks = set()
    for row in rows:
        if (
            not isinstance(row, dict)
            or not isinstance(session := row.get("session"), str)
            or not re.fullmatch(SESSION_ID, session)
            or not isinstance(day := row.get("day"), str)
            or not isinstance(uid := row.get("uid"), str)
            or not uid
            or (row_source := row.get("source", "telegram")) not in ("telegram", "desktop")
        ):
            raise ValueError("invalid withholding state")
        mark = WithheldTurn(session, date.fromisoformat(day), uid, row_source)
        if source is None or mark.source == source:
            marks.add(mark)
    return marks


def add_mark(state: Path, mark: WithheldTurn) -> bool:
    with held(state / "publish.lock"):
        marks = read_marks(state)
        if mark in marks:
            return False
        marks.add(mark)
        rows = []
        for turn in sorted(marks):
            row = {"session": turn.session_id, "day": turn.day.isoformat(), "uid": turn.uid}
            if turn.source == "desktop":
                row["source"] = turn.source
            rows.append(row)
        write_file(state / STATE_FILE, (json.dumps(rows, indent=2) + "\n").encode())
    return True
