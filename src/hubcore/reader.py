from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Callable, Mapping
from contextlib import closing, nullcontext, suppress
from dataclasses import dataclass, replace
from datetime import date, datetime
from functools import cached_property
from pathlib import Path

from hubcore import documents, people, queue, retirement, search, versions
from hubcore.index import header_end
from hubcore.layout import Subject, filing_refusal, header_fields, source_folders, subjects, topic_key
from hubcore.page_window import bounded_lines
from hubcore.records import Record, label, normalize_quote, parse, read_records, record_path
from hubcore.settings import Settings


@dataclass(frozen=True)
class Resolved:
    code: str
    paths: tuple[str, ...] = ()


@dataclass(frozen=True)
class RecordLine:
    day: str
    label: str
    statement: str
    source: str
    path: str


@dataclass(frozen=True)
class NoteLine:
    day: str
    title: str
    path: str


@dataclass(frozen=True)
class DocumentLine:
    """One document of a subject: its latest version's label and first-share day, and where it was shared.

    `link` is the newest link any share of the latest version carries, empty when none does.
    `sensitive` marks a document shared somewhere sensitive, as a search hit does.
    """

    title: str
    description: str
    label: str
    first_shared: str
    link: str
    path: str
    sensitive: bool = False


@dataclass(frozen=True)
class Latest:
    """What stands before a page: its subject's newest records and documents, and its own newest dated notes.

    `days` counts the records of each recent day. `note_count` is every note the page has, of which
    `notes` are the newest. `documents_left` counts the subject's documents the cap left out.
    `folded_days` names the other subject IDs holding records on listed days: folded subjects, and the
    roots whose files hold the subject's taken topics.
    """

    subject: str = ""
    title: str = ""
    records: tuple[RecordLine, ...] = ()
    days: tuple[tuple[str, int], ...] = ()
    notes: tuple[NoteLine, ...] = ()
    note_count: int = 0
    documents: tuple[DocumentLine, ...] = ()
    documents_left: int = 0
    folded_days: tuple[tuple[str, tuple[str, ...]], ...] = ()
    mentions: tuple[search.RecordHit, ...] = ()


@dataclass(frozen=True)
class SubjectLink:
    title: str
    path: str


@dataclass(frozen=True)
class RetiredPage:
    day: str
    notes: tuple[NoteLine, ...]
    sources: tuple[str, ...]
    subjects: tuple[SubjectLink, ...]


@dataclass(frozen=True)
class ReadResult:
    code: str
    path: str = ""
    candidates: tuple[str, ...] = ()
    text: str = ""
    total_lines: int = 0
    more: bool = False
    next_offset: int = 0
    latest: Latest = Latest()
    # Set when a document version was read: its hash, and for a source that is not text its size.
    version: str = ""
    size: int = 0
    retired: RetiredPage | None = None


@dataclass(frozen=True)
class Related:
    code: str
    path: str = ""
    candidates: tuple[str, ...] = ()
    outgoing: tuple[str, ...] = ()
    incoming: tuple[str, ...] = ()


def _safe(settings: Settings, relative: str) -> bool:
    try:
        path = Path(relative)
        return not path.is_absolute() and (settings.root / path).resolve().is_relative_to(settings.root)
    except (OSError, RuntimeError, ValueError):
        return False


def _resolved(paths: list[str]) -> Resolved:
    candidates = tuple(sorted(set(paths)))
    return Resolved("missing" if not candidates else "found" if len(candidates) == 1 else "ambiguous", candidates)


def link_target(name: str) -> str:
    name = name.strip()
    if name.startswith("[[") and name.endswith("]]"):
        return name[2:-2].split("|", 1)[0].strip()
    return name


def page_stem(name: str) -> str:
    leaf = name.rsplit("/", 1)[-1]
    return (leaf.rsplit(".", 1)[0] or leaf) if leaf.lower().endswith(retirement.PAGE_SUFFIXES) else leaf


def archive_parent(pattern: re.Pattern[str] | None, stem: str) -> str:
    match = pattern.fullmatch(stem) if pattern else None
    return (match[1] or "") if match else ""


def resolve(settings: Settings, db: sqlite3.Connection, name: str) -> Resolved:
    return Resolver(settings, db).resolve(name)


