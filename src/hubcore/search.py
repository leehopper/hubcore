from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass, field
from datetime import date

from hubcore.index import header_end
from hubcore.settings import Ranking, Vectors

STOP_WORDS = frozenset(
    [
        "a",
        "about",
        "above",
        "after",
        "again",
        "against",
        "all",
        "am",
        "an",
        "and",
        "any",
        "are",
        "as",
        "at",
        "be",
        "because",
        "been",
        "before",
        "being",
        "below",
        "between",
        "both",
        "but",
        "by",
        "can",
        "could",
        "did",
        "do",
        "does",
        "doing",
        "down",
        "during",
        "each",
        "few",
        "for",
        "from",
        "further",
        "had",
        "has",
        "have",
        "having",
        "he",
        "her",
        "here",
        "hers",
        "herself",
        "him",
        "himself",
        "his",
        "how",
        "i",
        "if",
        "in",
        "into",
        "is",
        "it",
        "its",
        "itself",
        "just",
        "me",
        "more",
        "most",
        "my",
        "myself",
        "no",
        "nor",
        "not",
        "now",
        "of",
        "off",
        "on",
        "once",
        "only",
        "or",
        "other",
        "our",
        "ours",
        "ourselves",
        "out",
        "over",
        "own",
        "same",
        "she",
        "should",
        "so",
        "some",
        "such",
        "than",
        "that",
        "the",
        "their",
        "theirs",
        "them",
        "themselves",
        "then",
        "there",
        "these",
        "they",
        "this",
        "those",
        "through",
        "to",
        "too",
        "under",
        "until",
        "up",
        "very",
        "was",
        "we",
        "were",
        "what",
        "when",
        "where",
        "which",
        "while",
        "who",
        "whom",
        "why",
        "will",
        "with",
        "would",
        "you",
        "your",
        "yours",
        "yourself",
        "yourselves",
    ]
)


@dataclass(frozen=True)
class Hit:
    path: str
    line: int
    title: str
    kind: str
    excerpt: str
    # The page of the document this file is a version of, or empty.
    document: str = ""
    # The document was shared somewhere sensitive, so words on its page may need that handling. Set
    # for every file of the page, whatever the excerpt shows.
    sensitive: bool = False


DOCUMENT_KINDS = ("document", "earlier")


def _hit(row: sqlite3.Row, line: int, excerpt: str) -> Hit:
    is_document = row["kind"] in DOCUMENT_KINDS
    document = row["place"] if is_document and row["place"] else ""
    # An index from before the column has none until its next refresh.
    sensitive = is_document and "sensitive" in row.keys() and bool(row["sensitive"])  # noqa: SIM118  # a Row's `in` tests values, not column names
    return Hit(row["path"], line, row["title"], row["kind"], excerpt, document, sensitive)


@dataclass(frozen=True)
class RecordHit:
    path: str
    line: int
    subject: str
    day: str
    label: str
    statement: str
    source: str


@dataclass(frozen=True)
class SearchResult:
    tier: str
    hits: tuple[Hit, ...] = ()
    note: str = ""
    exact_missing: bool = False
    records: tuple[RecordHit, ...] = ()


def _code_shaped(query: str) -> bool:
    if len(query) >= 2 and query.startswith('"') and query.endswith('"'):
        return True
    tokens = query.split()
    return len(tokens) <= 3 and any(
        re.search(r"\d", token) or re.fullmatch(r"[A-Z][A-Z0-9_]{2,}", token) or re.search(r"\w[-_./]\w", token)
        for token in tokens
    )


def _quote(text: str) -> str:
    return '"' + text.replace('"', '""') + '"'


def _expressions(query: str) -> list[str]:
    tokens = [token.lower() for token in re.findall(r"[^\W_]+", query)]
    if not tokens:
        return []
    content = [token for token in tokens if token not in STOP_WORDS] or tokens
    any_term = " OR ".join(_quote(token) for token in content)
    if "|" in query:
        phrases = [_quote(part.strip()) for part in query.split("|") if part.strip()]
        return [" OR ".join(phrases), any_term]
    if 2 <= len(tokens) <= 8:
        return [_quote(" ".join(tokens)) + " OR " + any_term]
    return [any_term]


