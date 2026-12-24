from __future__ import annotations

import io
import json
import re
import sqlite3
import subprocess
import sys
from collections.abc import Callable, Iterator
from contextlib import closing
from dataclasses import dataclass, field, replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from urllib.request import Request

import pytest

from hubcore import index, vectors
from hubcore.cli import main
from hubcore.layout import subjects
from hubcore.search import search
from hubcore.settings import Settings, SettingsError, Vectors, load


@dataclass
class Endpoint:
    requests: list[dict] = field(default_factory=list)
    fail_at: int = 0
    response: object = None
    during: Callable[[], None] | None = None


def direction(text: str) -> list[float]:
    words = re.findall(r"\w+", text.lower())
    groups = ({"cat", "feline", "kitten"}, {"dog", "canine", "puppy"}, {"river", "stream", "water"})
    return [float(sum(word in group for word in words)) for group in groups] + [0.1] * 5


@pytest.fixture
def endpoint(monkeypatch: pytest.MonkeyPatch) -> Endpoint:
    service = Endpoint()

    def request(request: Request, *, timeout: int) -> io.BytesIO:
        assert isinstance(request.data, bytes)
        payload = json.loads(request.data)
        service.requests.append(payload)
        assert set(payload) == {"model", "input", "truncate"}
        assert isinstance(payload["model"], str) and payload["truncate"] is True
        assert timeout in (10, 600)
        if service.during:
            service.during()
        if service.fail_at and len(service.requests) >= service.fail_at:
            raise OSError("endpoint down")
        response = (
            service.response
            if service.response is not None
            else {"embeddings": [direction(text) for text in payload["input"]]}
        )
        return io.BytesIO(json.dumps(response).encode())

    monkeypatch.setattr(vectors, "urlopen", request)
    return service


@pytest.fixture
def hub(hub: Settings) -> Settings:
    # These tests count indexed files, so they start from a hub with no subject pages.
    for subject in subjects(hub).values():
        subject.path.unlink()
    with closing(index.open_db(hub, readonly=False)) as db:
        index.refresh(hub, db)
    return hub


@pytest.fixture
def vector_settings(hub: Settings) -> Settings:
    config = Vectors(
        "http://127.0.0.1:9/embed", "test-model", "task: search result | query: {q}", "title: {title} | text: {text}"
    )
    return replace(hub, search=replace(hub.search, vectors=config))


@pytest.fixture
def configured(vector_settings: Settings, endpoint: Endpoint) -> Settings:
    return vector_settings


@pytest.fixture
def db(hub: Settings) -> Iterator[sqlite3.Connection]:
    with closing(index.open_db(hub, readonly=False)) as db:
        yield db


def write(hub: Settings, path: str, text: str) -> Path:
    target = hub.root / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    return target


def prepare(hub: Settings, db: sqlite3.Connection) -> Vectors:
    index.refresh(hub, db)
    vectors.embed_pending(hub, db)
    assert hub.search.vectors is not None
    return hub.search.vectors


def stored(db: sqlite3.Connection) -> list[tuple]:
    full = [tuple(row) for row in db.execute("SELECT id, embedding FROM vector ORDER BY id")]
    assert [row[0] for row in db.execute("SELECT rowid FROM chunk_bits ORDER BY rowid")] == [row[0] for row in full]
    return full


def test_a_missing_hub_root_leaves_the_existing_index_intact(configured: Settings, db: sqlite3.Connection) -> None:
    path = write(configured, "sources/cats.md", "A feline naps here.")
    prepare(configured, db)
    before = stored(db)
    assert before
    relative = path.relative_to(configured.root).as_posix()
    moved = configured.root.rename(configured.root.with_name("moved-hub"))

    with pytest.raises(FileNotFoundError, match=r"hub\.root"):
        index.refresh(configured, db)

    assert stored(db) == before
    assert [hit.path for hit in search(db, "feline").hits] == [relative]

    moved.rename(configured.root)
    path.parent.rename(configured.root / "moved-sources")
    assert index.refresh(configured, db).removed == 1
    assert stored(db) == []