class Resolver:
    """Resolve many addresses against one view of the hub and its historical pages."""

    def __init__(
        self,
        settings: Settings,
        db: sqlite3.Connection,
        *,
        known: Mapping[str, Subject] | None = None,
        archives: Callable[[], Mapping[str, retirement.ArchivedSubject]] | None = None,
        queue_db: sqlite3.Connection | None = None,
    ) -> None:
        self.settings = settings
        self.db = db
        self.queue_db = queue_db
        self.known = known
        self.archives = archives
        self._results: dict[str, Resolved] = {}
        self._moves: dict[str, str] = {}

    @cached_property
    def _archived(self) -> Mapping[str, retirement.ArchivedSubject]:
        return self.archives() if self.archives is not None else retirement.archived_subjects(self.settings)

    @cached_property
    def _tree(self) -> str:
        return retirement.tree_commit(self.settings)

    @cached_property
    def _subjects(self) -> Mapping[str, Subject]:
        return subjects(self.settings) if self.known is None else self.known

    def moved_subject(self, path: str) -> str:
        if path not in self._moves:
            self._moves[path] = _moved_subject(self.settings, self._tree, path, self._subjects)
        return self._moves[path]

    def resolve(self, name: str) -> Resolved:
        settings = self.settings
        given = name.strip()
        name = link_target(given)
        if not name or not _safe(settings, name):
            return Resolved("missing")
        if given != name:
            name = name.split("#", 1)[0]
        if settings.reader.retired_tree:
            address, heading, _ = name.partition("#")
            if heading and archive_parent(settings.reader.archive_pattern, page_stem(address)):
                name = address
            name = retirement.relative_path(name)
        if not name:
            return Resolved("missing")
        if name not in self._results:
            self._results[name] = self._resolve_address(name)
        return self._results[name]

    def _resolve_address(self, name: str) -> Resolved:
        settings, db = self.settings, self.db
        if settings.open and name == settings.open.page and (settings.root / name).is_file():
            return Resolved("found", (name,))
        exact = [
            path
            for (path,) in db.execute("SELECT path FROM doc WHERE path = ?", (name,))
            if retirement.file_exists(settings, path)
        ]
        if exact:
            return _resolved(exact)
        # A record cites its source as `source-id@version`; the queue knows which file that is.
        cited = queue.cited_path(settings, name, db=self.queue_db)
        if cited and _safe(settings, cited):
            return Resolved("found", (cited,))
        stem = page_stem(name if settings.reader.retired_tree else Path(name).name)
        paths = _stem_paths(settings, db, stem)
        exact = [path for path in paths if path.casefold() == name.casefold()]
        if exact:
            return _resolved(exact)
        uid = name.upper()
        if re.fullmatch(r"[0-9A-HJKMNP-TV-Z]{26}", uid):
            matches = [
                row[0]
                for row in db.execute("SELECT path FROM doc WHERE uid = ?", (uid.lower(),))
                if _safe(settings, row[0]) and retirement.file_exists(settings, row[0])
            ]
            if matches:
                return _resolved(matches)
        if archived := _archived_match(settings, name, stem, self._archived):
            if not paths or "/" in name or archived.uid == uid:
                return Resolved("retired", (archived.path,))
            return _resolved([*paths, archived.path])
        if settings.reader.retired_tree:
            return _with_retired(settings, db, name, stem, paths, self._tree, self.moved_subject)
        return _resolved(paths)


def _stem_paths(settings: Settings, db: sqlite3.Connection, stem: str) -> list[str]:
    return [
        path
        for (path,) in db.execute("SELECT path FROM doc WHERE stem = ?", (stem.lower(),))
        if _safe(settings, path) and retirement.file_exists(settings, path)
    ]


def _archived_match(
    settings: Settings, name: str, stem: str, archived: Mapping[str, retirement.ArchivedSubject]
) -> retirement.ArchivedSubject | None:
    addresses = {path.casefold() for path in retirement.page_names(retirement.relative_path(name))}
    for page in archived.values():
        if not _safe(settings, page.path):
            continue
        if "/" in name:
            if page.path.casefold() in addresses:
                return page
        elif stem.casefold() in {page.uid.casefold(), page_stem(page.path).casefold()}:
            return page
    return None


def _historical_stem(settings: Settings, commit: str, stem: str) -> list[str]:
    return [
        path
        for path in retirement.tree_stems(settings.root, commit).get(stem.casefold(), ())
        if _safe(settings, path) and not retirement.file_exists(settings, path)
    ]


