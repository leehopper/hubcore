"""An agent's read of a hub: ranked search, page reads, folder lists and headers as the agent sees them.

A path with a part that starts with a dot, a `_pending` part, or a part that starts with an entry
of `[host] refused` is never opened or named. A call the core cannot answer raises `Unavailable`,
which the caller reports as an error.
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path

from hubcore import documents, reader, vectors
from hubcore.search import RecordHit, SearchResult
from hubcore.settings import Settings, SettingsError
from hubhost import reader_coverage

SEARCH_CAP_LINES = 200
SEARCH_HIT_CHARS = 500
LIST_CAP_ENTRIES = 500
HEADER_CAP_BYTES = 512_000
VIEWS = ("text", "source", "image")
COVERAGE_GUIDANCE = (
    "Source hits show the latest capture time for their path. Hub-wide coverage shows each scheduled job's "
    "last good run. Pending counts are unlanded source versions by family. Before saying something is absent, "
    "check the query, dir, result limit, job times and "
    "pending counts. If coverage is stale, unknown or incomplete, say what you searched and where coverage had gaps."
)
CITATION_GUIDANCE = (
    "To open a source citation, pass source-id@version as path, or pass the source path and its "
    "cited hash in version. The reply says when the requested version differs from the current one."
)
SENSITIVE_DOCUMENT = (
    "sensitive: shared in a private direct message, so its text keeps that message's handling, "
    "like a record marked sensitive"
)
SHARES_SHOWN = 20
WORDS_SHOWN = 200
FAILURES = (sqlite3.Error, ValueError, OSError, vectors.EmbedError)
_LEGACY_ARCHIVE = re.compile(r"(.+)-archive-\d{2,}")


class Unavailable(Exception):
    """The core cannot answer this call."""


class Refused(Exception):
    """The request has invalid arguments or names a path this reader never opens."""


@dataclass(frozen=True)
class Hub:
    settings: Settings
    db: sqlite3.Connection
    refused: tuple[str, ...]
    # Every hub path this call confined: what it opened and every path its text may name.
    named: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class Answer:
    """What one call returns. `missing` names in `path` a file the hub does not index, and `text`
    then holds only what stands before it. On `ok` or `image`, `path` names the returned file."""

    code: str
    text: str
    path: str = ""
    # Every hub path the text may name, so a caller can check them against its own rule.
    paths: tuple[str, ...] = ()


def refused_parts(settings: Settings) -> tuple[str, ...]:
    """`[host] refused`: names refused on top of dot parts and `_pending`, never in their place."""
    host = settings.extra.get("host", {})
    names = host.get("refused", []) if isinstance(host, dict) else []
    if not isinstance(names, list) or not all(isinstance(name, str) and name for name in names):
        raise SettingsError("host.refused: expected a list of folder names")
    return tuple(name.casefold() for name in names)


def path_refused(parts: Sequence[str], refused: tuple[str, ...]) -> bool:
    folded = [part.casefold() for part in parts]
    return any(part.startswith(".") or part == "_pending" for part in folded) or any(
        part.startswith(name) for part in folded for name in refused
    )


def confined_path(root: Path, relative: str, refused: tuple[str, ...]) -> Path:
    raw = Path(relative)
    if raw.is_absolute() or ".." in raw.parts or path_refused(raw.parts, refused):
        raise Refused(f"path denied: {relative}")
    root = root.resolve()
    resolved = (root / raw).resolve()
    if not resolved.is_relative_to(root):
        raise Refused(f"path escapes the vault: {relative}")
    if path_refused(resolved.relative_to(root).parts, refused):
        raise Refused(f"path denied: {relative}")
    return resolved


def confined(hub: Hub, relative: str) -> Path:
    """The file a hub-relative path names, or `Refused` when it is outside the hub or refused."""
    resolved = confined_path(hub.settings.root, relative, hub.refused)
    hub.named.append(relative)
    return resolved


def allowed(hub: Hub, relative: str) -> bool:
    try:
        confined(hub, relative)
    except Refused:
        return False
    return True


def _search(hub: Hub, query: str, scope: str, k: int) -> SearchResult:
    try:
        return reader.search_answer(hub.settings, hub.db, query, scope, max(1, min(k, 50)))
    except FAILURES as error:
        raise Unavailable from error


def _resolve(hub: Hub, name: str) -> reader.Resolved:
    try:
        return reader.resolve(hub.settings, hub.db, name)
    except FAILURES as error:
        raise Unavailable from error


def _read(hub: Hub, path: str, offset: int, limit: int, chosen: tuple[str, str] = ("", "")) -> reader.ReadResult:
    version, view = chosen
    settings = hub.settings
    try:
        return reader.read(
            settings,
            hub.db,
            path,
            offset,
            limit or 400,
            settings.reader.latest,
            version,
            view,
            settings.reader.documents,
        )
    except FAILURES as error:
        raise Unavailable from error


def search(hub: Hub, query: str, directory: str, k: int) -> str:
    """Ranked documents then matching records, as path:line hits under one line budget."""
    confined(hub, directory)
    reply = _search(hub, query, directory, k)
    hits = [hit for hit in reply.hits if allowed(hub, hit.path)]
    records = _record_lines(hub, reply.records)
    sources = {hit.path for hit in hits if hit.kind == "source"}
    coverage, captured = reader_coverage.describe(hub.settings, sources)
    note = "vectors unavailable, keywords only" if reply.note else ""
    if not hits and not records:
        empty = "(no file holds this exact string)" if reply.tier == "exact" else "(no matches)"
        return "\n".join([empty, *coverage, *([f"({note})"] if note else [])])
    heading = f"{reply.tier} search: {len(hits)} documents"
    if note:
        heading += f"; {note}"
    lines = [heading, *coverage]
    if reply.exact_missing:
        lines.insert(0, "(no file holds this exact string; the nearest pages follow)")
    for hit in hits:
        mark = " | sensitive" if hit.sensitive else ""
        stamp = f" | captured {captured.get(hit.path, 'unknown')}" if hit.kind == "source" else ""
        block = [
            f"{hit.path}:{hit.line} | {hit.title}{mark}{stamp}",
            *[f"  {s}" for s in hit.excerpt[:SEARCH_HIT_CHARS].split("\n")],
        ]
        if len(lines) + len(block) > SEARCH_CAP_LINES:
            lines.append(f"[kb: truncated at {SEARCH_CAP_LINES} matches]")
            break
        lines.extend(block)
    return "\n".join([*lines, *records])


def list_folder(hub: Hub, path: str) -> Answer:
    """A folder's entries, folders ending in `/`, refused entries left out; `missing` when it is no folder."""
    target = confined(hub, path)
    if not target.is_dir():
        return Answer("missing", "", path)
    root = hub.settings.root.resolve()
    entries: list[str] = []
    for child in sorted(target.iterdir(), key=lambda c: c.name.casefold()):
        relative = child.relative_to(root).as_posix()
        if not allowed(hub, relative):
            continue
        if len(entries) == LIST_CAP_ENTRIES:
            entries.append(f"[kb: truncated at {LIST_CAP_ENTRIES} entries]")
            break
        entries.append(child.name + ("/" if child.is_dir() else ""))
    return _ok("\n".join(entries) if entries else "(empty)")


