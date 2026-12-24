from __future__ import annotations

import json
import math
import re
import sqlite3
import struct
from dataclasses import dataclass
from http.client import HTTPException
from time import monotonic
from urllib.request import Request, urlopen

from hubcore.index import SCHEMA_VERSION, _hash, embedding_text, has_vectors, load_vectors
from hubcore.search import _scope, chunk_rows, first_of_each
from hubcore.settings import Settings, Vectors


class EmbedError(Exception):
    pass


# A catch-up larger than one run stops here and continues on the next run. Without a bound the
# job's own limit stops the run and reports a failure while its progress was being saved. The
# bound leaves room under that limit for one last batch at its full request timeout.
EMBED_SECONDS = 1800

# How many chunks the compressed scan hands to the exact ranking: the most one vec0 query returns.
NEAREST = 4096


@dataclass(frozen=True)
class EmbedStats:
    embedded: int = 0
    remaining: int = 0


def _request(config: Vectors, texts: list[str], timeout: int) -> list[bytes]:
    try:
        body = json.dumps({"model": config.model, "input": texts, "truncate": True}).encode("utf-8")
        request = Request(config.endpoint, data=body, headers={"Content-Type": "application/json"})
        with urlopen(request, timeout=timeout) as response:
            values = json.load(response)["embeddings"]
        if not isinstance(values, list) or len(values) != len(texts):
            raise ValueError("invalid embeddings")
        result: list[bytes] = []
        for vector in values:
            if (
                not isinstance(vector, list)
                or not vector
                or any(type(value) not in (int, float) or not math.isfinite(value) for value in vector)
                or not any(vector)
            ):
                raise ValueError("invalid embeddings")
            packed = struct.pack(f"<{len(vector)}f", *vector)
            floats = struct.unpack(f"<{len(vector)}f", packed)
            if not all(math.isfinite(value) for value in floats) or not any(floats):
                raise ValueError("invalid float32 embeddings")
            if result and len(packed) != len(result[0]):
                raise ValueError("inconsistent embedding widths")
            result.append(packed)
        return result
    except (OSError, HTTPException, ValueError, TypeError, KeyError, OverflowError, struct.error) as error:
        raise EmbedError from error


def _fingerprint(config: Vectors) -> str:
    return _hash(json.dumps([config.model, config.document_prompt]))


def _width(db: sqlite3.Connection) -> int | None:
    row = db.execute("SELECT sql FROM sqlite_master WHERE name = 'chunk_bits'").fetchone()
    match = re.search(r"bit\[(\d+)\]", row[0]) if row else None
    return int(match[1]) if match else None


def create_tables(db: sqlite3.Connection, width: int) -> None:
    """The full vectors by chunk id, and one bit a dimension of each for the scan every search makes.

    A scan of the full vectors reads gigabytes on a large hub, and takes many seconds whenever the
    system has dropped the index from memory.
    """
    if width % 8:
        raise EmbedError("the embedding width must be a multiple of 8")
    db.execute("CREATE TABLE vector (id INTEGER PRIMARY KEY, embedding BLOB NOT NULL)")
    db.execute(f"CREATE VIRTUAL TABLE chunk_bits USING vec0(embedding bit[{width}])")