def _moved_subject(settings: Settings, commit: str, path: str, known: Mapping[str, Subject]) -> str:
    try:
        header = header_fields(retirement.old_page(settings, commit, path))
    except UnicodeDecodeError:
        return ""
    if "scope" in header and "type" in header:
        subject = known.get(header.get("uid", ""))
        if subject is not None:
            return subject.path.relative_to(settings.root).as_posix()
    file = Path(path)
    address = file.with_suffix("")
    names = {path.casefold(), address.as_posix().casefold()}
    # A bare wiki link identifies a page only when its stem is unique among retired pages.
    if _historical_stem(settings, commit, address.name) == [path]:
        names.update((file.name.casefold(), address.name.casefold()))
    owners = {
        subject.path
        for subject in known.values()
        if subject.status == "active" and not names.isdisjoint(subject.page_links)
    }
    return owners.pop().relative_to(settings.root).as_posix() if len(owners) == 1 else ""


def _retired_match(
    settings: Settings, commit: str, name: str, stem: str, live: list[str], moved_subject: Callable[[str], str]
) -> Resolved:
    if "/" in name:
        exact = retirement.retired_path(settings, commit, name)
        if not exact:
            names = {path.casefold() for path in retirement.page_names(name)}
            historical = [path for path in _historical_stem(settings, commit, stem) if path.casefold() in names]
        else:
            historical = [exact]
        live = []
    else:
        historical = _historical_stem(settings, commit, stem)
    moved = {path: moved_subject(path) for path in historical}
    if len(historical) == 1 and not live and not moved[historical[0]]:
        return Resolved("retired", tuple(historical))
    return _resolved(live + [moved[path] or path for path in historical])


def _with_retired(
    settings: Settings,
    db: sqlite3.Connection,
    name: str,
    stem: str,
    live: list[str],
    commit: str,
    moved_subject: Callable[[str], str],
) -> Resolved:
    exact = _retired_match(settings, commit, name, stem, live, moved_subject)
    if exact.code != "missing":
        return exact
    if parent_stem := archive_parent(settings.reader.archive_pattern, stem):
        folder, slash, leaf = name.rpartition("/")
        suffix = leaf[len(stem) :]
        parent = f"{folder}{slash}{parent_stem}{suffix}"
        live_parents = _stem_paths(settings, db, parent_stem)
        local_parents = live_parents
        if slash:
            names = {path.casefold() for path in retirement.page_names(parent)}
            local_parents = [path for path in live_parents if path.casefold() in names]
        if local_parents:
            return _resolved(local_parents)
        match = _retired_match(settings, commit, parent, parent_stem, [], moved_subject)
        if match.code != "missing":
            return match
        if slash:
            live_parents.extend(
                moved for path in _historical_stem(settings, commit, parent_stem) if (moved := moved_subject(path))
            )
            if live_parents:
                return _resolved(live_parents)
            return _retired_match(settings, commit, parent_stem, parent_stem, [], moved_subject)
    return _resolved(live)


def retired_page(
    settings: Settings, db: sqlite3.Connection, path: str, allowed: Callable[[str], bool] | None = None
) -> RetiredPage:
    """The destinations for a resolved retired page, from its old header and the read-only index."""
    archived = next((page for page in retirement.archived_subjects(settings).values() if page.path == path), None)
    commit = archived.parent if archived else retirement.tree_commit(settings)
    cited = retirement.citations(settings, retirement.old_page(settings, commit, path))

    def visible(file: str) -> bool:
        return retirement.file_exists(settings, file) and (allowed is None or allowed(file))

    candidates = {source for item in cited for source in (item.path, item.source)}
    sources = {source for source in candidates if visible(source)}
    notes, _ = _notes(settings, db, path, "", None, visible)
    record_sources = sorted({item.source for item in cited if item.source in sources})
    links = []
    if record_sources:
        rows = db.execute(
            "SELECT DISTINCT chunk.path FROM record JOIN chunk ON chunk.id = record.chunk_id "
            "WHERE record.source IN (SELECT value FROM json_each(?))",
            (json.dumps(record_sources),),
        )
        ids = {Path(file).parts[-3] for (file,) in rows if visible(file)}
        for uid, subject in subjects(settings).items():
            if uid in ids:
                target = subject.path.relative_to(settings.root).as_posix()
                if allowed is None or allowed(target):
                    links.append(SubjectLink(subject.title, target))
    return RetiredPage(
        retirement.retired_day(settings, commit, path),
        tuple(notes),
        tuple(sorted(sources)),
        tuple(sorted(links, key=lambda link: link.path)),
    )


