from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import closing
from datetime import date
from pathlib import Path

import pytest
from test_librarian import filed

from hubcore import index, reader
from hubcore.ranking import path_day
from hubcore.search import Order, search
from hubcore.settings import Ranking, Settings, load

OLD = "sources/chat/2026/10/30/budget.md"
NEW = "sources/chat/2026/11/06/budget.md"
PAGE = "sources/budget.md"
RECENT = Ranking(recency_half_life=7, recency_weight=2)


@pytest.fixture
def db(hub: Settings) -> Iterator[sqlite3.Connection]:
    # The older file and the undated page match the query a little better, so plain ranking puts them first.
    for path, text in (
        (OLD, "budget review: the budget review numbers"),
        (PAGE, "budget review: the budget review figures"),
        (NEW, "budget review notes, then lunch plans and travel"),
    ):
        target = hub.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(f"# Budget\n\n{text}\n", encoding="utf-8")
    with closing(index.open_db(hub, readonly=False)) as db:
        index.refresh(hub, db)
        yield db


def paths(db: sqlite3.Connection, order: Order | None = None) -> list[str]:
    return [hit.path for hit in search(db, "budget review", "sources", 10, order=order).hits]


def test_recency_counts_from_the_hub_day_not_the_clock(db: sqlite3.Connection) -> None:
    assert paths(db).index(OLD) < paths(db).index(NEW)
    lifted = paths(db, Order(RECENT, date(2026, 11, 7)))
    assert lifted.index(NEW) < lifted.index(OLD)
    # Read as of a day before the newer file, the newer file gets no lift.
    before = paths(db, Order(RECENT, date(2026, 11, 1)))
    assert before.index(OLD) < before.index(NEW)


def test_an_undated_page_is_not_pushed_below_dated_files(db: sqlite3.Connection) -> None:
    assert paths(db, Order(RECENT, date(2026, 11, 7)))[0] == PAGE


@pytest.mark.parametrize(
    ("path", "day"),
    [
        ("sources/chat/2026/11/07/budget.md", date(2026, 11, 7)),
        ("records/subject/2026/11-07.md", date(2026, 11, 7)),
        ("sources/texts/2026/11-07/conversation.md", date(2026, 11, 7)),
        ("sources/texts/2026/02-29/conversation.md", None),
    ],
)
def test_paths_give_the_day_of_their_contents(path: str, day: date | None) -> None:
    assert path_day(path) == day


def test_configured_recency_ranks_newer_texts_first(hub: Settings, settings_path: Path) -> None:
    older, newer = (f"sources/texts/{year}/01-01/conversation.md" for year in (2025, 2026))
    for path in (older, newer):
        target = hub.root / path
        target.parent.mkdir(parents=True)
        target.write_text("# Trip planning\n\nTrain reservations and hotel bookings.\n", encoding="utf-8")
    filed(hub, "Travel plans")  # The latest record gives search its reference day.
    with settings_path.open("a", encoding="utf-8") as stream:
        stream.write("\n[search.ranking]\nrecency_half_life = 7\nrecency_weight = 2\n")
    with closing(index.open_db(hub, readonly=False)) as db:
        index.refresh(hub, db)
        assert [hit.path for hit in reader.search_answer(hub, db, "train reservations", "sources/texts").hits] == [
            older,
            newer,
        ]
        ranked = reader.search_answer(load(settings_path), db, "train reservations", "sources/texts")
        assert [hit.path for hit in ranked.hits] == [newer, older]