def header(hub: Hub, path: str) -> Answer:
    """A file's leading `---` header block, empty when it has none; `missing` when no file.

    A document page's header is rebuilt from the parsed page as read_page reads it: a related page
    this reader refuses is left out, and a page with a sensitive share carries `sensitive`. The
    folder is matched on the resolved path, ignoring case, and a file under it that is not a
    document page gets an empty header, never its raw text.
    """
    target = confined(hub, path)
    if not target.is_file():
        return Answer("missing", "", path)
    if spelling := _document_spelling(hub, target):
        page = _document_page(hub, spelling)
        return Answer("ok", _document_header(hub, page) if page is not None else "", path)
    with target.open("rb") as stream:
        text = stream.read(HEADER_CAP_BYTES).decode("utf-8", errors="replace")
    text = text.removeprefix("﻿").replace("\r\n", "\n")
    end = text.find("\n---", 4) if text.startswith("---\n") else -1
    return Answer("ok", text[: end + 4] if end >= 0 else "", path)


def _document_header(hub: Hub, page: documents.Document) -> str:
    folder = Path(hub.settings.layout.documents).as_posix().rstrip("/")
    related = tuple(uid for uid in page.related if allowed(hub, f"{folder}/{uid}.md"))
    lines = documents.render(replace(page, related=related, entries=())).split("\n")[:-2]
    if any(share.sensitive for share in page.occurrences):
        lines.append(f"sensitive: {json.dumps(SENSITIVE_DOCUMENT)}")
    return "\n".join([*lines, "---"])