def _scope(scope: str, without: str = "", earlier: bool = False) -> tuple[str, list[str]]:
    """The SQL condition that keeps a search inside a folder or one file, and its parameters.

    A dated note counts as part of the page it was written on, and a version's text as part of its
    document's page, so a search of that page or its folder finds them. `without` names the records
    folder, whose record files are left out unless the scope is inside it; its notes are documents
    and stay. Earlier versions of documents are left out unless `earlier` is set.
    """
    conditions: list[str] = [] if earlier else ["doc.kind IS NOT 'earlier'"]
    values: list[str] = []
    if scope.lower().endswith((".md", ".txt")):
        conditions.append("(doc.path = ? OR doc.place = ?)")
        values += [scope, scope]
    elif scope:
        prefix = scope.rstrip("/") + "/"
        conditions.append("(substr(doc.path, 1, length(?)) = ? OR substr(doc.place, 1, length(?)) = ?)")
        values += [prefix, prefix, prefix, prefix]
    if without and not _inside(scope, without):
        prefix = without.rstrip("/") + "/"
        conditions.append("(substr(doc.path, 1, length(?)) != ? OR doc.place IS NOT NULL)")
        values += [prefix, prefix]
    return " AND ".join(conditions) or "1", values


def _inside(scope: str, folder: str) -> bool:
    place, folder = scope.strip("/"), folder.strip("/")
    return bool(place) and (place == folder or place.startswith(folder + "/"))


def _rows(
    db: sqlite3.Connection,
    expression: str,
    scope: str,
    *,
    exact: bool,
    limit: int,
    without: str = "",
    earlier: bool = False,
) -> list[sqlite3.Row]:
    condition, values = _scope(scope, without, earlier)
    parameters: list[str | int] = [expression, *values]
    if exact:
        sql = (
            "SELECT doc.*, 1 AS line, tri.text FROM tri JOIN doc ON doc.path = tri.path "
            f"WHERE tri MATCH ? AND {condition} ORDER BY bm25(tri), doc.path"
        )
    else:
        sql = (
            "SELECT chunk.id, doc.doc_key FROM fts JOIN chunk ON chunk.id = fts.rowid "
            "JOIN doc ON doc.path = chunk.path "
            f"WHERE fts MATCH ? AND {condition} ORDER BY bm25(fts, 4.0, 1.0), doc.path, chunk.ord LIMIT ?"
        )
        parameters.append(limit)
    return db.execute(sql, parameters).fetchall()


def chunk_rows(db: sqlite3.Connection, ids: list[int]) -> list[sqlite3.Row]:
    """The chunks with these ids, in this order, each with its document's row and its text."""
    placeholders = ",".join("?" for _ in ids)
    found = {
        row["id"]: row
        for row in db.execute(
            "SELECT chunk.id, chunk.line, doc.*, fts.text FROM chunk "
            "JOIN doc ON doc.path = chunk.path JOIN fts ON fts.rowid = chunk.id "
            f"WHERE chunk.id IN ({placeholders})",
            ids,
        )
    }
    # A refresh may replace a chunk between the two reads; such a chunk is skipped.
    return [found[chunk_id] for chunk_id in ids if chunk_id in found]


def first_of_each(rows: list[sqlite3.Row], limit: int) -> list[int]:
    """The best chunk of each document, best first, from rows of chunk id and document key."""
    first: dict[str, int] = {}
    for row in rows:
        first.setdefault(row["doc_key"], row["id"])
        if len(first) == limit:
            break
    return list(first.values())


