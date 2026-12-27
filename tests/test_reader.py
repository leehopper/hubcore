from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from contextlib import closing
from dataclasses import replace
from datetime import UTC, date, datetime
from pathlib import Path

import pytest

from hubcore import documents, index, queue, reader
from hubcore.cli import main
from hubcore.layout import Subject, new_subject_id, subjects, update_subject_header, write_subject
from hubcore.publish import publish
from hubcore.records import Record, record_path, render
from hubcore.search import _rows, record_hits, search
from hubcore.settings import Search, SearchFolder, Settings, SettingsError, load
from hubcore.topics import fold


def write(hub: Settings, path: str, text: str) -> Path:
    target = hub.root / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    return target


@pytest.fixture
def hub(hub: Settings) -> Settings:
    # These tests count indexed files, so they start from a hub with no subject pages.
    for subject in subjects(hub).values():
        subject.path.unlink()
    with closing(index.open_db(hub, readonly=False)) as db:
        index.refresh(hub, db)
    return hub


@pytest.fixture
def db(hub: Settings) -> Iterator[sqlite3.Connection]:
    with closing(index.open_db(hub, readonly=False)) as db:
        yield db


def test_incremental_refresh(hub: Settings, db: sqlite3.Connection) -> None:
    page = write(hub, "sources/capture.md", "# Notes\nobsoleteword\n")
    write(hub, "people/page.txt", "A separate page.\n")
    assert index.refresh(hub, db) == index.RefreshStats(added=2)
    before = [tuple(row) for row in db.execute("SELECT * FROM chunk")]
    assert index.refresh(hub, db) == index.RefreshStats(unchanged=2)
    assert [tuple(row) for row in db.execute("SELECT * FROM chunk")] == before
    page.write_text("# Notes\nreplacementword\n", encoding="utf-8")
    assert index.refresh(hub, db) == index.RefreshStats(changed=1, unchanged=1)
    assert search(db, "replacementword").hits[0].path == "sources/capture.md"
    assert not search(db, "obsoleteword").hits
    assert not search(db, '"obsoleteword"').hits
    page.unlink()
    assert index.refresh(hub, db) == index.RefreshStats(removed=1, unchanged=1)
    assert not search(db, "replacementword").hits
    assert not search(db, '"replacementword"').hits
    assert db.execute("SELECT COUNT(*) FROM link").fetchone()[0] == 0


def test_refresh_rolls_back_the_whole_batch(hub: Settings, db: sqlite3.Connection) -> None:
    write(hub, "sources/first.md", "An originalword.\n")
    index.refresh(hub, db)
    before = (hub.state / "index.sqlite").read_bytes()
    write(hub, "sources/first.md", "A replacementword.\n")
    (hub.root / "sources" / "last.txt").write_bytes(b"\xff")
    with pytest.raises(UnicodeDecodeError):
        index.refresh(hub, db)
    assert (hub.state / "index.sqlite").read_bytes() == before
    assert search(db, "originalword").hits
    assert not search(db, "replacementword").hits


def test_title_weight_and_document_keys(hub: Settings, db: sqlite3.Connection) -> None:
    write(hub, "subjects/first.md", "---\ntitle: resilient systems\n---\nA short page.\n")
    write(hub, "subjects/second.md", "# Other notes\nA resilient systems discussion.\n")
    write(hub, "sources/report.part-1.md", "A resilient systems discussion.\n")
    write(hub, "sources/report.part-2.md", "A resilient systems discussion.\n")
    index.refresh(hub, db)
    hits = search(db, "resilient systems").hits
    assert hits[0].path == "subjects/first.md"
    assert len(hits) == 3
    assert sum(hit.path.startswith("sources/report") for hit in hits) == 1


def test_record_titles_follow_subject_renames(hub: Settings, db: sqlite3.Connection) -> None:
    subject = write_subject(hub, "Resilient systems", "project", "shared")
    source_path = write(hub, "sources/capture.txt", "We agreed to proceed.\n")
    source = queue.Source(
        "capture", queue.file_version(source_path), "text", "sources/capture.txt", "shared", datetime.now(UTC)
    )
    record = Record(
        subject.uid, date(2026, 11, 3), "decision", "Proceed.", "We agreed to proceed", source.source_id, source.version
    )
    with closing(queue.open_db(hub)) as queue_db:
        assert queue.enqueue(queue_db, source)
        assert publish(hub, queue_db, source, [record]).code == "landed"
    path = record_path(hub, record).relative_to(hub.root).as_posix()
    assert index.refresh(hub, db) == index.RefreshStats(added=3)
    hits = search(db, "resilient systems", hub.layout.records).hits
    assert [(hit.path, hit.title) for hit in hits] == [(path, "Resilient systems records 2026-11-03")]
    assert index.refresh(hub, db) == index.RefreshStats(unchanged=3)
    subject.path.write_text(
        subject.path.read_text(encoding="utf-8").replace("Resilient systems", "Durable architecture"), encoding="utf-8"
    )
    assert index.refresh(hub, db) == index.RefreshStats(changed=2, unchanged=1)
    hits = search(db, "durable architecture", hub.layout.records).hits
    assert [(hit.path, hit.title) for hit in hits] == [(path, "Durable architecture records 2026-11-03")]
    assert not search(db, "resilient systems", hub.layout.records).hits