def _record_lines(hub: Hub, records: tuple[RecordHit, ...], heading: str = "") -> list[str]:
    """Matching records as one line each; records in a refused folder are left out."""
    shown = [hit for hit in records if allowed(hub, hit.path)]
    if not shown:
        return []
    lines = [heading or f"records: {len(shown)} dated statements, each with its subject and where it is from"]
    for hit in shown:
        origin = hit.source if hit.source and allowed(hub, hit.source) else f"{hit.path}:{hit.line}"
        lines.append(f"{hit.day} [{hit.label}] {hit.statement} | {hit.subject or 'no subject'} | {origin}")
    return lines


def _footer(offset: int, next_offset: int, total: int) -> str:
    last = next_offset - 1
    facts = f"lines {offset}-{last} of {total} shown"
    if last < total:
        facts += f"; next offset {last + 1}"
    return f"[kb: {facts}]"


def _opening(hub: Hub, latest: reader.Latest) -> str:
    """What stands before a page: its subject's newest records and documents, then its newest dated notes."""
    if not latest.subject and not latest.notes:
        return ""
    lines = [*_record_opening(hub, latest), *_document_opening(hub, latest), *_note_opening(hub, latest)]
    lines.extend(_record_lines(hub, latest.mentions, f"[mentions of {latest.title} filed elsewhere, newest first]"))
    return "\n".join([*lines, "[page]"]) + "\n" if lines else ""


def _record_opening(hub: Hub, latest: reader.Latest) -> list[str]:
    """A subject's newest records, grouped by day and source."""
    shown = [line for line in latest.records if allowed(hub, line.path)]
    if not shown:
        return []
    lines = [f"[records of {latest.title}: its newest dated statements, newest first]"]
    group: tuple[str, str] | None = None
    for line in shown:
        source = line.source if line.source and allowed(hub, line.source) else line.path
        if (line.day, source) != group:
            group = (line.day, source)
            lines.append(f"{line.day} | {source}")
        lines.append(f"- [{line.label}] {line.statement}")
    folder = hub.settings.layout.records
    counts = ", ".join(f"{day} ({count})" for day, count in latest.days)
    hint = (
        f"[days with records: {counts}; a day's page, with quotes, is {folder}/{latest.subject}/<year>/<month-day>.md"
    )
    folded_days: dict[str, list[str]] = {}
    for day, uids in latest.folded_days:
        for uid in uids:
            folded_days.setdefault(uid, []).append(day)
    for uid, days in folded_days.items():
        path = f"{folder}/{uid}"
        if allowed(hub, path):
            hint += f"; {', '.join(days)} in {path}/<year>/<month-day>.md"
    lines.append(hint + "]")
    return lines


def _document_opening(hub: Hub, latest: reader.Latest) -> list[str]:
    """A subject's documents, one line each, and how many the cap left out."""
    shown = [doc for doc in latest.documents if allowed(hub, doc.path)]
    left = latest.documents_left + len(latest.documents) - len(shown)
    if not shown:
        return []
    lines = [f"[documents of {latest.title}: newest version first; the link opens where it was shared]"]
    for doc in shown:
        mark = " | sensitive" if doc.sensitive else ""
        lines.append(
            f"{doc.title} | {doc.label}, first shared {doc.first_shared} | {doc.description} | "
            f"{doc.link or 'no link'} | {doc.path}{mark}"
        )
    if left:
        folder = hub.settings.layout.documents
        lines.append(f"[{left} more documents of {latest.title} not listed; search {folder}/ for them]")
    return lines