def _notes(
    settings: Settings,
    db: sqlite3.Connection,
    path: str,
    own: str,
    count: int | None,
    allowed: Callable[[str], bool] | None = None,
) -> tuple[list[NoteLine], int]:
    """A page's dated notes, newest first: those written on it and, for a subject's page, all filed under it."""
    folder = f"{Path(settings.layout.records).as_posix()}/{own}/" if own else ""
    rows = db.execute(
        "SELECT path, title FROM doc WHERE place = ? "
        "OR (place IS NOT NULL AND ? != '' AND substr(path, 1, length(?)) = ?)",
        (path, folder, folder, folder),
    )
    found = []
    for row in rows:
        day = re.search(r"/(\d{4})/(\d{2}-\d{2})-[^/]*$", row[0])
        if day and _safe(settings, row[0]) and (allowed is None or allowed(row[0])):
            found.append(NoteLine(f"{day[1]}-{day[2]}", row[1], row[0]))
    found.sort(key=lambda note: (note.day, note.path), reverse=True)
    return [_titled(settings, note) for note in found[:count]], len(found)


def _titled(settings: Settings, note: NoteLine) -> NoteLine:
    # The indexed title also carries the file's name, for search; a reader wants the note's own.
    try:
        title = header_fields((settings.root / note.path).read_text(encoding="utf-8")).get("title", note.title)
    except (OSError, UnicodeDecodeError):
        return note
    return NoteLine(note.day, title, note.path)


def latest(
    settings: Settings, db: sqlite3.Connection, path: str, count: int, days: int = 30, document_count: int = 0
) -> Latest:
    """The newest records and documents of the subject a page is, or belongs to, and the page's newest dated notes.

    A page is a subject when its header gives it a type and a scope, and belongs to one when its
    header names that subject. A folded subject's page shows the records and documents of the one it
    folded into.
    """
    try:
        header = header_fields((settings.root / path).read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError):
        return Latest()
    wanted = count > 0 or document_count > 0
    if not wanted and not settings.reader.mentions:
        return Latest()
    own = header.get("uid", "") if "type" in header and "scope" in header else ""
    if not wanted and not (own or header.get("subject")):
        return Latest()
    known = subjects(settings)
    notes, note_count = _notes(settings, db, path, own if own in known else "", count) if wanted else ([], 0)
    subject = known.get(own) or known.get(header.get("subject", ""))
    if subject is not None and subject.status == "folded":
        subject = known.get(subject.into)
    if subject is None:
        return Latest(notes=tuple(notes), note_count=note_count)
    mentions = mentions_for(settings, db, subject.uid, date.min, date.max, known)
    if not wanted and not mentions:
        return Latest()
    shelf, left = subject_documents(settings, subject.uid, document_count)
    found = timeline(settings, subject.uid, date.min, date.max) if count > 0 else []
    per_day: dict[str, int] = {}
    filed_under: dict[str, set[str]] = {}
    for record in found:
        day = record.day.isoformat()
        per_day[day] = per_day.get(day, 0) + 1
        # Folded subjects' records and taken topics' records sit in their own subject's folder.
        if record.subject != subject.uid:
            filed_under.setdefault(day, set()).add(record.subject)
    lines = tuple(
        RecordLine(
            record.day.isoformat(),
            label(record),
            record.statement,
            queue.cited_path(settings, f"{record.source_id}@{record.version}"),
            record_path(settings, record).relative_to(settings.root).as_posix(),
        )
        for record in reversed(found[-count:] if count > 0 else [])
    )
    per_day_newest = tuple(sorted(per_day.items(), reverse=True)[:days])
    folded_days = tuple((day, tuple(sorted(filed_under[day]))) for day, _ in per_day_newest if day in filed_under)
    return Latest(
        subject.uid, subject.title, lines, per_day_newest, tuple(notes), note_count, shelf, left, folded_days, mentions
    )


def subject_documents(settings: Settings, subject_id: str, count: int) -> tuple[tuple[DocumentLine, ...], int]:
    """A subject's live documents and those of subjects folded into it, newest latest version first.

    Returns at most `count` of them and how many more there are.
    """
    if count < 1:
        return (), 0
    known = subjects(settings)
    ids = {subject_id} | {s.uid for s in known.values() if s.status == "folded" and s.into == subject_id}
    found = [
        _shelved(settings, document)
        for document in documents.scan(settings).values()
        if document.binding != "joined" and ids.intersection(document.subjects)
    ]
    found.sort(key=lambda pair: (pair[0], pair[1].path), reverse=True)
    return tuple(line for _, line in found[:count]), max(len(found) - count, 0)