def _short_rows(
    db: sqlite3.Connection, needle: str, scope: str, limit: int, without: str = "", earlier: bool = False
) -> list[sqlite3.Row]:
    # A trigram index cannot match two characters, so a two-character code is found by scanning the scope.
    condition, values = _scope(scope, without, earlier)
    sql = (
        "SELECT doc.*, 1 AS line, tri.text FROM tri JOIN doc ON doc.path = tri.path "
        f"WHERE instr(lower(tri.text), ?) > 0 AND {condition} ORDER BY doc.path LIMIT ?"
    )
    return db.execute(sql, [needle.lower(), *values, limit]).fetchall()


def _excerpt(text: str, needle: str = "") -> str:
    if needle:
        position = text.lower().find(needle.lower())
        text = text[max(0, position - 80) :]
    return " ".join(text.split())[:240]


def search(
    db: sqlite3.Connection,
    query: str,
    scope: str = "",
    k: int = 10,
    vectors: Vectors | None = None,
    without: str = "",
    earlier: bool = False,
    order: Order | None = None,
) -> SearchResult:
    """Matching files, one hit per document. Earlier versions of documents only when `earlier` is set."""
    query = query.strip()
    if not _code_shaped(query):
        return _search(db, query, scope, k, vectors, exact=False, without=without, earlier=earlier, order=order)
    result = _search(db, query, scope, k, vectors, exact=True, without=without, earlier=earlier)
    quoted = len(query) >= 2 and query.startswith('"') and query.endswith('"')
    if result.hits or quoted or k < 1:
        return result
    # No file holds the string. A short code-like search is often a topic, so the nearest pages follow, marked.
    near = _search(db, query, scope, k, vectors, exact=False, without=without, earlier=earlier, order=order)
    # One character is never looked up exactly, so nothing is known about which files hold it.
    return SearchResult(near.tier, near.hits, near.note, exact_missing=len(query) > 1)


@dataclass(frozen=True)
class Order:
    """How a search reorders its fused candidates, and the hub day it measures days from."""

    ranking: Ranking = field(default_factory=Ranking)
    as_of: date | None = None

    @property
    def active(self) -> bool:
        return self.as_of is not None and self.ranking.recency_half_life > 0


def _search(
    db: sqlite3.Connection,
    query: str,
    scope: str,
    k: int,
    vectors: Vectors | None,
    *,
    exact: bool,
    without: str = "",
    earlier: bool = False,
    order: Order | None = None,
) -> SearchResult:
    tier = "exact" if exact else "keyword"
    if k < 1:
        return SearchResult(tier)
    needle = query[1:-1] if query.startswith('"') and query.endswith('"') else query
    if exact and len(needle) < 2:
        return SearchResult(tier)
    reordered = order is not None and order.active and not exact
    pool = order.ranking.candidates if order is not None and reordered else 50
    limit = pool if (vectors is not None or reordered) and not exact else k
    rows: list[sqlite3.Row] = (
        _short_rows(db, needle, scope, k * 40, without, earlier) if exact and len(needle) == 2 else []
    )
    for expression in (
        [] if rows or (exact and len(needle) == 2) else [_quote(needle)] if exact else _expressions(query)
    ):
        rows = _rows(db, expression, scope, exact=exact, limit=limit * 40, without=without, earlier=earlier)
        if rows:
            break
    if not exact:
        # Text is read only for the chunks kept: a broad question matches thousands.
        rows = chunk_rows(db, first_of_each(rows, limit))
    hits: list[Hit] = []
    seen: set[str] = set()
    keys: list[str] = []
    for row in rows:
        if row["doc_key"] in seen or (exact and needle.lower() not in row["text"].lower()):
            continue
        seen.add(row["doc_key"])
        keys.append(row["doc_key"])
        line = row["line"]
        if exact:
            lines = row["text"].splitlines()
            end = header_end(lines)
            text = row["text"].lower()
            number = text[: text.find(needle.lower())].count("\n") + 1
            line = number - end if number > end else len(lines) - end + number
        hits.append(_hit(row, line, _excerpt(row["text"], needle if exact else "")))
        if len(hits) == limit:
            break
    if exact:
        return SearchResult(tier, tuple(hits))
    scores = {key: 1 / (60 + rank) for rank, key in enumerate(keys, 1)}
    candidates = dict(zip(keys, hits, strict=True))
    if vectors is not None:
        from hubcore.vectors import EmbedError, rank

        try:
            vector_rows = rank(vectors, db, query, scope, without, earlier, pool)
        except (EmbedError, sqlite3.Error) as error:
            fallback = _search(db, query, scope, k, None, exact=False, without=without, earlier=earlier, order=order)
            note = "vectors_unavailable" if isinstance(error, sqlite3.Error) else "embedder_unavailable"
            return SearchResult(fallback.tier, fallback.hits, note)
        for position, row in enumerate(vector_rows, 1):
            key = row["doc_key"]
            scores[key] = scores.get(key, 0) + 1 / (60 + position)
            candidates.setdefault(key, _hit(row, row["line"], _excerpt(row["text"])))
        tier = "fused"
    ranked = sorted(scores, key=lambda key: (-scores[key], candidates[key].path))
    if reordered and order is not None and order.as_of is not None:
        from hubcore.ranking import recency

        weights = {key: recency(candidates[key].path, order.ranking, order.as_of) for key in ranked}
        ranked = sorted(ranked, key=lambda key: (-scores[key] * weights[key], candidates[key].path))
    return SearchResult(tier, tuple(candidates[key] for key in ranked[:k]))


