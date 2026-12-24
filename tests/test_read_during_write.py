from __future__ import annotations

from contextlib import closing
from dataclasses import replace
from datetime import UTC, date, datetime
from time import monotonic

from hubcore import index, queue, reader, search
from hubcore.layout import new_subject_id
from hubcore.records import Record, record_path, render
from hubcore.settings import Settings


def test_search_resolves_a_live_citation_while_a_writer_holds_the_queue(hub: Settings) -> None:
    settings = replace(hub, reader=replace(hub.reader, records=3))
    source = queue.Source("chat:1", "0123456789abcdef", "text", "sources/chat-1.md", "shared", datetime.now(UTC))
    record = Record(
        new_subject_id(), date(2026, 1, 2), "status", "Puffins returned.", "Puffins", source.source_id, source.version
    )
    path = record_path(settings, record)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(render(record) + "\n", encoding="utf-8")
    with closing(index.open_db(hub, readonly=False)) as db:
        index.refresh(settings, db)
    # Leave the indexed source empty so the search must follow the citation through the queue.
    with closing(queue.open_db(hub)) as db:
        assert queue.enqueue(db, source)
    with closing(queue.open_db(hub)) as writer, closing(index.open_db(hub)) as db:
        writer.execute("BEGIN EXCLUSIVE")
        writer.execute("UPDATE source_versions SET path = 'sources/new.md'")
        start = monotonic()
        (hit,) = reader.search_answer(settings, db, "puffins").records
        assert monotonic() - start < 2
        assert hit.source == source.path
        writer.commit()
        (hit,) = reader.search_answer(settings, db, "puffins").records
        assert hit.source == "sources/new.md"


def test_search_reads_the_index_while_a_refresh_holds_it(hub: Settings) -> None:
    note = hub.root / "sources" / "survey.md"
    note.parent.mkdir(parents=True, exist_ok=True)
    note.write_text("# Survey\n\nThe puffin colony grew this year.\n", encoding="utf-8")
    with closing(index.open_db(hub, readonly=False)) as writer:
        index.refresh(hub, writer)
        writer.execute("BEGIN EXCLUSIVE")
        writer.execute("UPDATE doc SET title = title")
        with closing(index.open_db(hub)) as reader:
            (hit,) = search.search(reader, "puffin colony").hits
        assert hit.path == "sources/survey.md"
        writer.rollback()
