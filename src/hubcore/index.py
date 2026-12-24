from __future__ import annotations

import hashlib
import re
import sqlite3
from dataclasses import dataclass, replace
from pathlib import Path

from hubcore import documents, queue
from hubcore.layout import header_fields, subjects
from hubcore.records import Record, label, parse
from hubcore.settings import Settings, Vectors


@dataclass(frozen=True)
class RefreshStats:
    added: int = 0
    changed: int = 0
    removed: int = 0
    unchanged: int = 0


@dataclass(frozen=True)
class Chunk:
    line: int
    heading: str
    text: str


def open_db(settings: Settings, *, readonly: bool = True) -> sqlite3.Connection:
    path = settings.state / "index.sqlite"
    if readonly:
        db = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)
    else:
        settings.state.mkdir(parents=True, exist_ok=True)
        # Refresh and embedding may run at once; each waits for the other's transaction.
        db = sqlite3.connect(path, timeout=120)
    db.row_factory = sqlite3.Row
    return db


def header_end(lines: list[str]) -> int:
    if lines and lines[0] == "---":
        for position in range(1, len(lines)):
            if lines[position] == "---":
                return position + 1
    return 0


def _title(path: str, text: str) -> str:
    lines = text.splitlines()
    end = header_end(lines)
    fields = header_fields(text)
    heading = next((line[2:].strip() for line in lines[end:] if line.startswith("# ")), "")
    title = fields.get("title", heading)
    stem = Path(path).stem.replace("-", " ").replace("_", " ")
    parts = [title] if title else []
    if stem.casefold() != title.casefold():
        parts.append(stem)
    for line in lines[1 : end - 1] if end else []:
        if line.startswith(("aliases:", "name:")):
            key, value = line.split(":", 1)
            parts.append(fields.get(key, value.strip()))
    return " ".join(parts)


def chunks(text: str) -> list[Chunk]:
    lines = text.splitlines()
    end = header_end(lines)
    result: list[Chunk] = []
    current: list[str] = []
    size, start = 0, 1
    heading, current_heading = "", ""
    for number, line in enumerate(lines[end:], 1):
        match = re.match(r"^#{1,6}\s+(.+)", line)
        pieces = [line[pos : pos + 1600] for pos in range(0, len(line), 1600)] if len(line) > 2000 else [line]
        for piece in pieces:
            if current and (
                (match and size >= 400) or (not piece.strip() and size >= 1400) or size + len(piece) + 1 > 2000
            ):
                result.append(Chunk(start, current_heading, "\n".join(current)))
                current, size = [], 0
            if match:
                heading = match.group(1).strip()
            if not current:
                start, current_heading = number, heading
            current.append(piece)
            size += len(piece) + 1
    if current or not result:
        result.append(Chunk(start, current_heading, "\n".join(current)))
    return result


def record_chunks(text: str, subject: str) -> list[tuple[Chunk, Record | None]]:
    """One chunk a line of a record file, with the record it holds, so search can return a record."""
    result: list[tuple[Chunk, Record | None]] = []
    for number, line in enumerate(text.splitlines(), 1):
        if line.strip():
            result.append((Chunk(number, "", line), parse(line, subject)))
    return result or [(Chunk(1, "", ""), None)]


def embedding_text(config: Vectors, title: str, heading: str, text: str) -> str:
    return config.document_prompt.format(title=title + (" | " + heading if heading else ""), text=text)


SCHEMA_VERSION = 4


def has_vectors(db: sqlite3.Connection) -> bool:
    return db.execute("SELECT 1 FROM sqlite_master WHERE name = 'chunk_bits'").fetchone() is not None


def load_vectors(db: sqlite3.Connection) -> None:
    try:
        import sqlite_vec

        db.enable_load_extension(True)
        try:
            sqlite_vec.load(db)
        finally:
            db.enable_load_extension(False)
    except (ImportError, OSError, AttributeError, sqlite3.Error) as error:
        raise sqlite3.OperationalError("vector extension is unavailable") from error