def configure_file(path: Path, url: str = "http://127.0.0.1:9/embed") -> None:
    with path.open("a", encoding="utf-8") as stream:
        stream.write(
            "\n[search.vectors]\n"
            f'endpoint = "{url}"\nmodel = "test-model"\n'
            'query_prompt = "task: search result | query: {q}"\n'
            'document_prompt = "title: {title} | text: {text}"\n'
        )


def test_incremental_embeddings(configured: Settings, db: sqlite3.Connection, endpoint: Endpoint) -> None:
    page = write(configured, "sources/notes.md", "# Notes\n" + "feline " * 100 + "\n## Details\n" + "canine " * 100)
    other = write(configured, "subjects/other.md", "river")
    config = prepare(configured, db)
    assert len(stored(db)) == 3
    assert len(endpoint.requests[0]["input"]) == 3
    assert vectors.embed_pending(configured, db) == vectors.EmbedStats()
    assert len(endpoint.requests) == 1
    unchanged = stored(db)[-1]
    page.write_text(page.read_text().replace("canine", "puppy"), encoding="utf-8")
    index.refresh(configured, db)
    # A run out of time leaves the rest due, and the next run takes it.
    assert vectors.embed_pending(configured, db, budget_seconds=0) == vectors.EmbedStats(0, 2)
    assert vectors.embed_pending(configured, db) == vectors.EmbedStats(2, 0)
    assert unchanged in stored(db)
    other.unlink()
    index.refresh(configured, db)
    assert len(stored(db)) == 2
    assert unchanged not in stored(db)
    assert "subjects/other.md" not in {row["path"] for row in vectors.rank(config, db, "river")}
    page.unlink()
    index.refresh(configured, db)
    assert stored(db) == []
    assert search(db, "cat", vectors=config).note == "vectors_unavailable"


@pytest.mark.parametrize("field_name", ["model", "document_prompt"])
def test_changed_configuration_reembeds_everything(
    configured: Settings, db: sqlite3.Connection, endpoint: Endpoint, field_name: str
) -> None:
    for folder in ("sources/one", "sources/two"):
        write(configured, f"{folder}/page.md", "# Heading\nfeline")
    config = prepare(configured, db)
    assert len(endpoint.requests[0]["input"]) == 2
    assert endpoint.requests[0]["input"][0] == "title: Heading page | Heading | text: # Heading\nfeline"
    replacement = replace(config, **{field_name: "other-model" if field_name == "model" else "{text} {title}"})
    changed = replace(configured, search=replace(configured.search, vectors=replacement))
    asked = len(endpoint.requests)
    stale = search(db, "which page mentions a feline", "", 10, replacement)
    assert stale.note == "vectors_unavailable" and stale.hits and len(endpoint.requests) == asked
    assert vectors.embed_pending(changed, db) == vectors.EmbedStats(2, 0)
    assert len(stored(db)) == 2
    assert len(endpoint.requests[-1]["input"]) == 2
    assert search(db, "which page mentions a feline", "", 10, replacement).note == ""
    query_only = replace(changed, search=replace(changed.search, vectors=replace(replacement, query_prompt="{q}!")))
    assert vectors.embed_pending(query_only, db) == vectors.EmbedStats()


def test_synonyms_and_scope(configured: Settings, db: sqlite3.Connection) -> None:
    write(configured, "sources/animal.md", "feline")
    write(configured, "subjects/animal.md", "kitten")
    write(configured, "sources/nested/water.md", "stream")
    index.refresh(configured, db)
    config = configured.search.vectors
    assert not search(db, "cat", vectors=config).hits
    assert search(db, "cat", vectors=config).note == "vectors_unavailable"
    vectors.embed_pending(configured, db)
    assert not search(db, "cat").hits
    result = search(db, "cat", vectors=config)
    assert result.tier == "fused" and result.hits[0].path == "sources/animal.md"
    assert result.hits[0].line == 1 and result.hits[0].excerpt == "feline"
    assert result.note == ""
    assert {hit.path for hit in search(db, "cat", "sources", vectors=config).hits} == {
        "sources/animal.md",
        "sources/nested/water.md",
    }
    assert [hit.path for hit in search(db, "cat", "subjects/animal.md", vectors=config).hits] == ["subjects/animal.md"]
    assert not search(db, "cat", "source", vectors=config).hits