def _shelved(settings: Settings, document: documents.Document) -> tuple[datetime, DocumentLine]:
    version = next(v for v in document.versions if v.sha == document.latest)
    shares = sorted((o for o in document.occurrences if version.sha.startswith(o.version)), key=lambda share: share.at)
    # A share captured late may predate the version line, as documents.scan reads latest.
    first = min([version.first_shared, *(share.at for share in shares)])
    link = next((share.link for share in reversed(shares) if share.link), "")
    line = DocumentLine(
        document.title,
        document.description,
        version.label,
        first.astimezone(settings.timezone).date().isoformat(),
        link,
        document.path.relative_to(settings.root).as_posix(),
        any(share.sensitive for share in document.occurrences),
    )
    return first, line


def _window(path: str, lines: list[str], offset: int, limit: int) -> ReadResult:
    candidates = lines[offset - 1 : offset - 1 + limit]
    selected = bounded_lines(candidates, 40000, separator="\n") or candidates[:1]
    next_offset = offset + len(selected) if offset - 1 + len(selected) < len(lines) else 0
    return ReadResult(
        "found",
        path=path,
        text="\n".join(selected),
        total_lines=len(lines),
        more=bool(next_offset),
        next_offset=next_offset,
    )


def is_source_path(settings: Settings, path: str) -> bool:
    """Whether a relative path is in a source tree, even if it is not currently indexed."""
    return any(Path(root) in Path(path).parents for root in source_folders(settings))


def source_citation(settings: Settings, name: str) -> tuple[str, str] | None:
    """Resolve a literal source-id@version without falling through to a similarly named page."""
    citation = link_target(name)
    match = re.fullmatch(r"(\S+)@([0-9a-f]{16})", citation)
    if not match:
        return None
    path = queue.cited_path(settings, citation) or queue.cited_path(settings, match[1])
    # A cited document page may since have been joined into another.
    return _joined(settings, path) if path else path, match[2]


def _read_source_version(settings: Settings, path: str, version: str, offset: int, limit: int) -> ReadResult:
    """Read a captured version with the same body-first pagination as a plain source."""
    if not _safe(settings, path) or not is_source_path(settings, path):
        return ReadResult("missing", path=path)
    if not re.fullmatch(r"[0-9a-f]{16}", version):
        return ReadResult("found", path=path, text="(a source version must be a 16-character lowercase hex hash)")
    content = versions.working_bytes(settings.root / path)
    current = queue.content_version(content) if content is not None else ""
    current_text = content.decode("utf-8", errors="replace") if content is not None else None
    if current_text is None or (current != version and versions.withholding_marked(current_text)):
        return ReadResult("found", path=path, text="[only the current version is served for this source]")
    if current == version:
        text = current_text
    else:
        source = queue.source_at_path(settings, Path(path).as_posix(), version)
        text = versions.cited_text(settings, source, working=content) if source else None
    if text is None:
        return ReadResult("found", path=path, text=f"[source version {version} unavailable (current {current})]")
    lines = text.splitlines()
    end = header_end(lines)
    window = _window(path, lines[end:] + lines[:end], offset, limit)
    notice = f"[source version {version} (current {current})]\n" if current != version else ""
    return replace(window, text=notice + window.text, version=version)