def _schema(db: sqlite3.Connection) -> None:
    # The index can always be rebuilt from the folder, so an older layout is dropped, not migrated.
    if db.execute("PRAGMA user_version").fetchone()[0] != SCHEMA_VERSION:
        for table in (
            "chunk_bits",
            "vector",
            "chunk_vec",
            "doc",
            "chunk",
            "fts",
            "tri",
            "link",
            "vec",
            "meta",
            "record",
        ):
            db.execute(f"DROP TABLE IF EXISTS {table}")
        db.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
    for sql in (
        "CREATE TABLE IF NOT EXISTS doc "
        "(path TEXT PRIMARY KEY, sha TEXT, title TEXT, kind TEXT, doc_key TEXT, stem TEXT, uid TEXT)",
        "CREATE TABLE IF NOT EXISTS chunk "
        "(id INTEGER PRIMARY KEY AUTOINCREMENT, path TEXT, ord INTEGER, line INTEGER, heading TEXT, sha TEXT, "
        "embedded INTEGER NOT NULL DEFAULT 0)",
        "CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT)",
        "CREATE VIRTUAL TABLE IF NOT EXISTS fts USING fts5(title, text, tokenize='porter unicode61')",
        "CREATE VIRTUAL TABLE IF NOT EXISTS tri USING fts5(path UNINDEXED, text, tokenize='trigram')",
        "CREATE TABLE IF NOT EXISTS link (src TEXT, target TEXT)",
        # One row a record line: its day and the file its source was read from, for search by place.
        "CREATE TABLE IF NOT EXISTS record "
        "(chunk_id INTEGER PRIMARY KEY, day TEXT, label TEXT, statement TEXT, subject TEXT, source TEXT)",
        "CREATE INDEX IF NOT EXISTS chunk_path ON chunk(path)",
        "CREATE INDEX IF NOT EXISTS link_target ON link(target)",
        "CREATE INDEX IF NOT EXISTS link_src ON link(src)",
        "CREATE INDEX IF NOT EXISTS doc_stem ON doc(stem)",
        "CREATE INDEX IF NOT EXISTS doc_uid ON doc(uid)",
    ):
        db.execute(sql)
    # `place` is the page a file belongs to: the page a dated note was written on, or the document
    # page a version's or a share's text belongs to. A search inside that page's folder still finds
    # it. Added in place: dropping the tables for one column would cost a full embedding of the folder.
    columns = {row[1] for row in db.execute("PRAGMA table_info(doc)")}
    if "place" not in columns:
        db.execute("ALTER TABLE doc ADD COLUMN place TEXT")
    # Set on every file of a document page with a sensitive occurrence, null on any other file.
    if "sensitive" not in columns:
        db.execute("ALTER TABLE doc ADD COLUMN sensitive INTEGER")


def _remove(db: sqlite3.Connection, path: str, vectors: bool) -> None:
    if vectors:
        db.execute("DELETE FROM chunk_bits WHERE rowid IN (SELECT id FROM chunk WHERE path = ?)", (path,))
        db.execute("DELETE FROM vector WHERE id IN (SELECT id FROM chunk WHERE path = ?)", (path,))
    db.execute("DELETE FROM fts WHERE rowid IN (SELECT id FROM chunk WHERE path = ?)", (path,))
    db.execute("DELETE FROM record WHERE chunk_id IN (SELECT id FROM chunk WHERE path = ?)", (path,))
    db.execute("DELETE FROM chunk WHERE path = ?", (path,))
    # The whole-file row shares the document's rowid; a delete by path would scan every file's text.
    db.execute("DELETE FROM tri WHERE rowid = (SELECT rowid FROM doc WHERE path = ?)", (path,))
    db.execute("DELETE FROM link WHERE src = ?", (path,))
    db.execute("DELETE FROM doc WHERE path = ?", (path,))


def _hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _files(settings: Settings) -> dict[str, str]:
    found: dict[str, str] = {}
    for folder in settings.search.folders:
        base = settings.root / folder.path
        if not base.resolve().is_relative_to(settings.root):
            raise ValueError("search.folders.path: must stay under hub.root")
        for path in sorted(base.rglob("*")):
            if path.suffix.lower() not in {".md", ".txt"} or not path.is_file():
                continue
            if path.resolve().is_relative_to(settings.root):
                found.setdefault(path.relative_to(settings.root).as_posix(), folder.kind)
    return found