def test_inflight_replaced_chunks_are_skipped(configured: Settings, db: sqlite3.Connection, endpoint: Endpoint) -> None:
    page = write(configured, "sources/page.md", "feline")
    index.refresh(configured, db)

    def replace_chunk() -> None:
        page.write_text("canine")
        with closing(index.open_db(configured, readonly=False)) as writer:
            index.refresh(configured, writer)

    endpoint.during = replace_chunk
    assert vectors.embed_pending(configured, db) == vectors.EmbedStats(0, 1)
    assert not index.has_vectors(db)
    assert db.execute("SELECT embedded FROM chunk").fetchone()[0] == 0
    endpoint.during = None
    assert vectors.embed_pending(configured, db) == vectors.EmbedStats(1, 0)


def test_fusion_rewards_overlap(configured: Settings, db: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch) -> None:
    write(configured, "sources/z-both.md", "cat " + "canine " * 100)
    write(configured, "sources/a-keyword.md", "cat")
    write(configured, "sources/b-semantic.md", "kitten")
    config = prepare(configured, db)
    rows = db.execute(
        "SELECT doc.*, chunk.line, fts.text FROM chunk JOIN doc ON doc.path = chunk.path "
        "JOIN fts ON fts.rowid = chunk.id WHERE doc.path != 'sources/a-keyword.md' ORDER BY doc.path"
    ).fetchall()
    monkeypatch.setattr(vectors, "rank", lambda config, db, query, scope="", without="", earlier=False, count=50: rows)
    assert [hit.path for hit in search(db, "cat").hits] == ["sources/a-keyword.md", "sources/z-both.md"]
    result = search(db, "cat", k=3, vectors=config)
    assert result.tier == "fused"
    assert [hit.path for hit in result.hits] == ["sources/z-both.md", "sources/a-keyword.md", "sources/b-semantic.md"]
    assert next(hit for hit in result.hits if hit.path == "sources/a-keyword.md") == search(db, "cat").hits[0]


@pytest.mark.parametrize("embedded", [False, True])
def test_exact_never_embeds(configured: Settings, db: sqlite3.Connection, endpoint: Endpoint, embedded: bool) -> None:
    write(configured, "sources/code.md", "feline ABC-123")
    index.refresh(configured, db)
    if embedded:
        vectors.embed_pending(configured, db)
    count = len(endpoint.requests)
    for query in ("ABC-123", '"feline"'):
        result = search(db, query, vectors=configured.search.vectors)
        assert result.tier == "exact" and result.hits[0].path == "sources/code.md"
        assert not result.note
    assert len(endpoint.requests) == count