def read(
    settings: Settings,
    db: sqlite3.Connection,
    name: str,
    offset: int = 1,
    limit: int = 400,
    records: int = 0,
    version: str = "",
    view: str = "",
    document_count: int = 0,
) -> ReadResult:
    """Read a page, a cited source version, or a document version in the requested view."""
    if offset < 1 or limit < 1:
        raise ValueError("read: offset and limit must be positive")
    if "@" in name and _safe(settings, name) and not (settings.root / name).is_file():
        cited = source_citation(settings, name)
        if cited is not None:
            path, cited_version = cited
            if not path or (version and version != cited_version):
                return ReadResult("missing")
            name, version = path, cited_version
            if Path(name).parent == Path(settings.layout.documents) and _safe(settings, name):
                return _version(settings, name, version, view or "text", offset, limit)
    if version and view in {"", "text", "source"} and is_source_path(settings, name):
        return _read_source_version(settings, name, version, offset, limit)
    result = resolve(settings, db, _joined(settings, name))
    if result.code == "retired":
        path = result.paths[0]
        return ReadResult("retired", path=path, retired=retired_page(settings, db, path))
    if result.code != "found":
        return ReadResult(result.code, candidates=result.paths)
    path = result.paths[0]
    if not _safe(settings, path):
        return ReadResult("missing")
    if version and view in {"", "text", "source"} and is_source_path(settings, path):
        return _read_source_version(settings, path, version, offset, limit)
    if version or view:
        return _version(settings, path, version, view or "text", offset, limit)
    try:
        lines = (settings.root / path).read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return ReadResult("missing")
    end = header_end(lines)
    lines = lines[end:] + lines[:end]
    window = _window(path, lines, offset, limit)
    # The records and documents open the page, so they come with its first part only.
    wanted = records > 0 or document_count > 0 or settings.reader.mentions > 0
    opening = latest(settings, db, path, records, document_count=document_count) if offset == 1 and wanted else Latest()
    return replace(window, latest=opening)


def _joined(settings: Settings, name: str) -> str:
    """The live page a joined document page leads to, following each join; else the name.

    A page that absorbed another can itself be joined later, so one hop can land on a stub.
    """
    folder = Path(settings.layout.documents).as_posix().rstrip("/") + "/"
    seen: set[str] = set()
    while name not in seen and name.startswith(folder) and name.endswith(".md") and _safe(settings, name):
        seen.add(name)
        try:
            text = (settings.root / name).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return name
        into = documents.joined_into(text, Path(name).stem)
        if not into:
            return name
        name = f"{folder}{into}.md"
    return name


def _version(settings: Settings, path: str, version: str, view: str, offset: int, limit: int) -> ReadResult:
    folder = Path(settings.layout.documents).as_posix().rstrip("/") + "/"
    try:
        document = documents.parse((settings.root / path).read_text(encoding="utf-8"), settings.root / path)
    except (OSError, UnicodeDecodeError):
        return ReadResult("missing")
    # The same checks documents.scan makes: a page elsewhere, or under another name, is no document.
    if document is None or not path.startswith(folder) or document.uid != Path(path).stem:
        return ReadResult("not_a_document", path=path)
    wanted = version or document.latest
    chosen = next(
        (v for v in document.versions if v.sha == wanted or (len(wanted) >= 16 and v.sha.startswith(wanted))), None
    )
    if chosen is None:
        return ReadResult("unknown_version", path=path)
    if view == "image":
        image = _page_image(settings, chosen, offset)
        return image if image.code == "image" else replace(image, path=path)
    if view not in {"text", "source"}:
        raise ValueError("read: view must be text, source or image")
    try:
        files = documents.version_files(settings, document, chosen.sha, view)
    except ValueError:
        return ReadResult("outside_root", path=path, version=chosen.sha)
    except OSError:
        return ReadResult("missing", path=path, version=chosen.sha)
    if not files or not all(file.is_file() for file in files):
        return ReadResult("no_original" if view == "source" else "missing", path=path, version=chosen.sha)
    if view == "source":
        content = files[0].read_bytes()
        try:
            text = None if b"\0" in content else content.decode("utf-8")
        except UnicodeDecodeError:
            text = None
        source = files[0].relative_to(settings.root).as_posix()
        if text is None:
            # A PDF or office file is not read here; its path lets a tool that converts it open it.
            return ReadResult("binary", path=source, version=chosen.sha, size=len(content))
        return replace(_window(source, text.splitlines(), offset, limit), version=chosen.sha)
    texts = [file.read_text(encoding="utf-8", errors="replace").splitlines() for file in files]
    ends = [header_end(lines) for lines in texts]
    # The parts read as one stream; the first part's header follows it, as a page's header follows its body.
    images = _page_image(settings, chosen, 1).code == "image"
    stream = [
        _coverage(chosen, texts, images),
        *(line for lines, end in zip(texts, ends, strict=True) for line in lines[end:]),
    ]
    return replace(_window(path, stream + texts[0][: ends[0]], offset, limit), version=chosen.sha)