@dataclass(frozen=True)
class Placed:
    """How a file of a document is indexed: under its page, so the document is one hit."""

    kind: str
    page: str
    title: str
    sensitive: bool = False


def _documents(settings: Settings, files: dict[str, str]) -> dict[str, Placed]:
    """Each document page and the text files of its versions, when the documents folder is searched."""
    prefix = Path(settings.layout.documents).as_posix().rstrip("/") + "/"
    if not any(path.startswith(prefix) for path in files):
        return {}
    placed: dict[str, Placed] = {}
    for document in documents.scan(settings).values():
        page = document.path.relative_to(settings.root).as_posix()
        # Decided for the whole page, so no cut of a long line can separate words from their marker.
        sensitive = any(occurrence.sensitive for occurrence in document.occurrences)
        placed[page] = Placed("document", page, document.title, sensitive)
        # The latest version first, so a file two versions share is indexed as the latest.
        ordered = sorted(document.versions, key=lambda version: version.sha != document.latest)
        for version in ordered:
            kind = "document" if version.sha == document.latest else "earlier"
            try:
                found = documents.version_files(settings, document, version.sha, "text")
            except (ValueError, OSError):
                continue
            _place(settings, placed, found, Placed(kind, page, document.title, sensitive))
        # Each share keeps its own copy of the text; filed under the page, a repost is no second hit.
        for occurrence in document.occurrences:
            if not occurrence.extract:
                continue
            kind = "document" if document.latest.startswith(occurrence.version) else "earlier"
            try:
                found = documents.extract_files(settings, occurrence.extract)
            except (ValueError, OSError):
                continue
            _place(settings, placed, found, Placed(kind, page, document.title, sensitive))
    return placed


def _place(settings: Settings, placed: dict[str, Placed], found: list[Path], place: Placed) -> None:
    for path in found:
        relative = path.relative_to(settings.root).as_posix()
        if path.is_file() and relative not in placed:
            placed[relative] = place
        elif relative in placed and place.sensitive:
            # A file two pages name keeps the first page, and is sensitive if either page is.
            placed[relative] = replace(placed[relative], sensitive=True)


