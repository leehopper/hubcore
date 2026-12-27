from __future__ import annotations

import json
from contextlib import closing
from dataclasses import replace
from datetime import UTC, date, datetime
from pathlib import Path

import pytest
from test_hub import commit_path
from test_librarian import call, model, prompts, root

from hubcore import history, queue
from hubcore.publish import HistoryBatch, PublishResult, publish
from hubcore.records import Record, cited_lines, record_id
from hubcore.settings import Settings, load

DAYS = {
    date(2026, 1, 1): "09:00 Test Owner: We picked the oak table.",
    date(2026, 1, 2): "09:00 Test Owner: We painted the shed green.\n09:05 Test Owner: The ferns arrived.",
}


@pytest.mark.parametrize("named", [True, False])
def test_a_doubt_on_one_history_record_rereads_that_record_alone(
    hub: Settings, settings_path: Path, named: bool
) -> None:
    subject = root(hub, "scope-a").uid
    sources = []
    with closing(queue.open_db(hub)) as db:
        for day, text in DAYS.items():
            path = hub.root / hub.layout.sources / f"{day}.md"
            path.write_text(text, encoding="utf-8")
            commit_path(hub, path)
            relative = str(path.relative_to(hub.root))
            source = queue.Source(
                f"texts:chat:{day}", queue.file_version(path), "texts", relative, "scope-a", datetime.now(UTC)
            )
            sources.append(replace(source, history_day=day, history_group="chat"))
            assert queue.enqueue(db, sources[-1])
        records = [
            Record(
                subject,
                source.history_day,
                "status",
                f"{quote}.",
                quote,
                source.source_id,
                source.version,
                topic="Home",
            )
            for source, quote in (
                (sources[0], "We picked the oak table"),
                (sources[1], "We painted the shed green"),
                (sources[1], "The ferns arrived"),
            )
            if source.history_day
        ]
        batch = HistoryBatch(tuple(sources), frozenset(), "2026-01-01:40000")
        assert publish(hub, db, sources[0], records, history=batch) == PublishResult("landed", committed=True)

    doubted = record_id(records[1])
    log = model(
        settings_path,
        "reply = dict(outcome='records', records=[\n"
        "    record(topic='Home', kind='status', date='2026-01-02', statement=s, quote=q, replaces=r)\n"
        f"    for s, q, r in [('The shed is green.', 'We painted the shed green', {doubted if named else None!r}),\n"
        "                    ('Ferns came.', 'The ferns arrived', None)]])",
    )
    with settings_path.open("a") as stream:
        stream.write(f'\n[history]\ncommand = {json.dumps(["false"])}\nsince = "2026-01-01"\nuntil = "2026-01-31"\n')
    settings = load(settings_path)
    assert queue.reopen(settings, sources[1].source_id, sources[1].version, [f"sample {doubted}: is it green?"])
    with closing(queue.open_db(settings)) as db:
        assert history.run(settings, db) == history.Result()
    assert call(settings_path, "intake") == 0

    (prompt,) = prompts(log)
    assert "oak table" not in prompt and "new facts" not in prompt
    statements = sorted(line.split("] ", 1)[1].split(" (")[0] for _, line, _ in cited_lines(hub))
    assert [text.partition(".")[0] for text in statements] == [
        "The ferns arrived",
        "The shed is green",
        "We picked the oak table",
    ]
    with closing(queue.open_db(settings)) as db:
        settled = queue.get(db, sources[1].source_id, sources[1].version)
        assert settled is not None and settled.state == "landed" and settled.history_stretch == batch.stretch
        assert not queue.due(db, -1) and history.run(settings, db) == history.Result()