def record_hits(
    db: sqlite3.Connection, query: str, scope: str, sources: str, records: str, limit: int
) -> tuple[RecordHit, ...]:
    """The records that match a query, each one line, for a search made anywhere but the record files.

    A record belongs to the place its source was read from: a search inside the sources folder
    returns only records that cite a source under that place. Any other scope takes every record.
    Matches on the same words come newest first. One source gives two before any other source
    is passed over.
    """
    query = query.strip()
    needle = query[1:-1] if len(query) >= 2 and query.startswith('"') and query.endswith('"') else query
    if limit < 1 or not needle or _inside(scope, records):
        return ()
    place = scope.strip("/")
    condition, values = "1", []
    if _inside(scope, sources):
        if place.lower().endswith((".md", ".txt")):
            condition, values = "record.source = ?", [place]
        elif place != sources.strip("/"):
            condition, values = "substr(record.source, 1, length(?)) = ?", [place + "/", place + "/"]
    base = (
        "SELECT doc.path, chunk.line, record.* FROM record "
        "JOIN chunk ON chunk.id = record.chunk_id JOIN doc ON doc.path = chunk.path "
        "JOIN fts ON fts.rowid = record.chunk_id "
    )
    wanted = limit * 8
    rows: list[sqlite3.Row] = []
    if _code_shaped(query):
        if len(needle) >= 2:
            rows = db.execute(
                base + f"WHERE instr(lower(fts.text), ?) > 0 AND {condition} "
                "ORDER BY record.day DESC, chunk.id LIMIT ?",
                [needle.lower(), *values, wanted],
            ).fetchall()
    else:
        for expression in _expressions(query):
            rows = db.execute(
                base + f"WHERE fts MATCH ? AND {condition} "
                "ORDER BY round(bm25(fts, 4.0, 1.0)), record.day DESC, chunk.id LIMIT ?",
                [expression, *values, wanted],
            ).fetchall()
            if rows:
                break
    # Two a source first, so a long meeting cannot crowd out the rest; places left over are then
    # filled in order, so a search of one source still lists everything that matched.
    shown: dict[str, int] = {}
    first: list[sqlite3.Row] = []
    rest: list[sqlite3.Row] = []
    for row in rows:
        origin = row["source"] or row["path"]
        shown[origin] = shown.get(origin, 0) + 1
        (first if shown[origin] <= 2 else rest).append(row)
    return tuple(
        RecordHit(
            row["path"], row["line"], row["subject"], row["day"], row["label"], row["statement"], row["source"] or ""
        )
        for row in (first + rest)[:limit]
    )