def _note_opening(hub: Hub, latest: reader.Latest) -> list[str]:
    """The page's newest dated notes, one line each, and where the older ones are."""
    shown = [note for note in latest.notes if allowed(hub, note.path)]
    if not shown:
        return []
    lines = [
        f"[dated notes: {latest.note_count} sections written on this page, each now a file of "
        "its own; the newest first]"
    ]
    # Notes of one page all start with its title, which the reader already has.
    head, found, _ = shown[0].title.partition(": ")
    shared = len(shown) > 1 and found and all(note.title.startswith(head + ": ") for note in shown)
    cut = len(head) + 2 if shared else 0
    lines += [f"{note.day} | {note.title[cut:]} | {note.path}" for note in shown]
    if latest.note_count > len(shown):
        folder = shown[0].path.rsplit("/", 2)[0]
        lines.append(f"[older notes: search this page's path, or list {folder}/<year>]")
    return lines


def _ok(text: str) -> Answer:
    return Answer("ok", text)


def _after(notice: str, answer: Answer) -> Answer:
    return replace(answer, text=notice + answer.text)


def _ambiguous(hub: Hub, paths: Sequence[str]) -> Answer:
    return _ok("(ambiguous page; use a path)\n" + "\n".join(p for p in paths if allowed(hub, p)))


def _retired(hub: Hub, path: str) -> Answer:
    try:
        page = reader.retired_page(hub.settings, hub.db, path, lambda target: allowed(hub, target))
    except FAILURES as error:
        raise Unavailable from error
    when = f"on {page.day}" if page.day else "(retirement date unavailable)"
    lines = [f"[{path} was retired {when}]"]
    if page.notes:
        lines += ["[dated notes]", *(f"{note.day} | {note.title} | {note.path}" for note in page.notes)]
    if page.sources:
        lines += ["[cited sources]", *page.sources]
    if page.subjects:
        lines += [
            "[subjects with records from these sources]",
            *(f"{subject.title} | {subject.path}" for subject in page.subjects),
        ]
    return Answer("ok", "\n".join(lines), path)


def _missing(hub: Hub, path: str, offset: int, limit: int) -> Answer:
    """Answer a path that names no file with text, never an error.

    An agent runtime may pause a server after a few failed calls, so a guessed page name must come
    back as a reply the agent can act on.
    """
    try:
        return _nearest(hub, path, offset, limit)
    except Unavailable:
        return _ok(f"(no page at {path})")


def _single(hub: Hub, name: str) -> tuple[str, list[str]]:
    """How the hub resolves a name, and the paths it names that this reader may open."""
    named = _resolve(hub, name)
    return named.code, [p for p in named.paths if allowed(hub, p)]


def _archive_parent(hub: Hub, stem: str) -> str:
    config = hub.settings.reader
    pattern = config.archive_pattern if config.retired_tree else None
    return reader.archive_parent(pattern or _LEGACY_ARCHIVE, stem)


def _archive_notice(path: str, parent: str) -> str:
    return f"(no page at {path}; its sections are now dated notes of {parent}, which follows)\n"