def test_a_code_no_file_holds_is_marked_and_the_nearest_pages_follow(hub: Settings, db: sqlite3.Connection) -> None:
    write(hub, "sources/body.md", "The code ABC-123 holds the exact phrase here.\n")
    write(hub, "sources/header.md", "---\nname: ABC-123 and exact phrase\n---\nNo code here.\n")
    write(hub, "sources/parts.md", "ABC and 123 and 999 with exact other phrase.\n")
    index.refresh(hub, db)
    for query in ("ABC-123", '"exact phrase"'):
        result = search(db, query)
        assert result.tier == "exact" and not result.exact_missing
        assert {hit.path for hit in result.hits} == {"sources/body.md", "sources/header.md"}
        assert all(len(hit.excerpt) <= 240 and "\n" not in hit.excerpt for hit in result.hits)
        assert all(query.strip('"') in reader.read(hub, db, hit.path, offset=hit.line).text for hit in result.hits)
    missing = search(db, "ABC-999")
    assert missing.exact_missing and missing.tier == "keyword"
    assert "sources/parts.md" in {hit.path for hit in missing.hits}
    assert not search(db, "1").exact_missing
    quoted = search(db, '"ABC-999"')
    assert quoted.tier == "exact" and not quoted.hits and not quoted.exact_missing
    assert search(db, "ABC").tier == "exact" and not search(db, "ABC").exact_missing
    assert search(db, "ABC and absent words").tier == "keyword"
    assert search(db, '""').hits == ()


def test_scope_filters_before_deduplication(hub: Settings, db: sqlite3.Connection) -> None:
    for path in ("sources/a.md", "sources/nested/b.txt", "subjects/a.md", "sources-extra/a.md"):
        write(hub, path, "A searchable passage.\n")
    index.refresh(hub, db)
    for query in ("searchable", '"searchable"'):
        assert {hit.path for hit in search(db, query, "sources").hits} == {"sources/a.md", "sources/nested/b.txt"}
        assert [hit.path for hit in search(db, query, "sources/nested/b.txt").hits] == ["sources/nested/b.txt"]
        assert not search(db, query, "source").hits


def test_resolve_names_and_subject_ids(hub: Settings, db: sqlite3.Connection) -> None:
    uid = new_subject_id()
    write(hub, "subjects/Some-Slug.md", f'---\nuid: "{uid}"\n---\nA subject.\n')
    write(hub, "subjects/repeated.md", "First.\n")
    write(hub, "people/repeated.md", "Second.\n")
    index.refresh(hub, db)
    for name in ("Some-Slug", "[[some-slug|A label]]", "wrong/some-slug.md", "SUBJECTS/SOME-SLUG.MD", uid.lower()):
        assert reader.resolve(hub, db, name) == reader.Resolved("found", ("subjects/Some-Slug.md",))
    assert reader.resolve(hub, db, "repeated") == reader.Resolved(
        "ambiguous", ("people/repeated.md", "subjects/repeated.md")
    )
    assert reader.resolve(hub, db, "subjects/repeated.md").paths == ("subjects/repeated.md",)
    assert reader.resolve(hub, db, "missing").code == "missing"
    assert reader.resolve(hub, db, "../outside.md").code == "missing"
    assert reader.resolve(hub, db, "invalid\0name").code == "missing"
    assert reader.resolve(hub, db, "SUBJECTS/REPEATED.MD").paths == ("subjects/repeated.md",)
    assert reader.read(hub, db, "repeated").candidates == ("people/repeated.md", "subjects/repeated.md")
    assert reader.read(hub, db, "missing").text == ""


def test_read_body_before_header_and_page_limits(hub: Settings, db: sqlite3.Connection) -> None:
    write(hub, "subjects/page.md", "---\ntitle: A title\n---\n# Body\nFirst line\nLast line\n")
    write(hub, "sources/long.txt", "x" * 41000 + "\n")
    index.refresh(hub, db)
    result = reader.read(hub, db, "page", limit=2)
    assert result.text == "# Body\nFirst line"
    assert result.total_lines == 6 and result.more
    result = reader.read(hub, db, "page", offset=3, limit=4)
    assert result.text == "Last line\n---\ntitle: A title\n---"
    assert not result.more
    assert reader.read(hub, db, "page", offset=20).text == ""
    long = reader.read(hub, db, "long")
    assert len(long.text) == 41000 and not long.more
    with pytest.raises(ValueError, match="positive"):
        reader.read(hub, db, "page", offset=0)


def test_related_resolves_links_in_both_directions(hub: Settings, db: sqlite3.Connection) -> None:
    write(hub, "subjects/start.md", "[[folder/DEST.md|Label]] [[missing]] [[dest]]\n")
    write(hub, "subjects/dest.md", "A target.\n")
    write(hub, "people/referrer.md", "[[START]]\n")
    index.refresh(hub, db)
    result = reader.related(hub, db, "start")
    assert result.code == "found"
    assert result.outgoing == ("subjects/dest.md",)
    assert result.incoming == ("people/referrer.md",)
    assert reader.related(hub, db, "dest").incoming == ("subjects/start.md",)
    assert reader.related(hub, db, "missing").code == "missing"
    write(hub, "subjects/start.md", "No links now.\n")
    index.refresh(hub, db)
    assert reader.related(hub, db, "start").outgoing == ()


def test_timeline_parses_records_in_date_order(hub: Settings) -> None:
    uid = new_subject_id()
    records = [
        Record(uid, date(2026, 1, day), "status", f"Day {day}.", "A quote.", "capture", "0123456789abcdef")
        for day in (5, 1, 3)
    ]
    for record in records:
        path = record_path(hub, record)
        write(hub, path.relative_to(hub.root).as_posix(), "# Records\ninvalid line\n" + render(record) + "\n")
    write(hub, f"records/{uid}/2026/invalid.md", render(records[0]))
    assert reader.timeline(hub, uid, date(2026, 1, 1), date(2026, 1, 3)) == [records[1], records[2]]
    with pytest.raises(ValueError, match="invalid id"):
        reader.timeline(hub, "../escape", date.min, date.max)