def _page_image(settings: Settings, version: documents.Version, offset: int) -> ReadResult:
    missing = ReadResult("no_images", version=version.sha)
    if not version.original:
        return missing
    try:
        original = documents.confined(settings, version.original, text=False)
    except ValueError:
        return ReadResult("outside_root", version=version.sha)
    directory = original.with_name(original.name + ".images")
    first = directory / "page-1.png"
    if not original.is_file() or directory.is_symlink() or first.is_symlink() or not first.is_file():
        return missing
    page = directory / f"page-{offset}.png"
    if page.is_symlink() or not page.is_file():
        return ReadResult("no_image_page", version=version.sha)
    return ReadResult("image", path=page.relative_to(settings.root).as_posix(), version=version.sha)


def _coverage(version: documents.Version, texts: list[list[str]], images: bool) -> str:
    kept = "original kept" if version.original else "no original kept"
    headers = [header_fields("\n".join(lines)) for lines in texts]
    cut = any(key in header for header in headers for key in ("truncated", "partial"))
    parts = f"{len(texts)} parts" if len(texts) > 1 else "one part"
    visual = "page images kept" if images else "no images yet"
    return f"[coverage: {kept}; text in {parts}{'; truncated' if cut else ''}; {visual}]"


def related(settings: Settings, db: sqlite3.Connection, name: str) -> Related:
    result = resolve(settings, db, name)
    if result.code != "found":
        return Related(result.code, candidates=result.paths)
    path = result.paths[0]
    outgoing: set[str] = set()
    incoming: set[str] = set()
    for row in db.execute(
        "SELECT DISTINCT doc.path FROM link JOIN doc ON doc.stem = link.target OR doc.uid = link.target "
        "WHERE link.src = ?",
        (path,),
    ):
        if _safe(settings, row[0]):
            outgoing.add(row[0])
    for row in db.execute(
        "SELECT DISTINCT link.src FROM doc JOIN link ON link.target = doc.stem OR link.target = doc.uid "
        "WHERE doc.path = ?",
        (path,),
    ):
        if _safe(settings, row[0]):
            incoming.add(row[0])
    return Related("found", path=path, outgoing=tuple(sorted(outgoing)), incoming=tuple(sorted(incoming)))


def hub_day(db: sqlite3.Connection) -> date | None:
    """The hub's latest record day, which search recency is read against."""
    row = db.execute("SELECT max(day) FROM record").fetchone()
    return date.fromisoformat(row[0]) if row and row[0] else None


def search_answer(
    settings: Settings,
    db: sqlite3.Connection,
    query: str,
    scope: str = "",
    k: int = 10,
    earlier: bool = False,
    as_of: date | None = None,
) -> search.SearchResult:
    """The ranked documents and, as their own list, the records that match, each naming its source now."""
    layout, count = settings.layout, settings.reader.records
    order = search.Order(settings.search.ranking, as_of or hub_day(db))
    # Records come as their own list, and their files then leave the documents.
    result = search.search(
        db, query, scope, k, settings.search.vectors, layout.records if count else "", earlier, order
    )
    found = search.record_hits(db, query, scope, layout.sources, layout.records, count)
    # The queue may have been refilled since the index stored each record's source.
    fresh = tuple(replace(hit, source=record_source(settings, hit.path, hit.line) or hit.source) for hit in found)
    return replace(result, records=fresh)


def subject_id(settings: Settings, name: str) -> str:
    """Resolve an id or exact title ignoring case, using the target of a folded page."""
    known = subjects(settings)
    uid = name.strip().upper()
    if re.fullmatch(r"[0-9A-HJKMNP-TV-Z]{26}", uid):
        subject = known.get(uid)
        return (subject.into or uid) if subject is not None and subject.status == "folded" else uid
    title = name.strip().casefold()
    matches = {
        (s.into or s.uid) if s.status == "folded" else s.uid for s in known.values() if s.title.casefold() == title
    }
    if len(matches) != 1:
        raise ValueError("subject: no subject has that id or title" if not matches else "subject: title is ambiguous")
    return next(iter(matches))


def record_source(settings: Settings, path: str, line: int) -> str:
    """The file a record line cites, read from the queue now, or an empty string."""
    try:
        lines = (settings.root / path).read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        return ""
    # A record's id covers its subject, the folder its file sits in.
    record = parse(lines[line - 1], Path(path).parts[-3]) if 0 < line <= len(lines) and path.count("/") >= 3 else None
    return queue.cited_path(settings, f"{record.source_id}@{record.version}") if record else ""