def _nearest(hub: Hub, path: str, offset: int, limit: int) -> Answer:
    stem = Path(path).stem
    root = hub.settings.root
    # A link may carry a heading after the name.
    if parent := _archive_parent(hub, Path(path.split("#", 1)[0]).stem):
        # Archive pages became dated notes of the page they were split from.
        code, found = _single(hub, parent)
        if code == "found" and len(found) == 1 and (root / found[0]).is_file():
            return _after(_archive_notice(path, found[0]), _read_file(hub, found[0], offset, limit))
    if stem and stem != path:
        code, found = _single(hub, stem)
        if code == "found" and len(found) == 1 and (root / found[0]).is_file():
            return _after(f"(no page at {path}; this is {found[0]})\n", _read_file(hub, found[0], offset, limit))
        if code == "ambiguous" and found:
            return _ok(f"(no page at {path}; pages with that name follow)\n" + "\n".join(found))
    words = stem.replace("-", " ").replace("_", " ").strip()
    top = path.split("/", 1)[0] if "/" in path else ""
    scope = top if top and confined(hub, top).is_dir() else ""
    hits = _search(hub, words, scope, 5).hits if words else ()
    near = [f"{hit.path} | {hit.title}" for hit in hits if allowed(hub, hit.path)]
    if not near:
        return _ok(f"(no page at {path})")
    return _ok("\n".join([f"(no page at {path}; the nearest pages follow)", *near]))


def _by_name(hub: Hub, path: str, offset: int, limit: int, chosen: tuple[str, str]) -> Answer:
    """Read a page given as a name, a link or a path that is not a file."""
    if confined(hub, path).is_dir():
        return _ok(f"({path} is a folder; use list to see what it holds)")
    resolved = _resolve(hub, path)
    if resolved.code == "ambiguous":
        return _ambiguous(hub, resolved.paths)
    address = reader.link_target(path).split("#", 1)[0]
    requested = reader.page_stem(address)
    parent = _archive_parent(hub, requested)
    folder = Path(address).parent
    config = hub.settings.reader
    full_archive = bool(config.retired_tree and config.archive_pattern and parent) and folder != Path(".")
    refused = resolved.code in {"found", "retired"} and not all(allowed(hub, p) for p in resolved.paths)
    if resolved.code == "retired" and not refused:
        target = resolved.paths[0]
        answer = _retired(hub, target)
        if full_archive and folder != Path(target).parent:
            return _after(f"(no page at {path}; this is {target})\n", answer)
        return answer
    if resolved.code == "missing" or refused:
        # A name that leads to a refused file is answered as no page, so the reply never names it.
        if full_archive:
            return _ok(f"(no page at {path})")
        return _missing(hub, path, offset, limit)
    if resolved.code != "found" or len(resolved.paths) != 1:
        raise Unavailable
    target = resolved.paths[0]
    answer = _read_file(hub, target, offset, limit, chosen)
    actual = reader.page_stem(target).casefold()
    changed = requested.casefold() != actual
    if parent and changed:
        return _after(_archive_notice(path, target), answer)
    if "/" in path or changed:
        # A path that led somewhere else must say so, or the body reads as the page asked for.
        return _after(f"(no page at {path}; this is {target})\n", answer)
    return answer


def read_page(hub: Hub, path: str, offset: int, limit: int, version: str = "", view: str = "") -> Answer:
    """Read a page, a cited source version, or a document version in the requested view."""
    if offset < 1 or limit < 0:
        raise Refused("invalid arguments: offset must be at least 1 and limit must be 0 or greater")
    if view and view not in VIEWS:
        return _ok(f"(view is one of {', '.join(VIEWS)})")
    file = confined(hub, path)
    if file.is_file():
        path = _document_spelling(hub, file) or path
    if file.is_file() or (version and not file.is_dir() and reader.is_source_path(hub.settings, path)):
        return _read_file(hub, path, offset, limit, (version, view))
    if (citation := reader.source_citation(hub.settings, path)) is not None:
        target, cited_version = citation
        if not target or not allowed(hub, target):
            return _ok("(no source found for this citation)")
        if version and version != cited_version:
            return _ok("(path and version name different versions; specify one)")
        return _read_file(hub, target, offset, limit, (cited_version, view))
    return _by_name(hub, path, offset, limit, (version, view))


def _read_file(hub: Hub, path: str, offset: int, limit: int, chosen: tuple[str, str] = ("", "")) -> Answer:
    page = _document_page(hub, path)
    if page is not None:
        return _read_document(hub, path, page, (offset, limit), chosen)
    if chosen[0] and reader.is_source_path(hub.settings, path):
        if chosen[1] == "image":
            return _ok("(source versions open as text)")
        return _read_plain(hub, path, offset, limit, chosen)
    notice = "(no version or alternate view is available for this page; the page follows)\n" if any(chosen) else ""
    return _after(notice, _read_plain(hub, path, offset, limit))