def test_reads_are_readonly_and_stale_until_refresh(hub: Settings, db: sqlite3.Connection) -> None:
    uid = new_subject_id()
    write(hub, "subjects/old.md", "# Stored\nA storedword.\n")
    index.refresh(hub, db)
    path = hub.state / "index.sqlite"
    before = path.read_bytes()
    write(hub, "subjects/new.md", f"---\nuid: {uid}\n---\nA newword.\n")
    write(hub, "subjects/old.md", "A changedword.\n")
    with closing(index.open_db(hub)) as readonly:
        assert search(readonly, "storedword").hits
        assert not search(readonly, "changedword").hits
        assert not search(readonly, "newword").hits
        assert reader.resolve(hub, readonly, "new").code == "missing"
        assert reader.resolve(hub, readonly, uid).code == "missing"
        assert reader.read(hub, readonly, "old").text == "A changedword."
        assert reader.related(hub, readonly, "old").code == "found"
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            readonly.execute("DELETE FROM doc")
    assert path.read_bytes() == before
    index.refresh(hub, db)
    assert search(db, "newword").hits
    assert reader.resolve(hub, db, uid).paths == ("subjects/new.md",)


def test_chunk_boundaries_line_numbers_and_titles(hub: Settings, db: sqlite3.Connection) -> None:
    text = (
        '---\ntitle: "Main title"\naliases: [alternate]\nname: Other name\n---\n# First\n'
        + "x" * 500
        + "\n## Second\nneedle\n"
    )
    write(hub, "subjects/file-stem.md", text)
    write(hub, "sources/giant.txt", "x" * 4100)
    index.refresh(hub, db)
    rows = db.execute(
        "SELECT line, heading FROM chunk WHERE path = ? ORDER BY ord", ("subjects/file-stem.md",)
    ).fetchall()
    assert [tuple(row) for row in rows] == [(1, "First"), (3, "Second")]
    hit = search(db, "needle").hits[0]
    assert hit.line == 3
    assert hit.title == "Main title file stem [alternate] Other name"
    assert [
        len(row[0])
        for row in db.execute(
            "SELECT fts.text FROM fts JOIN chunk ON chunk.id = fts.rowid "
            "WHERE chunk.path = 'sources/giant.txt' ORDER BY chunk.ord"
        )
    ] == [1600, 1600, 900]
    assert [chunk.line for chunk in index.chunks("# A\n" + "x" * 1450 + "\n\nnext")] == [1, 3]
    assert max(len(chunk.text) for chunk in index.chunks("# A\n" + "x" * 1200 + "\n" + "y" * 1200)) <= 2000


def test_keyword_alternatives_stopwords_and_malformed_match(hub: Settings, db: sqlite3.Connection) -> None:
    write(hub, "sources/one.md", "gentle river\n")
    write(hub, "sources/two.md", "broad lake\n")
    write(hub, "sources/three.md", "gentle distant river\n")
    index.refresh(hub, db)
    assert len(search(db, "gentle river | broad lake").hits) == 2
    assert len(search(db, "gentle absent | broad absent").hits) == 3
    assert len(search(db, "the gentle").hits) == 2
    assert not search(db, "!!!").hits
    with pytest.raises(sqlite3.OperationalError):
        _rows(db, '"broken', "", exact=False, limit=10)
    assert search(db, "gentle", k=0).hits == ()


def test_symlinks_cannot_escape_root(hub: Settings, db: sqlite3.Connection) -> None:
    outside = hub.state / "outside.md"
    outside.write_text("A forbiddenword.\n", encoding="utf-8")
    page = write(hub, "subjects/page.md", "A validword.\n")
    (hub.root / "subjects" / "escape.md").symlink_to(outside)
    index.refresh(hub, db)
    assert not search(db, "forbiddenword").hits
    page.unlink()
    page.symlink_to(outside)
    assert reader.resolve(hub, db, "page").code == "missing"
    assert reader.read(hub, db, "page").code == "missing"


def test_settings_defaults_overrides_and_validation(settings_path: Path) -> None:
    defaults = load(settings_path)
    assert defaults.search.same_document == (r"\.part-\d+",)
    assert defaults.search.folders == (
        SearchFolder("sources", "source"),
        SearchFolder("records", "record"),
        SearchFolder("subjects", "page"),
        SearchFolder("people", "page"),
    )
    content = settings_path.read_text(encoding="utf-8")
    settings_path.write_text(
        content
        + """\n[search]
same_document = ['\\.copy']
[[search.folders]]
path = "custom"
kind = "note"
""",
        encoding="utf-8",
    )
    assert load(settings_path).search == Search((r"\.copy",), (SearchFolder("custom", "note"),))
    for table in (
        '[search]\nsame_document = ["["]',
        '[[search.folders]]\npath = "../escape"\nkind = "note"',
        '[[search.folders]]\npath = "custom"\nkind = 3',
    ):
        settings_path.write_text(content + "\n" + table, encoding="utf-8")
        with pytest.raises(SettingsError, match="search"):
            load(settings_path)


def test_refresh_updates_configuration_without_rechunking(hub: Settings, db: sqlite3.Connection) -> None:
    write(hub, "sources/page.part-1.md", "A usefulword.\n")
    index.refresh(hub, db)
    before = [tuple(row) for row in db.execute("SELECT * FROM chunk")]
    configured = replace(hub, search=Search((), (SearchFolder("sources", "note"),)))
    assert index.refresh(configured, db).unchanged == 1
    assert [tuple(row) for row in db.execute("SELECT * FROM chunk")] == before
    assert search(db, "usefulword").hits[0].kind == "note"
    assert db.execute("SELECT doc_key FROM doc").fetchone()[0] == "sources/page.part-1.md"