def embed_pending(settings: Settings, db: sqlite3.Connection, budget_seconds: float = EMBED_SECONDS) -> EmbedStats:
    config = settings.search.vectors
    if config is None:
        return EmbedStats()
    if db.execute("PRAGMA user_version").fetchone()[0] != SCHEMA_VERSION:
        raise sqlite3.OperationalError("index layout is unavailable")
    load_vectors(db)
    db.execute("PRAGMA journal_mode=WAL")
    fingerprint = _fingerprint(config)
    with db:
        db.execute("BEGIN IMMEDIATE")
        saved = db.execute("SELECT value FROM meta WHERE key = 'embedding'").fetchone()
        if saved is None or saved[0] != fingerprint:
            db.execute("DROP TABLE IF EXISTS chunk_bits")
            db.execute("DROP TABLE IF EXISTS vector")
            db.execute("UPDATE chunk SET embedded = 0")
            db.execute("INSERT OR REPLACE INTO meta VALUES ('embedding', ?)", (fingerprint,))
    rows = db.execute(
        "SELECT chunk.id, chunk.sha, doc.title, chunk.heading, fts.text FROM chunk "
        "JOIN doc ON doc.path = chunk.path JOIN fts ON fts.rowid = chunk.id "
        "WHERE chunk.embedded = 0 AND chunk.ord < ? ORDER BY chunk.id",
        (config.chunks_per_file,),
    ).fetchall()
    items = sorted(
        [(row, embedding_text(config, row["title"], row["heading"], row["text"])) for row in rows],
        key=lambda item: (len(item[1]), item[0]["id"]),
    )
    embedded = 0
    started = monotonic()
    for start in range(0, len(items), 32):
        if monotonic() - started >= budget_seconds:
            break
        batch = items[start : start + 32]
        values = _request(config, [text for _, text in batch], 600)
        with db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT value FROM meta WHERE key = 'embedding'").fetchone()[0] != fingerprint:
                raise EmbedError
            width = _width(db)
            if width is not None and len(values[0]) != width * 4:
                raise EmbedError
            for (row, _), vector in zip(batch, values, strict=True):
                changed = db.execute(
                    "UPDATE chunk SET embedded = 1 WHERE id = ? AND sha = ? AND embedded = 0",
                    (row["id"], row["sha"]),
                ).rowcount
                if changed:
                    if width is None:
                        width = len(vector) // 4
                        create_tables(db, width)
                    db.execute("INSERT INTO vector VALUES (?, ?)", (row["id"], vector))
                    db.execute(
                        "INSERT INTO chunk_bits(rowid, embedding) VALUES (?, vec_quantize_binary(?))",
                        (row["id"], vector),
                    )
                embedded += changed
    remaining = db.execute(
        "SELECT count(*) FROM chunk WHERE embedded = 0 AND ord < ?", (config.chunks_per_file,)
    ).fetchone()[0]
    return EmbedStats(embedded, remaining)


def rank(
    config: Vectors,
    db: sqlite3.Connection,
    query: str,
    scope: str = "",
    without: str = "",
    earlier: bool = False,
    count: int = 50,
) -> list[sqlite3.Row]:
    load_vectors(db)
    if not has_vectors(db) or db.execute("SELECT 1 FROM vector LIMIT 1").fetchone() is None:
        raise sqlite3.OperationalError("vectors are unavailable")
    # Stored vectors from another model or prompt cannot be compared with this query's vector.
    saved = db.execute("SELECT value FROM meta WHERE key = 'embedding'").fetchone()
    if saved is None or saved[0] != _fingerprint(config):
        raise sqlite3.OperationalError("vectors are unavailable")
    vector = _request(config, [config.query_prompt.format(q=query)], 10)[0]
    width = _width(db)
    if width is None or len(vector) != width * 4:
        raise EmbedError
    condition, values = _scope(scope, without, earlier)
    parameters: list[bytes | str | int] = [vector, NEAREST, *values, vector]
    rows = db.execute(
        "WITH nearest AS MATERIALIZED (SELECT rowid FROM chunk_bits "
        "WHERE embedding MATCH vec_quantize_binary(?) AND k = ? "
        "AND rowid IN (SELECT chunk.id FROM chunk JOIN doc ON doc.path = chunk.path "
        f"WHERE {condition})) "
        "SELECT chunk.id, doc.doc_key FROM nearest JOIN vector ON vector.id = nearest.rowid "
        "JOIN chunk ON chunk.id = vector.id JOIN doc ON doc.path = chunk.path "
        "ORDER BY vec_distance_cosine(vector.embedding, ?), chunk.id",
        parameters,
    ).fetchall()
    return chunk_rows(db, first_of_each(rows, count))