def refresh(settings: Settings, db: sqlite3.Connection) -> RefreshStats:
    if not settings.root.exists():
        raise FileNotFoundError("hub.root: directory is missing")
    # WAL lets searches read the last committed index during a refresh.
    db.execute("PRAGMA journal_mode=WAL")
    counts = dict.fromkeys(("added", "changed", "removed", "unchanged"), 0)
    with db:
        db.execute("BEGIN IMMEDIATE")
        vector_table = has_vectors(db)
        if vector_table:
            load_vectors(db)
        _schema(db)
        vector_table = has_vectors(db)
        known = {row["path"]: row for row in db.execute("SELECT * FROM doc")}
        files = _files(settings)
        placed = _documents(settings, files)
        # A file in the documents folder that is not a readable page is left out, so one bad page
        # cannot stop the refresh every search depends on.
        pages = Path(settings.layout.documents).as_posix().rstrip("/") + "/"
        files = {path: kind for path, kind in files.items() if not path.startswith(pages) or path in placed}
        files |= {path: place.kind for path, place in placed.items()}
        known_subjects = subjects(settings)
        records_prefix = Path(settings.layout.records).as_posix() + "/"
        record_pattern = re.compile(re.escape(records_prefix) + r"([^/]+)/(\d{4})/(\d{2}-\d{2})\.md")
        for path, kind in files.items():
            # A version's file is any sharer's upload; one that does not decode must not stop the refresh.
            errors = "replace" if path in placed else "strict"
            text = (settings.root / path).read_text(encoding="utf-8", errors=errors)
            sha, key = _hash(text), path
            title = _title(path, text)
            match = record_pattern.fullmatch(path)
            if match and (subject := known_subjects.get(match[1])):
                title = f"{subject.title} records {match[2]}-{match[3]}"
            for pattern in settings.search.same_document:
                key = re.sub(pattern, "", key)
            header = header_fields(text)
            # Any other file of the records folder is a dated note, which belongs to the page it names.
            place = header.get("page", path) if path.startswith(records_prefix) and not match else None
            if path in placed:
                title, key, place = placed[path].title, placed[path].page, placed[path].page
            sensitive = (1 if placed[path].sensitive else 0) if path in placed else None
            old = known.get(path)
            if old is not None and old["sha"] == sha and old["title"] == title:
                counts["unchanged"] += 1
                # A new version demotes the old latest, whose own file did not change.
                if (old["kind"], old["doc_key"], old["place"], old["sensitive"]) != (kind, key, place, sensitive):
                    db.execute(
                        "UPDATE doc SET kind = ?, doc_key = ?, place = ?, sensitive = ? WHERE path = ?",
                        (kind, key, place, sensitive, path),
                    )
                continue
            counts["added" if old is None else "changed"] += 1
            if old is not None:
                _remove(db, path, vector_table)
            added = db.execute(
                "INSERT INTO doc (path, sha, title, kind, doc_key, stem, uid, place, sensitive) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    path,
                    sha,
                    title,
                    kind,
                    key,
                    Path(path).stem.lower(),
                    header.get("uid", "").lower() or None,
                    place,
                    sensitive,
                ),
            )
            db.execute("INSERT INTO tri(rowid, path, text) VALUES (?, ?, ?)", (added.lastrowid, path, text))
            pieces = record_chunks(text, match[1]) if match else [(chunk, None) for chunk in chunks(text)]
            for order, (chunk, record) in enumerate(pieces):
                cursor = db.execute(
                    "INSERT INTO chunk(path, ord, line, heading, sha) VALUES (?, ?, ?, ?, ?)",
                    (path, order, chunk.line, chunk.heading, _hash(chunk.text)),
                )
                db.execute(
                    "INSERT INTO fts(rowid, title, text) VALUES (?, ?, ?)",
                    (cursor.lastrowid, title + " " + chunk.heading, chunk.text),
                )
                if record is not None:
                    filed_under = known_subjects.get(record.subject)
                    db.execute(
                        "INSERT INTO record VALUES (?, ?, ?, ?, ?, ?)",
                        (
                            cursor.lastrowid,
                            record.day.isoformat(),
                            label(record),
                            record.statement,
                            filed_under.title if filed_under else "",
                            queue.cited_path(settings, f"{record.source_id}@{record.version}"),
                        ),
                    )
            for target in re.findall(r"\[\[([^\]|]+)(?:\|[^\]]*)?\]\]", text):
                target = target.strip().rsplit("/", 1)[-1].lower()
                if target.endswith((".md", ".txt")):
                    target = target.rsplit(".", 1)[0]
                db.execute("INSERT INTO link VALUES (?, ?)", (path, target))
        for path in known.keys() - files.keys():
            _remove(db, path, vector_table)
            counts["removed"] += 1
        _repair_sources(settings, db)
    return RefreshStats(**counts)


def _repair_sources(settings: Settings, db: sqlite3.Connection) -> None:
    """Give a record indexed before the queue knew its source that source's file.

    Records are indexed once per file change, so a queue rebuilt or filled in later reaches them here.
    """
    # Asked of the record table alone first, so a refresh with nothing to repair reads no text.
    if db.execute("SELECT 1 FROM record WHERE source = '' LIMIT 1").fetchone() is None:
        return
    rows = db.execute(
        "SELECT record.chunk_id, chunk.path, fts.text FROM record JOIN chunk ON chunk.id = record.chunk_id "
        "JOIN fts ON fts.rowid = record.chunk_id WHERE record.source = ''"
    ).fetchall()
    found: dict[str, str] = {}
    for chunk_id, path, text in rows:
        record = parse(text, Path(path).parts[-3]) if path.count("/") >= 3 else None
        if record is None:
            continue
        citation = f"{record.source_id}@{record.version}"
        if citation not in found:
            found[citation] = queue.cited_path(settings, citation)
        if found[citation]:
            db.execute("UPDATE record SET source = ? WHERE chunk_id = ?", (found[citation], chunk_id))