def _read_plain(hub: Hub, path: str, offset: int, limit: int, chosen: tuple[str, str] = ("", "")) -> Answer:
    reply = _read(hub, path, offset, limit, chosen)
    if reply.code == "ambiguous":
        return _ambiguous(hub, reply.candidates)
    if reply.code in {"missing", "retired"}:
        # The hub indexes only some folders; a file outside them is the caller's to serve.
        return Answer("missing", "", path)
    if reply.code != "found":
        raise Unavailable
    if not allowed(hub, reply.path):
        # A refused file the caller never named is answered as no page, so the reply never names it.
        return _ok(f"(no page at {path})")
    text = reply.text
    if reply.more:
        if not reply.next_offset:
            raise Unavailable
        text += "\n" + _footer(offset, reply.next_offset, reply.total_lines)
    return Answer("ok", _opening(hub, reply.latest) + text, reply.path)


def _document_spelling(hub: Hub, file: Path) -> str:
    """The path a file in the documents folder is listed under, or empty for any other file.

    `documents//x.md` and, where the disk ignores case, `Documents/x.md` open the same page.
    """
    folder = Path(hub.settings.layout.documents).as_posix().strip("/")
    relative = file.relative_to(hub.settings.root.resolve()).as_posix()
    inside = relative.casefold().startswith(folder.casefold() + "/")
    name = relative[len(folder) + 1 :]
    listed = file.with_name(f"{file.stem.upper()}.md")
    if documents.DOCUMENT_ID.fullmatch(listed.stem) and listed.is_file() and listed.samefile(file):
        name = name[: -len(listed.name)] + listed.name
    return f"{folder}/{name}" if inside else ""


def _document_page(hub: Hub, path: str) -> documents.Document | None:
    """The document page at the path, or None for any other file, or a page not in the core's form."""
    folder = Path(hub.settings.layout.documents).as_posix().rstrip("/")
    name = re.fullmatch(rf"{re.escape(folder)}/([0-9A-HJKMNP-TV-Z]{{26}})\.md", path)
    if not name:
        return None
    file = confined(hub, path)
    document = documents.parse(file.read_text(encoding="utf-8", errors="replace"), file)
    if document is None or document.uid != name[1] or not document.holds(document.latest):
        return None
    return document


def _read_document(
    hub: Hub, path: str, page: documents.Document, bounds: tuple[int, int], chosen: tuple[str, str]
) -> Answer:
    """One version of a document, the latest unless named; the first part also lists its versions."""
    offset, limit = bounds
    versions, shares = page.versions, page.occurrences
    wanted, view = chosen[0] or page.latest, chosen[1] or "text"
    # Only a version this page names is ever asked of the core, by its full hash.
    known = next(
        (v for v in versions if v.sha == wanted or (len(wanted) >= 16 and v.sha.startswith(wanted))),
        None,
    )
    # A sensitive share marks every version of the document.
    sensitive = any(share.sensitive for share in shares)
    if known is None:
        body, footer = f"(this document has no version {wanted}; its versions are listed below)", ""
    elif not all(allowed(hub, file) for file in _version_paths(hub, known)):
        body, footer = f"(version {known.sha[:16]} is in a folder this reader does not open)", ""
        if view == "image":
            return Answer("no_image_page", body)
    else:
        reply = _read(hub, path, offset, limit, (known.sha, view))
        if reply.version and reply.version != known.sha:
            raise Unavailable
        if reply.code == "image":
            if not allowed(hub, reply.path):
                return Answer("no_image_page", "(this page image is in a folder this reader does not open)")
            label = f"{page.title}, version {known.sha[:16]}, page {offset}."
            return Answer("image", f"{label} [{SENSITIVE_DOCUMENT}]" if sensitive else label, reply.path)
        if reply.code == "no_image_page":
            return Answer("no_image_page", f"(there is no page {offset} of version {known.sha[:16]})")
        body, footer = _version_body(hub, reply, known.sha, view, offset)
    if offset != 1:
        return _ok("\n".join(part for part in (f"[{SENSITIVE_DOCUMENT}]" if sensitive else "", body, footer) if part))
    sha = known.sha if known else wanted
    mark = " (latest)" if sha == page.latest else ""
    flag = f"; {SENSITIVE_DOCUMENT}" if sensitive else ""
    lead = f"[document: {page.title}; version {sha[:16]}{mark} of {len(versions)}, as {view}{flag}]"
    listing = _version_list(hub, versions, shares, page.latest)
    return _ok("\n".join(part for part in (lead, body, *listing, footer) if part))