def test_endpoint_down_falls_back_and_preserves_vectors(
    configured: Settings,
    db: sqlite3.Connection,
    endpoint: Endpoint,
    settings_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    write(configured, "sources/page.md", "cat")
    config = prepare(configured, db)
    before = stored(db)
    configure_file(settings_path)
    endpoint.fail_at = 1
    result = search(db, "cat", vectors=config)
    assert result.hits == search(db, "cat").hits
    assert result.tier == "keyword" and result.note == "embedder_unavailable"
    prefix = ["--settings", str(settings_path)]
    assert main([*prefix, "search", "cat"]) == 0
    assert json.loads(capsys.readouterr().out)["note"] == "embedder_unavailable"
    write(configured, "sources/other.md", "canine")
    index.refresh(configured, db)
    assert main([*prefix, "embed"]) == 1
    assert capsys.readouterr().out == "hub example: embed_unavailable\n"
    assert stored(db) == before


def test_no_configuration(
    hub: Settings,
    db: sqlite3.Connection,
    settings_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setitem(sys.modules, "sqlite_vec", None)
    write(hub, "sources/page.md", "cat")
    index.refresh(hub, db)
    assert vectors.embed_pending(hub, db) == vectors.EmbedStats()
    assert search(db, "cat").tier == "keyword"
    assert db.execute("SELECT embedded FROM chunk").fetchone()[0] == 0
    assert not index.has_vectors(db)
    assert main(["--settings", str(settings_path), "embed"]) == 0
    assert capsys.readouterr().out == ""
    assert main(["--settings", str(settings_path), "embed", "--stats"]) == 0
    assert json.loads(capsys.readouterr().out) == {"embedded": 0, "remaining": 0}
    assert main(["--settings", str(settings_path), "search", "cat"]) == 0
    assert "note" not in json.loads(capsys.readouterr().out)
    result = subprocess.run(
        [
            sys.executable,
            "-S",
            "-c",
            "import sys; sys.path.insert(0, sys.argv[1]); import hubcore.cli; assert 'sqlite_vec' not in sys.modules",
            str(Path(index.__file__).resolve().parents[1]),
        ],
        cwd=settings_path.parent,
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("embedded", [False, True])
def test_missing_library(
    configured: Settings,
    db: sqlite3.Connection,
    settings_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    embedded: bool,
) -> None:
    configure_file(settings_path)
    write(configured, "sources/page.md", "cat")
    index.refresh(configured, db)
    if embedded:
        vectors.embed_pending(configured, db)
    monkeypatch.setitem(sys.modules, "sqlite_vec", None)
    prefix = ["--settings", str(settings_path)]
    before = (configured.state / "index.sqlite").read_bytes()
    assert main([*prefix, "search", "cat"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["tier"] == "keyword" and result["note"] == "vectors_unavailable"
    assert result["hits"][0]["path"] == "sources/page.md"
    assert main([*prefix, "embed"]) == 1
    assert capsys.readouterr().out == "hub example: index_unavailable\n"
    assert (configured.state / "index.sqlite").read_bytes() == before


def test_writer_without_extension_changes_nothing(
    configured: Settings,
    db: sqlite3.Connection,
    settings_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    page = write(configured, "sources/page.md", "cat")
    prepare(configured, db)
    configure_file(settings_path)
    page.write_text("dog")
    monkeypatch.setitem(sys.modules, "sqlite_vec", None)
    before = (configured.state / "index.sqlite").read_bytes()
    assert main(["--settings", str(settings_path), "index"]) == 1
    assert capsys.readouterr().out == "hub example: index_unavailable\n"
    disabled = replace(configured, search=replace(configured.search, vectors=None))
    with closing(index.open_db(disabled, readonly=False)) as writer, pytest.raises(sqlite3.OperationalError):
        index.refresh(disabled, writer)
    assert (configured.state / "index.sqlite").read_bytes() == before


def test_long_lived_reader(configured: Settings, db: sqlite3.Connection) -> None:
    write(configured, "sources/first.md", "river")
    config = prepare(configured, db)
    with closing(index.open_db(configured)) as reader:
        assert search(reader, "cat", vectors=config).hits[0].path == "sources/first.md"
        page = write(configured, "sources/second.md", "feline")
        index.refresh(configured, db)
        vectors.embed_pending(configured, db)
        assert search(reader, "cat", k=1, vectors=config).hits[0].path == "sources/second.md"
        page.write_text("canine")
        index.refresh(configured, db)
        result = search(reader, "cat", vectors=config)
        assert result.note == ""
        assert "sources/second.md" not in {hit.path for hit in result.hits}


def test_batches_commit_and_resume(configured: Settings, db: sqlite3.Connection, endpoint: Endpoint) -> None:
    for number in range(67):
        write(configured, f"sources/{number}.md", "feline " + "x" * number)
    index.refresh(configured, db)
    endpoint.fail_at = 2
    with pytest.raises(vectors.EmbedError):
        vectors.embed_pending(configured, db)
    assert len(stored(db)) == 32
    assert db.execute("SELECT count(*) FROM chunk WHERE embedded = 1").fetchone()[0] == 32
    lengths = [len(text) for text in endpoint.requests[0]["input"]]
    assert lengths == sorted(lengths)
    assert search(db, "cat", vectors=configured.search.vectors).note == "embedder_unavailable"
    endpoint.fail_at = 0
    assert search(db, "cat", vectors=configured.search.vectors).note == ""
    assert vectors.embed_pending(configured, db) == vectors.EmbedStats(35, 0)
    assert [len(request["input"]) for request in endpoint.requests] == [32, 32, 1, 1, 32, 3]


def test_chunk_limit(configured: Settings, db: sqlite3.Connection) -> None:
    config = configured.search.vectors
    assert config is not None
    limited = replace(configured, search=replace(configured.search, vectors=replace(config, chunks_per_file=1)))
    write(limited, "sources/page.md", "# First\n" + "feline " * 100 + "\n## Second\ncanine")
    index.refresh(limited, db)
    assert db.execute("SELECT count(*) FROM chunk").fetchone()[0] == 2
    assert vectors.embed_pending(limited, db) == vectors.EmbedStats(1, 0)
    assert len(stored(db)) == 1
    expanded = replace(limited, search=replace(limited.search, vectors=config))
    assert vectors.embed_pending(expanded, db) == vectors.EmbedStats(1, 0)
    assert len(stored(db)) == 2


def test_request_timeouts(
    configured: Settings, db: sqlite3.Connection, endpoint: Endpoint, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = vectors.urlopen
    timeouts: list[int] = []

    def urlopen(request: Request, *, timeout: int) -> object:
        timeouts.append(timeout)
        return original(request, timeout=timeout)

    monkeypatch.setattr(vectors, "urlopen", urlopen)
    write(configured, "sources/page.md", "cat")
    config = prepare(configured, db)
    assert endpoint.requests[0]["input"] == ["title: page | text: cat"]
    search(db, "kitten", vectors=config)
    assert endpoint.requests[-1]["input"] == ["task: search result | query: kitten"]
    assert timeouts == [600, 10]


@pytest.mark.parametrize(
    "response",
    [
        {"embeddings": []},
        {"embeddings": [[0] * 8]},
        {"embeddings": [["bad"]]},
        {"embeddings": [[float("nan")]]},
        {"embeddings": [[float("inf")]]},
        {"embeddings": [[True]]},
        {"embeddings": [[]]},
        {"wrong": []},
        {"embeddings": [[1, 2]]},
        {"embeddings": [[1e100]]},
        {"embeddings": [[1e-100]]},
        [],
    ],
)
def test_bad_embeddings_preserve_vectors(
    configured: Settings, db: sqlite3.Connection, endpoint: Endpoint, response: object
) -> None:
    write(configured, "sources/page.md", "cat")
    config = prepare(configured, db)
    before = stored(db)
    endpoint.response = response
    assert search(db, "cat", vectors=config).note == "embedder_unavailable"
    write(configured, "sources/new.md", "dog")
    index.refresh(configured, db)
    with pytest.raises(vectors.EmbedError):
        vectors.embed_pending(configured, db)
    assert stored(db) == before
    assert db.execute("SELECT embedded FROM chunk WHERE path = 'sources/new.md'").fetchone()[0] == 0


def test_mixed_width_response(configured: Settings, db: sqlite3.Connection, endpoint: Endpoint) -> None:
    write(configured, "sources/first.md", "cat")
    write(configured, "sources/second.md", "dog")
    index.refresh(configured, db)
    endpoint.response = {"embeddings": [[1, 0], [1, 0, 0]]}
    with pytest.raises(vectors.EmbedError):
        vectors.embed_pending(configured, db)
    assert not index.has_vectors(db)
    assert db.execute("SELECT count(*) FROM chunk WHERE embedded = 1").fetchone()[0] == 0


def test_width_checked_after_last_vector_removed(
    configured: Settings, db: sqlite3.Connection, endpoint: Endpoint
) -> None:
    page = write(configured, "sources/page.md", "cat")
    prepare(configured, db)
    page.write_text("dog")
    index.refresh(configured, db)
    assert stored(db) == []
    endpoint.response = {"embeddings": [[1, 2]]}
    with pytest.raises(vectors.EmbedError):
        vectors.embed_pending(configured, db)


def test_cli_embed_stats(configured: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    configure_file(settings_path)
    write(configured, "sources/page.md", "cat")
    prefix = ["--settings", str(settings_path)]
    assert main([*prefix, "index"]) == 0
    assert main([*prefix, "search", "cat"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["note"] == "vectors_unavailable" and result["hits"]
    assert main([*prefix, "embed", "--stats"]) == 0
    assert json.loads(capsys.readouterr().out) == {"embedded": 1, "remaining": 0}
    assert main([*prefix, "embed"]) == 0
    assert capsys.readouterr().out == ""
    assert main([*prefix, "search", "kitten"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["tier"] == "fused" and "note" not in result


@pytest.mark.parametrize("enabled", [False, True])
def test_unchanged_files_do_no_chunk_work(configured: Settings, db: sqlite3.Connection, enabled: bool) -> None:
    settings = configured if enabled else replace(configured, search=replace(configured.search, vectors=None))
    write(settings, "sources/page.md", "# Heading\n" + "cat " * 1000)
    index.refresh(settings, db)
    vectors.embed_pending(settings, db)
    queries: list[str] = []
    db.set_trace_callback(queries.append)
    assert index.refresh(settings, db).unchanged == 1
    db.set_trace_callback(None)
    assert not any(re.search(r"^(SELECT|UPDATE|DELETE).*\b(chunk|fts)\b", query, re.I) for query in queries), queries


def test_ranking_bounds_and_grouping(configured: Settings, db: sqlite3.Connection) -> None:
    for number in range(70):
        write(configured, f"sources/{number:03}.md", "cat " * 12000)
    index.refresh(configured, db)
    assert db.execute("SELECT count(*) FROM chunk").fetchone()[0] > 2000
    config = prepare(configured, db)
    queries: list[str] = []
    text_rows = 0

    def row_factory(cursor: sqlite3.Cursor, values: tuple) -> sqlite3.Row:
        nonlocal text_rows
        if any(column[0] == "text" for column in cursor.description):
            text_rows += 1
        return sqlite3.Row(cursor, values)

    db.row_factory = row_factory
    db.set_trace_callback(queries.append)
    ranked = vectors.rank(config, db, "cat")
    assert len(ranked) == 50 and len({row["doc_key"] for row in ranked}) == 50
    assert text_rows == 50
    assert sum("embedding MATCH" in query for query in queries) == 1
    assert [row["path"] for row in ranked] == [f"sources/{number:03}.md" for number in range(50)]
    assert {row["path"] for row in vectors.rank(config, db, "cat", "sources/069.md")} == {"sources/069.md"}
    assert not vectors.rank(config, db, "cat", "source")
    assert len(vectors.rank(config, db, "cat", "sources")) == 50
    db.set_trace_callback(None)


def test_a_keyword_search_reads_text_only_for_the_documents_it_keeps(
    configured: Settings, db: sqlite3.Connection
) -> None:
    for number in range(70):
        write(configured, f"sources/{number:03}.md", "cat " * 1500)
    index.refresh(configured, db)
    text_rows = 0

    def row_factory(cursor: sqlite3.Cursor, values: tuple) -> sqlite3.Row:
        nonlocal text_rows
        text_rows += any(column[0] == "text" for column in cursor.description)
        return sqlite3.Row(cursor, values)

    db.row_factory = row_factory
    assert len(search(db, "where does the cat nap", k=5).hits) == 5
    assert text_rows == 5


def test_a_model_whose_width_has_no_bit_form_is_refused(
    configured: Settings, db: sqlite3.Connection, endpoint: Endpoint
) -> None:
    write(configured, "sources/cats.md", "cat")
    index.refresh(configured, db)
    endpoint.response = {"embeddings": [[1.0] * 12]}
    with pytest.raises(vectors.EmbedError, match="multiple of 8"):
        vectors.embed_pending(configured, db)
    assert not index.has_vectors(db)


def test_same_document_grouping(configured: Settings, db: sqlite3.Connection) -> None:
    grouped = replace(configured, search=replace(configured.search, same_document=(r"\.part-\d+",)))
    write(grouped, "sources/page.part-1.md", "cat")
    write(grouped, "sources/page.part-2.md", "feline")
    config = prepare(grouped, db)
    assert len(vectors.rank(config, db, "cat")) == 1
    assert len(search(db, "cat", vectors=config).hits) == 1


@pytest.mark.parametrize("embedded", [False, True])
def test_search_never_writes(
    configured: Settings,
    db: sqlite3.Connection,
    settings_path: Path,
    capsys: pytest.CaptureFixture[str],
    embedded: bool,
) -> None:
    write(configured, "sources/page.md", "cat ABC-123")
    index.refresh(configured, db)
    if embedded:
        vectors.embed_pending(configured, db)
    configure_file(settings_path)
    path = configured.state / "index.sqlite"
    before = path.read_bytes()
    for query in ("cat", "kitten", "ABC-123"):
        assert main(["--settings", str(settings_path), "search", query]) == 0
        assert json.loads(capsys.readouterr().out)["tier"] in {"keyword", "fused", "exact"}
    assert path.read_bytes() == before


@pytest.mark.parametrize("state", ["missing", "older", "empty"])
def test_unavailable_vector_index_cli(
    vector_settings: Settings,
    db: sqlite3.Connection,
    settings_path: Path,
    capsys: pytest.CaptureFixture[str],
    state: str,
) -> None:
    write(vector_settings, "sources/page.md", "cat")
    index.refresh(vector_settings, db)
    path = vector_settings.state / "index.sqlite"
    if state == "missing":
        path.unlink()
    elif state == "empty":
        db.close()
        path.write_bytes(b"")
    else:
        with db:
            db.execute("ALTER TABLE chunk DROP COLUMN embedded")
            db.execute("DROP TABLE meta")
            db.execute("PRAGMA user_version = 3")
    configure_file(settings_path)
    before = path.read_bytes() if path.exists() else None
    prefix = ["--settings", str(settings_path)]
    if state == "older":
        assert main([*prefix, "search", "cat"]) == 0
        result = json.loads(capsys.readouterr().out)
        assert result["tier"] == "keyword" and result["note"] == "vectors_unavailable" and result["hits"]
    else:
        assert main([*prefix, "search", "cat"]) == 1
        assert capsys.readouterr().out == "hub example: index_unavailable\n"
    assert main([*prefix, "embed"]) == 1
    assert capsys.readouterr().out == "hub example: index_unavailable\n"
    assert (path.read_bytes() if path.exists() else None) == before
    if state == "older":
        assert main([*prefix, "index"]) == 0
        assert db.execute("PRAGMA user_version").fetchone()[0] == index.SCHEMA_VERSION


def test_http_endpoint(vector_settings: Settings, db: sqlite3.Connection) -> None:
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            assert self.path == "/embed" and payload["truncate"] is True
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps({"embeddings": [direction(text) for text in payload["input"]]}).encode())

        def log_message(self, format: str, *args: object) -> None:
            pass

    try:
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    except PermissionError:
        pytest.skip("sandbox refuses local HTTP server binding")
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        config = vector_settings.search.vectors
        assert config is not None
        configured = replace(
            vector_settings,
            search=replace(
                vector_settings.search, vectors=replace(config, endpoint=f"http://127.0.0.1:{server.server_port}/embed")
            ),
        )
        write(configured, "sources/page.md", "feline")
        config = prepare(configured, db)
        assert search(db, "cat", vectors=config).hits[0].path == "sources/page.md"
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ('endpoint = "{endpoint}"', ""),
        ('model = "test-model"', ""),
        ('query_prompt = "task: search result | query: {q}"', 'query_prompt = "missing"'),
        ('document_prompt = "title: {title} | text: {text}"', 'document_prompt = "{text}"'),
        ('query_prompt = "task: search result | query: {q}"', 'query_prompt = "{{q}}"'),
        ('query_prompt = "task: search result | query: {q}"', 'query_prompt = "{q} {other}"'),
        ('model = "test-model"', 'model = "test-model"\nchunks_per_file = 0'),
        ('model = "test-model"', 'model = "test-model"\nchunks_per_file = true'),
    ],
)
def test_vector_settings_validation(settings_path: Path, old: str, new: str) -> None:
    url = "http://127.0.0.1:9/embed"
    configure_file(settings_path, url)
    configured = load(settings_path).search.vectors
    assert configured is not None and configured.chunks_per_file == 60
    text = settings_path.read_text()
    settings_path.write_text(text.replace(old.replace("{endpoint}", url), new))
    with pytest.raises(SettingsError, match=r"search\.vectors"):
        load(settings_path)