def test_cli_reader_commands(hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert (hub.state / "index.sqlite").is_file()
    write(hub, "subjects/page.md", "# Title\nSome queryword.\n")
    uid = new_subject_id()
    record = Record(uid, date(2026, 1, 2), "status", "A statement.", "A quote.", "capture", "0123456789abcdef")
    record_file = record_path(hub, record)
    write(hub, record_file.relative_to(hub.root).as_posix(), render(record) + "\n")
    capsys.readouterr()
    prefix = ["--settings", str(settings_path)]
    assert main([*prefix, "index"]) == 0
    assert capsys.readouterr().out == ""
    assert main([*prefix, "index", "--stats"]) == 0
    assert json.loads(capsys.readouterr().out) == {"added": 0, "changed": 0, "removed": 0, "unchanged": 2}
    before = (hub.state / "index.sqlite").read_bytes()
    for command in (
        ["search", "queryword", "--scope", "subjects", "--k", "1"],
        ["resolve", "page"],
        ["read", "page", "--offset", "2", "--limit", "1"],
        ["related", "page"],
        ["timeline", uid, "--since", "2026-01-01", "--until", "2026-01-31"],
    ):
        assert main([*prefix, *command]) == 0
        result = json.loads(capsys.readouterr().out)
        assert isinstance(result, dict)
        if command[0] == "search":
            assert result["tier"] == "keyword" and result["hits"][0]["path"] == "subjects/page.md"
        elif command[0] == "read":
            assert result["text"] == "Some queryword."
        elif command[0] == "timeline":
            assert result["records"][0]["day"] == "2026-01-02"
            assert result["records"][0]["statement"] == "A statement."
        else:
            assert result["code"] == "found"
    assert (hub.state / "index.sqlite").read_bytes() == before


def test_a_two_character_code_is_found_by_scanning_the_scope(hub: Settings, db: sqlite3.Connection) -> None:
    write(hub, "sources/plant-bed.md", "She planted ferns in bed B3 last spring.\n")
    write(hub, "sources/other.md", "Nothing about beds here.\n")
    index.refresh(hub, db)
    assert [hit.path for hit in search(db, "B3").hits] == ["sources/plant-bed.md"]
    assert [hit.path for hit in search(db, "B3", "sources/plant-bed.md").hits] == ["sources/plant-bed.md"]
    assert not search(db, "B3", "sources/other.md").hits
    assert not search(db, '"x"').hits


def test_search_hit_offsets_follow_read_order(hub: Settings, db: sqlite3.Connection) -> None:
    write(
        hub,
        "sources/offsets.md",
        "---\ncode: HDR-456\n---\n# First\n" + "x" * 500 + "\n## Matching\nneedleword ABC-789 B3\n",
    )
    index.refresh(hub, db)
    for query, start in (
        ("needleword", "## Matching"),
        ("ABC-789", "needleword ABC-789 B3"),
        ("B3", "needleword ABC-789 B3"),
        ("HDR-456", "code: HDR-456"),
    ):
        hit = search(db, query).hits[0]
        assert reader.read(hub, db, hit.path, offset=hit.line).text.startswith(start)


def test_read_continues_at_whole_lines(hub: Settings, db: sqlite3.Connection) -> None:
    lines = ["a" * 18000, "b" * 18000, "c" * 18000, "", "last"]
    write(hub, "sources/pages.txt", "\n".join(lines) + "\n")
    write(hub, "sources/oversized.txt", "x" * 41000 + "\nlast\n")
    index.refresh(hub, db)
    first = reader.read(hub, db, "pages")
    assert first.text == "\n".join(lines[:2])
    assert first.more and first.next_offset == 3
    second = reader.read(hub, db, "pages", offset=first.next_offset, limit=2)
    assert second.text == "\n".join(lines[2:4])
    assert second.more and second.next_offset == 5
    last = reader.read(hub, db, "pages", offset=second.next_offset)
    assert last.text == "last" and not last.more and last.next_offset == 0
    oversized = reader.read(hub, db, "oversized")
    assert oversized.text == "x" * 41000 and oversized.next_offset == 2
    assert reader.read(hub, db, "oversized", offset=oversized.next_offset).text == "last"
    assert reader.read(hub, db, "pages", offset=20).next_offset == 0


@pytest.mark.parametrize("state", ["missing", "damaged", "locked"])
def test_index_errors_surface_and_cli_reports_unavailable(
    hub: Settings,
    settings_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    state: str,
) -> None:
    with closing(index.open_db(hub, readonly=False)) as db:
        db.execute("BEGIN")
        db.execute("DROP TABLE fts")
        with pytest.raises(sqlite3.OperationalError):
            search(db, "queryword")
        db.rollback()
    path = hub.state / "index.sqlite"
    commands = [["search", "queryword"], ["read", "page"], ["resolve", "page"], ["related", "page"]]
    if state == "missing":
        path.unlink()
    elif state == "damaged":
        path.write_bytes(b"not a database")
        commands.append(["index"])
    else:
        # A WAL writer blocks another writer while readers can still use the index.
        commands = [["index"]]
        original = index.open_db

        def open_db(settings: Settings, *, readonly: bool = True) -> sqlite3.Connection:
            db = original(settings, readonly=readonly)
            db.execute("PRAGMA busy_timeout = 1")
            return db

        monkeypatch.setattr(index, "open_db", open_db)
    with closing(sqlite3.connect(path if state == "locked" else ":memory:")) as locked:
        if state == "locked":
            locked.execute("BEGIN EXCLUSIVE")
        capsys.readouterr()
        for command in commands:
            assert main(["--settings", str(settings_path), *command]) == 1
            assert capsys.readouterr().out == "hub example: index_unavailable\n"


def test_init_repairs_existing_empty_index(hub: Settings, settings_path: Path) -> None:
    (hub.state / "index.sqlite").write_bytes(b"")
    assert main(["--settings", str(settings_path), "init"]) == 0
    with closing(index.open_db(hub)) as db:
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        assert {"doc", "chunk", "fts", "tri", "link"} <= tables


def test_keyword_queries_keep_unicode_letters_and_digits(hub: Settings, db: sqlite3.Connection) -> None:
    write(hub, "sources/unicode.md", "José has a naïve idea about café ٤٢.\n")
    index.refresh(hub, db)
    for query in ("José", "naïve", "the café", "the café and ٤٢", "naïve idea | absent phrase"):
        result = search(db, query)
        assert result.tier == "keyword"
        assert result.hits[0].path == "sources/unicode.md"


def test_refresh_upgrades_stems_and_readers_use_indexed_queries(hub: Settings, db: sqlite3.Connection) -> None:
    uid = new_subject_id()
    write(hub, "subjects/Dest.md", f"---\nuid: {uid}\n---\nA target.\n")
    write(hub, "people/dest.md", "Another target.\n")
    write(hub, "subjects/start.md", f"[[DEST]] [[{uid}]] [[plain.txt]]\n")
    write(hub, "sources/plain.txt", "Text target.\n")
    index.refresh(hub, db)
    with db:
        db.execute("CREATE TABLE legacy_doc (path TEXT PRIMARY KEY, sha TEXT, title TEXT, kind TEXT, doc_key TEXT)")
        db.execute("INSERT INTO legacy_doc SELECT path, sha, title, kind, doc_key FROM doc")
        db.execute("DROP TABLE doc")
        db.execute("ALTER TABLE legacy_doc RENAME TO doc")
        db.execute("PRAGMA user_version = 1")
        db.execute("UPDATE chunk SET line = line + 3 WHERE path = 'subjects/Dest.md'")
    index.refresh(hub, db)
    assert db.execute("SELECT stem FROM doc WHERE path = 'subjects/Dest.md'").fetchone()[0] == "dest"
    assert search(db, "target", "subjects/Dest.md").hits[0].line == 1
    queries: list[str] = []
    db.set_trace_callback(queries.append)
    assert reader.resolve(hub, db, "DEST").paths == ("people/dest.md", "subjects/Dest.md")
    assert reader.resolve(hub, db, "SUBJECTS/DEST.MD").paths == ("subjects/Dest.md",)
    assert reader.resolve(hub, db, uid).paths == ("subjects/Dest.md",)
    result = reader.related(hub, db, "start")
    assert result.outgoing == ("people/dest.md", "sources/plain.txt", "subjects/Dest.md")
    assert reader.related(hub, db, "subjects/Dest.md").incoming == ("subjects/start.md",)
    db.set_trace_callback(None)
    assert len(queries) <= 16
    for query in queries:
        plan = [row[3] for row in db.execute("EXPLAIN QUERY PLAN " + query)]
        assert not any(step.startswith("SCAN") for step in plan), plan


def test_other_cli_reads_do_not_report_write_failed(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (hub.state / "queue.sqlite").write_bytes(b"not a database")
    capsys.readouterr()
    for command in ("health", "status"):
        assert main(["--settings", str(settings_path), command]) == 1
        assert capsys.readouterr().out == "hub example: read_failed\n"


def test_a_records_citation_resolves_to_its_source_file(hub: Settings, db: sqlite3.Connection) -> None:
    path = hub.root / hub.layout.sources / "talk.txt"
    path.write_text("We agreed to proceed with the talk.", encoding="utf-8")
    relative = str(path.relative_to(hub.root))
    source = queue.Source("meeting:abc", queue.file_version(path), "meeting", relative, "shared", datetime.now(UTC))
    assert reader.resolve(hub, db, "meeting:abc").code == "missing"
    with closing(queue.open_db(hub)) as queued:
        assert queue.enqueue(queued, source)
    for citation in ("meeting:abc", f"meeting:abc@{source.version}"):
        assert reader.resolve(hub, db, citation) == reader.Resolved("found", (relative,))
    assert reader.resolve(hub, db, "meeting:abc@0000000000000000").code == "missing"


def _file_records(hub: Settings, subject: str, place: str, days: tuple[int, ...]) -> list[Record]:
    """Publish one record a day from one source under `place`, the way a librarian pass would."""
    text = " ".join(f"On day {day} we agreed to proceed with step {day}." for day in days)
    path = write(hub, f"sources/{place}/talk.txt", text)
    relative = path.relative_to(hub.root).as_posix()
    source = queue.Source(f"talk:{place}", queue.file_version(path), "text", relative, "shared", datetime.now(UTC))
    records = [
        Record(
            subject,
            date(2026, 11, day),
            "decision",
            f"The team will proceed with step {day}.",
            f"we agreed to proceed with step {day}",
            source.source_id,
            source.version,
        )
        for day in days
    ]
    with closing(queue.open_db(hub)) as queue_db:
        assert queue.enqueue(queue_db, source)
        assert publish(hub, queue_db, source, records).code == "landed"
    return records


def test_a_search_returns_the_records_of_the_place_searched(
    hub: Settings, db: sqlite3.Connection, settings_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    subject = write_subject(hub, "Resilient systems", "project", "shared")
    _file_records(hub, subject.uid, "north", (3,))
    _file_records(hub, subject.uid, "south", (4, 5, 6))
    index.refresh(hub, db)
    sources, records = hub.layout.sources, hub.layout.records

    def found(query: str, scope: str) -> list[tuple[str, str]]:
        return [(hit.day, hit.source) for hit in record_hits(db, query, scope, sources, records, 5)]

    north, south = "sources/north/talk.txt", "sources/south/talk.txt"
    # Anywhere outside the sources, every record is a candidate and the newest comes first.
    # One source gives two before another is passed over; what is left then fills the list.
    assert found("proceed", "") == [
        ("2026-11-06", south),
        ("2026-11-05", south),
        ("2026-11-03", north),
        ("2026-11-04", south),
    ]
    assert [hit.day for hit in record_hits(db, "proceed", "", sources, records, 3)] == [
        "2026-11-06",
        "2026-11-05",
        "2026-11-03",
    ]
    assert found("proceed", "subjects") == found("proceed", "")
    # Inside the sources, a record belongs to the place its source was read from.
    assert found("proceed", "sources/north") == [("2026-11-03", north)]
    assert found("proceed", south) == [("2026-11-06", south), ("2026-11-05", south), ("2026-11-04", south)]
    assert found("2026-11-04", "sources") == [("2026-11-04", south)]
    assert found("proceed", records) == [] and found("absentword", "") == []
    hit = record_hits(db, "step 4", "", sources, records, 1)[0]
    assert (hit.subject, hit.label, hit.statement) == (
        "Resilient systems",
        "decision",
        "The team will proceed with step 4.",
    )
    assert hit.statement in reader.read(hub, db, hit.path, offset=hit.line, limit=1).text
    # Asked for apart, records leave the document list; a search of the record files still finds them.
    assert all(not found.path.startswith(records) for found in search(db, "proceed", without=records).hits)
    assert search(db, "proceed", records, without=records).hits
    capsys.readouterr()
    command = ["--settings", str(settings_path), "search", "proceed", "--scope", "sources/north"]
    assert main(command) == 0
    assert "records" not in json.loads(capsys.readouterr().out)
    settings_path.write_text(settings_path.read_text(encoding="utf-8") + "[reader]\nrecords = 3\n", encoding="utf-8")
    assert main(command) == 0
    output = json.loads(capsys.readouterr().out)
    assert [row["day"] for row in output["records"]] == ["2026-11-03"]
    assert all(not row["path"].startswith(records) for row in output["hits"])


def test_a_subject_page_reads_with_its_latest_records(
    hub: Settings, db: sqlite3.Connection, settings_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    subject = write_subject(hub, "Resilient systems", "project", "shared")
    filed = _file_records(hub, subject.uid, "south", (3, 4, 5))
    write(hub, "people/member.md", f'---\nsubject: "{subject.uid}"\n---\nA page of the subject.\n')
    write(hub, "people/other.md", "A page of no subject.\n")
    index.refresh(hub, db)
    page = subject.path.relative_to(hub.root).as_posix()
    latest = reader.read(hub, db, page, records=2).latest
    assert (latest.subject, latest.title) == (subject.uid, "Resilient systems")
    assert [(line.day, line.statement) for line in latest.records] == [
        ("2026-11-05", "The team will proceed with step 5."),
        ("2026-11-04", "The team will proceed with step 4."),
    ]
    assert latest.records[0].source == "sources/south/talk.txt"
    assert latest.records[0].path == record_path(hub, filed[2]).relative_to(hub.root).as_posix()
    assert latest.days == (("2026-11-05", 1), ("2026-11-04", 1), ("2026-11-03", 1))
    assert reader.read(hub, db, "people/member.md", records=2).latest == latest
    # Only a subject's page opens with records, and only its first part.
    assert not reader.read(hub, db, "people/other.md", records=2).latest.subject
    assert not reader.read(hub, db, page, offset=2, records=2).latest.subject
    assert not reader.read(hub, db, page).latest.subject
    capsys.readouterr()
    assert main(["--settings", str(settings_path), "read", "member"]) == 0
    assert "latest" not in json.loads(capsys.readouterr().out)
    settings_path.write_text(settings_path.read_text(encoding="utf-8") + "[reader]\nlatest = 1\n", encoding="utf-8")
    assert main(["--settings", str(settings_path), "read", "member"]) == 0
    output = json.loads(capsys.readouterr().out)
    assert output["latest"]["records"][0]["statement"] == "The team will proceed with step 5."
    assert main(["--settings", str(settings_path), "read", "other"]) == 0
    assert "latest" not in json.loads(capsys.readouterr().out)


def test_a_dated_note_is_a_document_of_the_page_it_was_written_on(
    hub: Settings, db: sqlite3.Connection, settings_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    subject = write_subject(hub, "Resilient systems", "project", "shared")
    filed = _file_records(hub, subject.uid, "south", (3,))
    records = hub.layout.records
    write(hub, "people/member.md", f'---\nsubject: "{subject.uid}"\n---\nA page of the subject.\n')
    write(hub, "people/other.md", "A page of no subject.\n")
    older = f"{records}/{subject.uid}/2026/10-02-planting-rehearsal.md"
    newer = f"{records}/{subject.uid}/2026/10-09-planting.md"
    header = '---\ntitle: "{}"\npage: "people/member.md"\n---\n'
    write(hub, older, header.format("Planting rehearsal") + "The rehearsal found a stalewidget.\n")
    write(hub, newer, header.format("Planting") + "The planting replaced the stalewidget.\n")
    index.refresh(hub, db)

    def found(scope: str) -> list[str]:
        return [hit.path for hit in search(db, "stalewidget", scope, without=records).hits]

    # A note stays a document where record files leave, and a search of its page's folder finds it.
    assert sorted(found("")) == sorted(found("people")) == sorted(found("people/member.md")) == [older, newer]
    assert found("subjects") == found("sources") == found("people/other.md") == []
    assert all(path != older for path in [hit.path for hit in search(db, "proceed", without=records).hits])
    # The notes do not read as records.
    assert reader.timeline(hub, subject.uid, date.min, date.max) == filed
    member = reader.read(hub, db, "people/member.md", records=1).latest
    assert [(note.day, note.path) for note in member.notes] == [("2026-10-09", newer)]
    assert member.notes[0].title == "Planting"
    assert member.note_count == 2 and member.records
    # The subject's own page lists every note filed under it; a page with neither has nothing before it.
    page = subject.path.relative_to(hub.root).as_posix()
    assert [note.path for note in reader.read(hub, db, page, records=5).latest.notes] == [newer, older]
    assert reader.read(hub, db, "people/other.md", records=5).latest == reader.Latest()
    settings_path.write_text(settings_path.read_text(encoding="utf-8") + "[reader]\nlatest = 5\n", encoding="utf-8")
    capsys.readouterr()
    assert main(["--settings", str(settings_path), "read", newer]) == 0
    assert "latest" not in json.loads(capsys.readouterr().out)


def _document_page(hub: Settings, subject: str, title: str, day: int, link: str = "", joined: bool = False) -> str:
    uid = new_subject_id()
    sha = f"{day:064x}"
    path = hub.root / hub.layout.documents / f"{uid}.md"
    at = datetime(2026, 11, day, 15, tzinfo=UTC)
    version = documents.Version(sha, at, f"v{day}", "", f"sources/files/{uid}.md")
    share = documents.Occurrence(sha[:16], at, "sources/chat/talk.txt", "owner", "", f"t{day}", link=link)
    document = documents.Document(
        uid, path, title, "", "", sha, (version, share), "judged", subjects=(subject,), description=f"About {title}."
    )
    write(
        hub,
        path.relative_to(hub.root).as_posix(),
        documents.render_stub(document, uid) if joined else documents.render(document),
    )
    return path.relative_to(hub.root).as_posix()


def test_a_subject_page_lists_its_documents_and_those_of_subjects_folded_into_it(
    hub: Settings, db: sqlite3.Connection, settings_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    subject = write_subject(hub, "Resilient systems", "project", "shared")
    folded = write_subject(hub, "Resilience notes", "project", "shared")
    assert fold(hub, folded.uid, subject.uid).code == "folded"
    old = _document_page(hub, subject.uid, "Design overview", 3, link="https://chat.example/p1")
    newest = _document_page(hub, folded.uid, "Map draft", 6)
    middle = _document_page(hub, subject.uid, "Architecture diagram", 5, link="https://chat.example/p2")
    _document_page(hub, subject.uid, "Old copy", 7, joined=True)
    _document_page(hub, new_subject_id(), "Other work", 8)
    index.refresh(hub, db)
    page = subject.path.relative_to(hub.root).as_posix()
    latest = reader.read(hub, db, page, document_count=2).latest
    assert [(d.title, d.path, d.label, d.first_shared, d.link) for d in latest.documents] == [
        ("Map draft", newest, "v6", "2026-11-06", ""),
        ("Architecture diagram", middle, "v5", "2026-11-05", "https://chat.example/p2"),
    ]
    assert latest.documents[0].description == "About Map draft."
    assert latest.documents_left == 1 and not latest.records
    # Documents come with the page's first part only, and none without a cap.
    assert not reader.read(hub, db, page, offset=2, document_count=2).latest.documents
    assert not reader.read(hub, db, page, records=2).latest.documents
    settings_path.write_text(settings_path.read_text(encoding="utf-8") + "[reader]\ndocuments = 5\n", encoding="utf-8")
    capsys.readouterr()
    assert main(["--settings", str(settings_path), "read", page]) == 0
    listed = json.loads(capsys.readouterr().out)["latest"]
    assert [d["path"] for d in listed["documents"]] == [newest, middle, old]
    assert listed["documents_left"] == 0


def _mention(hub: Settings, filed: Subject, day: int, statement: str, scope: str = "", topic: str = "") -> None:
    version = f"{day:016x}"
    record = Record(
        filed.uid, date(2026, 1, day), "status", statement, "Seed order", "notes:batch", version, topic=topic
    )
    if scope:
        source = queue.Source(record.source_id, version, "notes", f"sources/{day}.md", scope, datetime.now(UTC))
        with closing(queue.open_db(hub)) as db:
            assert queue.enqueue(db, source)
    path = record_path(hub, record)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(render(record) + "\n", encoding="utf-8")


def test_mentions_follow_the_cited_version_across_shared_filings(hub: Settings, db: sqlite3.Connection) -> None:
    target = write_subject(hub, "Seed order", "project", "scope-a")
    other = write_subject(hub, "Seed order", "project", "scope-b")
    shared = write_subject(hub, "Stock list", "project", "shared")
    _mention(hub, other, 1, "Seed order confirmed.", "scope-b")
    _mention(hub, shared, 2, "Seed order placed.", "scope-a")
    _mention(hub, shared, 3, "Seed order revised.", "scope-b")
    _mention(hub, shared, 4, "Seed order pending.")
    _mention(hub, other, 5, "Seed order delayed.")
    local = write_subject(hub, "Purchasing", "project", "scope-a")
    _mention(hub, local, 6, "Seed order arrived.")
    index.refresh(hub, db)
    page = target.path.relative_to(hub.root).as_posix()
    hits = reader.read(hub, db, page).latest.mentions
    assert [(hit.statement, hit.subject, hit.source) for hit in hits] == [
        ("Seed order arrived.", local.title, ""),
        ("Seed order placed.", shared.title, "sources/2.md"),
    ]
    assert [hit.day for hit in reader.read(hub, db, other.path.relative_to(hub.root).as_posix()).latest.mentions] == [
        "2026-01-03"
    ]


def test_mentions_match_whole_names_only_in_statements(hub: Settings, db: sqlite3.Connection) -> None:
    target = write_subject(hub, "Seed order", "project", "shared")
    target.path.write_bytes(update_subject_header(target, aliases=("Plant list", "May")))
    person = write_subject(hub, "First Surname", "person", "shared")
    person.path.write_bytes(update_subject_header(person, aliases=("First",)))
    filed = write_subject(hub, "Supplies", "project", "shared")
    _mention(hub, filed, 1, "The PLANT LIST is ready.")
    _mention(hub, filed, 2, "First revised the seed orders.")
    _mention(hub, filed, 3, "First Surname may reply.")
    _mention(hub, filed, 4, "The seed order is on the plant list.")
    index.refresh(hub, db)
    assert [hit.day for hit in reader.read(hub, db, target.path.relative_to(hub.root).as_posix()).latest.mentions] == [
        "2026-01-04",
        "2026-01-01",
    ]
    assert [hit.day for hit in reader.read(hub, db, person.path.relative_to(hub.root).as_posix()).latest.mentions] == [
        "2026-01-03"
    ]


def test_mentions_skip_the_whole_timeline_before_limiting(
    hub: Settings, db: sqlite3.Connection, settings_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = write_subject(hub, "General work", "root", "shared")
    target = write_subject(hub, "Seed order", "project", "shared", topics=((root.uid, "Supplies"),))
    folded = write_subject(hub, "Old plan", "project", "shared")
    assert fold(hub, folded.uid, target.uid).code == "folded"
    filed = write_subject(hub, "Delivery", "project", "shared")
    for day in range(1, 12):
        _mention(hub, filed, day, f"Seed order update {day}.")
    _mention(hub, target, 12, "Seed order started.")
    _mention(hub, folded, 13, "Seed order changed.")
    _mention(hub, root, 14, "Seed order completed.", topic="Supplies")
    index.refresh(hub, db)
    page = target.path.relative_to(hub.root).as_posix()
    opening = reader.read(hub, db, page, records=1).latest
    assert len(opening.mentions) == 10
    assert [hit.day for hit in opening.mentions] == [f"2026-01-{day:02}" for day in range(11, 1, -1)]
    assert not reader.read(hub, db, page, offset=2).latest.mentions
    base = settings_path.read_text(encoding="utf-8")
    settings_path.write_text(base + "[reader]\nmentions = 1\n", encoding="utf-8")
    assert len(reader.read(load(settings_path), db, page).latest.mentions) == 1
    capsys.readouterr()
    assert (
        main(
            ["--settings", str(settings_path), "timeline", target.uid, "--since", "2026-01-01", "--until", "2026-01-03"]
        )
        == 0
    )
    assert [hit["day"] for hit in json.loads(capsys.readouterr().out)["mentions"]] == ["2026-01-03"]
    settings_path.write_text(base + "[reader]\nmentions = 0\n", encoding="utf-8")
    assert not reader.read(load(settings_path), db, page, records=1).latest.mentions


def test_mentions_leave_out_a_namesake_and_a_longer_title_and_keep_a_folded_name(
    hub: Settings, db: sqlite3.Connection
) -> None:
    target = write_subject(hub, "Pat O\u2019Brien", "person", "shared")
    namesake = write_subject(hub, "Pat O\u2019Brien", "person", "shared")
    order = write_subject(hub, "Seed order", "project", "shared")
    longer = write_subject(hub, "Seed order pipeline", "project", "shared")
    folded = write_subject(hub, "Old plan", "project", "shared")
    assert fold(hub, folded.uid, order.uid).code == "folded"
    filed = write_subject(hub, "Delivery", "project", "shared")
    _mention(hub, namesake, 1, "Pat O'Brien resigned.")
    _mention(hub, filed, 2, "Pat O'Brien will reply.")
    _mention(hub, longer, 3, "The seed order pipeline is slow.")
    _mention(hub, longer, 4, "The seed order pipeline waits on the seed order.")
    _mention(hub, filed, 5, "The Old plan is delayed.")
    index.refresh(hub, db)

    def days(subject: Subject) -> list[str]:
        return [hit.day for hit in reader.read(hub, db, subject.path.relative_to(hub.root).as_posix()).latest.mentions]

    assert days(target) == ["2026-01-02"]
    assert days(order) == ["2026-01-05"]


def test_a_timeline_without_an_index_still_prints_its_records(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    target = write_subject(hub, "Seed order", "project", "shared")
    _mention(hub, target, 1, "Seed order started.")
    (hub.state / "index.sqlite").unlink(missing_ok=True)
    capsys.readouterr()
    command = [
        "--settings",
        str(settings_path),
        "timeline",
        target.uid,
        "--since",
        "2026-01-01",
        "--until",
        "2026-01-02",
    ]
    assert main(command) == 0
    answer = capsys.readouterr()
    assert "mentions left out" in answer.err
    assert [r["statement"] for r in json.loads(answer.out)["records"]] == ["Seed order started."]