def _version_paths(hub: Hub, version: documents.Version) -> list[str]:
    """Every file a version is read from: its original, its text and each later part of a long text."""
    named = [file for file in (version.extract, version.original) if file]
    try:
        parts = documents.extract_files(hub.settings, version.extract)
    except (OSError, ValueError):
        return named  # The core answers a missing or unsafe extract itself.
    return [*named, *(part.relative_to(hub.settings.root).as_posix() for part in parts)]


def _version_body(hub: Hub, reply: reader.ReadResult, wanted: str, view: str, offset: int) -> tuple[str, str]:
    """What one version shows in a view, and the footer when it comes in parts."""
    short = (reply.version or wanted)[:16]
    if reply.code == "found":
        if not allowed(hub, reply.path):
            return f"(the {view} of version {short} is in a folder this reader does not open)", ""
        if not reply.more:
            return reply.text, ""
        if not reply.next_offset:
            raise Unavailable
        return reply.text, _footer(offset, reply.next_offset, reply.total_lines)
    answers = {
        "binary": (
            f"(the original of version {short} is not text: {reply.path}, {reply.size} bytes; "
            "a tool that converts PDF or office files can open it)"
        )
        if allowed(hub, reply.path)
        else f"(the original of version {short} is in a folder this reader does not open)",
        "no_images": f"(no page images of version {short} yet; read it with view text or source)",
        "no_original": f"(no original of version {short} was kept; read it with view text)",
        "unknown_version": f"(this document has no version {wanted}; its versions are listed below)",
        "missing": f"(the {view} of version {short} is missing from the vault)",
        "outside_root": f"(version {short} names a file outside the vault)",
    }
    if reply.code not in answers:
        raise Unavailable
    return answers[reply.code], ""


def _version_list(
    hub: Hub,
    versions: Sequence[documents.Version],
    shares: Sequence[documents.Occurrence],
    latest: str,
) -> list[str]:
    """The document's versions, newest first, and where it was shared, newest first."""
    count = {v.sha: sum(share.version == v.sha[:16] for share in shares) for v in versions}
    lines = ["[versions, newest first; read one with version=<id>, its original with view=source]"]
    for version in sorted(versions, key=lambda v: v.first_shared, reverse=True):
        mark = " | latest" if version.sha == latest else ""
        lines.append(
            f"{version.sha[:16]} | first shared {version.first_shared.isoformat()[:10]} | {version.label}{mark} | "
            f"{count[version.sha]} shares"
        )
    lines.append("[where it was shared, newest first; words marked sensitive came from a private direct message]")
    shown = sorted(shares, key=lambda share: share.at, reverse=True)
    for share in shown[:SHARES_SHOWN]:
        place = share.place if allowed(hub, share.place) else "a place this reader does not open"
        words = f" | {share.words[:WORDS_SHOWN]}" if share.words else ""
        flag = " | sensitive" if share.sensitive else ""
        lines.append(f"{share.at.isoformat()[:10]} | {share.version} | {place} | by {share.by}{words}{flag}")
    if len(shown) > SHARES_SHOWN:
        lines.append(f"[{len(shown) - SHARES_SHOWN} older shares not shown]")
    return lines