def timeline(settings: Settings, subject_id: str, since: date, until: date) -> list[Record]:
    """A subject's records, its taken topics and folded subjects, less topics another subject took."""
    if since > until:
        raise ValueError("timeline: since must not follow until")
    known = subjects(settings)
    taken = {(root, topic_key(title)) for subject in known.values() for root, title in subject.topics}
    read_with = _read_with(subject_id, known)
    records: list[Record] = []
    for uid in sorted(read_with):
        records += [r for r in read_records(settings, uid) if not r.topic or (uid, topic_key(r.topic)) not in taken]
        subject = known.get(uid)
        grew_from = subject.topics if subject else ()
        for root in dict.fromkeys(root for root, _ in grew_from):
            mine = {topic_key(title) for other, title in grew_from if other == root}
            records += [r for r in read_records(settings, root) if topic_key(r.topic) in mine]
    return sorted((r for r in records if since <= r.day <= until), key=lambda record: record.day)


def _read_with(uid: str, known: Mapping[str, Subject]) -> set[str]:
    return {uid} | {s.uid for s in known.values() if s.status == "folded" and s.into == uid}


def _names(subject: Subject) -> list[str]:
    return [" ".join(name.split()) for name in (subject.title, *subject.aliases)]


def _mention_names(uid: str, known: Mapping[str, Subject]) -> list[str]:
    """The names that count as a mention, a folded subject's included: no first name alone and no short word."""
    names = []
    for subject in (known[key] for key in sorted(_read_with(uid, known))):
        for name in _names(subject):
            if subject.type == "person" and not people.full_name(name):
                continue
            if " " not in name and len(name) < 5:
                continue
            if any(c.isalnum() for c in name) and name not in names:
                names.append(name)
    return names


def _mention_source(db: sqlite3.Connection | None, record: Record, filed: Subject, target: Subject) -> str | None:
    """None hides the record. An empty path means the filing scopes agree but the citation is unavailable."""
    row = None
    if db is not None:
        with suppress(sqlite3.Error):
            row = db.execute(
                "SELECT scope, path FROM source_versions WHERE source_id = ? AND version = ?",
                (record.source_id, record.version),
            ).fetchone()
    if row is None or not row[0] or row[0] == queue.RECOVERED:
        return "" if filed.scope == target.scope else None
    scope, path = row
    return None if filing_refusal(target, scope) else path


def mentions_for(
    settings: Settings, db: sqlite3.Connection, uid: str, since: date, until: date, known: Mapping[str, Subject]
) -> tuple[search.RecordHit, ...]:
    limit = settings.reader.mentions
    subject = known.get(uid)
    if not limit or subject is None or not (names := _mention_names(uid, known)):
        return ()
    # The index includes quotes and citations. Verify the words against the statement alone.
    query = "text : (" + " OR ".join('"' + name.replace('"', '""') + '"' for name in names) + ")"
    folded = sorted({normalize_quote(name) for name in names})
    pattern = re.compile(r"(?<!\w)(?:" + "|".join(map(re.escape, folded)) + r")(?!\w)")
    rows = db.execute(
        "SELECT chunk.path, chunk.line, fts.text FROM fts JOIN record ON record.chunk_id = fts.rowid "
        "JOIN chunk ON chunk.id = record.chunk_id WHERE fts MATCH ? AND record.day BETWEEN ? AND ? "
        "ORDER BY record.day DESC, chunk.id DESC",
        (query, since.isoformat(), until.isoformat()),
    )
    owners = {(root, topic_key(title)): s.uid for s in known.values() for root, title in s.topics}
    included = _read_with(uid, known)
    try:
        sources = queue.open_db(settings, readonly=True)
    except sqlite3.Error:
        sources = None
    lines = []
    with closing(sources) if sources is not None else nullcontext():
        for path, line, text in rows:
            folder = Path(path).parts[-3]
            filed = known.get(folder)
            record = parse(text, folder)
            if not filed or not record or not pattern.search(normalize_quote(record.statement)):
                continue
            # A subject whose own name holds this one is a namesake or a longer title: its records are its own.
            if any(pattern.search(normalize_quote(name)) for name in _names(filed)):
                continue
            if owners.get((folder, topic_key(record.topic)), folder) in included:
                continue
            source = _mention_source(sources, record, filed, subject)
            if source is None:
                continue
            lines.append(
                search.RecordHit(
                    path, line, filed.title, record.day.isoformat(), label(record), record.statement, source
                )
            )
            if len(lines) == limit:
                break
    return tuple(lines)
