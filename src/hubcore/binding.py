"""Judge each unjudged document once: bind it into an earlier one, keep it new, or mark it unsure.

Code nominates earlier candidates and one model call per document picks among them by number, names
its subjects by id and writes its description. Code checks the ids and writes the pages. Outcomes
live in the queue as sources of family `document`, one version per latest version of the page.
"""

from __future__ import annotations

import html
import json
import re
import sqlite3
import zlib
from collections import Counter
from collections.abc import Mapping
from contextlib import ExitStack
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from hubcore import briefs, documents, librarian, queue
from hubcore.documents import Document, Occurrence, Verdict, Version
from hubcore.settings import Settings, Writer
from hubcore.subject_map import handle_map, map_entries, resolve

CANDIDATES = 4
DESCRIPTION_CHARS = 400
SUBJECTS = 4
# Text past this is not compared: a long export shares its opening shingles with its revisions.
COMPARED_CHARS = 200_000
_DATE = re.compile(
    r"\b(\d{4}-\d\d-\d\d|\d{1,2} (jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]* \d{4}|"
    r"(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]* \d{1,2},? \d{4})\b",
    re.I,
)
_LABEL = re.compile(r"\b(v|ver|version|draft|rev|revision|r)\.?\s*\d+(\.\d+)*\b", re.I)
_LABEL_INSIDE = re.compile(r"\b(?:v|ver|version|draft|rev|revision)\.?\s*(\d+(?:\.\d+)*)\b", re.I)
_PAGE_MARK = re.compile(r"^(<!--\s*|#+\s*)?(page|slide|sheet)\s*\d+\W*$", re.I)
_FRONT = re.compile(r"\A---\r?\n.*?^---(?:\r?\n|\Z)", re.S | re.M)


@dataclass(frozen=True)
class Features:
    """What the binder reads of one version: the reader's card and what candidates are matched on."""

    card: dict[str, Any]
    shingles: frozenset[int]
    title_key: str
    stem: str
    outline: frozenset[str]
    # The card's share was made somewhere sensitive.
    sensitive: bool = False


@dataclass(frozen=True)
class Candidate:
    uid: str
    same_thread: bool
    text: float


@dataclass(frozen=True)
class BindStats:
    calls: int = 0
    judged: int = 0
    joined: int = 0
    unsure: int = 0
    refused: int = 0
    # Documents the queue holds as retrying or needing attention after the pass.
    retrying: int = 0
    attention: int = 0
    call_failed: int = 0
    write_failed: int = 0
    first_failure: str = ""
    busy: bool = False
    blocked_writers: tuple[librarian.BlockedWriter, ...] = ()


def source_id(uid: str) -> str:
    return f"{documents.PREFIX}{uid}"


def _enqueue(settings: Settings, db: sqlite3.Connection, uid: str, latest: str, scope: str, now: datetime) -> bool:
    path = f"{Path(settings.layout.documents).as_posix()}/{uid}.md"
    source = queue.Source(source_id(uid), latest[:16], documents.FAMILY, path, scope or "shared", now)
    return queue.enqueue(db, source)


def queue_unjudged(settings: Settings, db: sqlite3.Connection, now: datetime) -> int:
    """Queue every document page not yet judged; a page already queued at its latest version stays as it is."""
    return sum(
        _enqueue(settings, db, document.uid, document.latest, document.scope, now)
        for document in documents.scan(settings).values()
        if document.binding == "unjudged"
    )


def _clean(text: str) -> str:
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", text))).strip()


def title_key(title: str) -> str:
    text = _LABEL.sub(" ", _DATE.sub(" ", title.lower()))
    return re.sub(r"[^a-z0-9]+", " ", text).strip()


def stem(name: str) -> str:
    base = name.rsplit(".", 1)[0].lower()
    base = re.sub(r"\s*\(\d+\)$", "", base)
    base = re.sub(r"[-_ ]?(v|r|draft|rev)[-_ ]?\d+(\.\d+)*$", "", base)
    base = re.sub(r"[-_ ]?\d{4}-\d\d-\d\d", "", base)
    return re.sub(r"[^a-z0-9]+", "-", base).strip("-")


def shingles(text: str) -> frozenset[int]:
    words = re.findall(r"[a-z0-9]+", text.lower())
    return frozenset(zlib.crc32(" ".join(words[i : i + 5]).encode()) for i in range(max(len(words) - 4, 1)))


def _read(path: Path, limit: int) -> str:
    try:
        with path.open(encoding="utf-8", errors="replace") as handle:
            return handle.read(limit)
    except OSError:
        return ""


def _body(settings: Settings, extract: str) -> str:
    """A version's extract with its parts in order and their headers dropped; empty when it cannot be read."""
    try:
        parts = documents.extract_files(settings, extract)
    except (OSError, ValueError):
        return ""
    texts: list[str] = []
    left = COMPARED_CHARS
    for part in parts:
        text = _FRONT.sub("", _read(part, left), count=1)
        texts.append(text)
        left -= len(text)
        if left <= 0:
            break
    return "\n".join(texts)


def _inside_title(settings: Settings, version: Version, body: str) -> tuple[str, str]:
    """The title a file gives itself and its first heading."""
    title = heading = ""
    if version.original.lower().endswith((".html", ".htm")):
        try:
            source = _read(documents.confined(settings, version.original, text=False), 2_000_000)
        except ValueError:
            source = ""
        found = re.search(r"<title[^>]*>(.*?)</title>", source, re.S | re.I)
        title = _clean(found.group(1)) if found else ""
        found = re.search(r"<h1[^>]*>(.*?)</h1>", source, re.S | re.I)
        heading = _clean(found.group(1)) if found else ""
    lines = [line.strip() for line in body.splitlines() if line.strip() and not _PAGE_MARK.match(line.strip())]
    if not heading:
        heading = next((line.lstrip("# ").strip() for line in lines if line.startswith("#")), "")
    if not title:
        title = heading or (lines[0][:120] if lines else "")
    return title[:200], heading[:200]


def _thread_start(settings: Settings, place: str) -> str:
    try:
        path = queue.source_path(settings, place)
    except ValueError:
        return ""
    return _clean(_FRONT.sub("", _read(path, 6000), count=1))[:400]


def _first_share(document: Document, version: Version) -> Occurrence | None:
    shares = [o for o in document.occurrences if o.version == version.sha[:16]]
    return min(shares, key=lambda o: o.at) if shares else None


def features(settings: Settings, document: Document, version: Version) -> Features:
    body = _body(settings, version.extract)
    title, heading = _inside_title(settings, version, body)
    found = _LABEL_INSIDE.search(" ".join([title, heading, body[:800]]))
    outline = [line.lstrip("# ").strip()[:80] for line in body.splitlines() if line.startswith("#")][:40]
    shared = _first_share(document, version)
    name = version.label or document.title
    card = {
        "file_name": name,
        "title_inside": title,
        "first_heading": heading,
        "label_inside": found.group(0) if found else "",
        "outline": outline[:14],
        "opening": _clean(body[:1500])[:400],
        "shared_at": (shared.at if shared else version.first_shared).isoformat(),
        "shared_in": f"{shared.place if shared else ''} ({document.scope or f'no {settings.brief.party}'})",
        "sharer": shared.by if shared else "",
        "sharer_words": shared.words[:500] if shared else "",
        "thread_start": _thread_start(settings, shared.place) if shared else "",
    }
    sensitive = bool(shared and shared.sensitive)
    return Features(card, shingles(body), title_key(title), stem(name), frozenset(outline), sensitive)


class Library:
    """The documents of one pass with each version's features, read once."""

    def __init__(self, settings: Settings, known: Mapping[str, Document]) -> None:
        self.settings = settings
        self.known = known
        self._features: dict[tuple[str, str], Features] = {}

    def of(self, document: Document, version: Version) -> Features:
        key = (document.uid, version.sha)
        if key not in self._features:
            self._features[key] = features(self.settings, document, version)
        return self._features[key]

    def latest(self, document: Document) -> Version:
        return next(v for v in document.versions if v.sha == document.latest)

    def ordered(self, document: Document) -> list[Version]:
        return sorted(document.versions, key=lambda v: v.first_shared)


def _earlier(other: Document, document: Document) -> bool:
    return (other.first_shared, other.uid) < (document.first_shared, document.uid)


def candidates(library: Library, document: Document) -> list[Candidate]:
    """Earlier documents of a fitting scope that share the thread, the inside title, the file-name stem
    or much of the text, best first."""
    new = library.of(document, library.latest(document))
    places = {o.place for o in document.occurrences}
    words = set(new.title_key.split())
    ranked: list[tuple[float, Candidate]] = []
    for other in library.known.values():
        if other.uid == document.uid or not _earlier(other, document) or not documents.fits(other, document):
            continue
        versions = library.ordered(other)
        best = (0.0, 0.0, False, 0.0)
        for version in versions[-2:]:
            old = library.of(other, version)
            text = len(new.shingles & old.shingles) / (min(len(new.shingles), len(old.shingles)) or 1)
            union = new.outline | old.outline
            outline = len(new.outline & old.outline) / len(union) if new.outline and old.outline else 0.0
            theirs = set(old.title_key.split())
            title_words = len(words & theirs) / len(words | theirs) if words and theirs else 0.0
            same_title = bool(new.title_key) and new.title_key == old.title_key
            best = max(best, (text, outline, same_title, title_words))
        text, outline, same_title, title_words = best
        thread = any(o.place in places for o in other.occurrences)
        named = len(new.stem) >= 6 and any(library.of(other, v).stem == new.stem for v in versions[-3:])
        if (
            (text >= 0.3 and len(new.shingles) > 30)
            or same_title
            or named
            or (thread and (text >= 0.1 or title_words >= 0.4))
        ):
            rank = 2 * named + 1.5 * same_title + text + outline + 0.5 * thread
            ranked.append((rank, Candidate(other.uid, thread, text)))
    ranked.sort(key=lambda pair: -pair[0])
    return [candidate for _, candidate in ranked[:CANDIDATES]]


def candidate_card(found: Features) -> dict[str, Any]:
    """An earlier file's card. Its sensitive share's words stay out, so the new page's description cannot
    carry them; the new file's own words stay, as its page already holds that share."""
    if not found.sensitive:
        return found.card
    return found.card | {"sharer_words": "", "thread_start": ""}


def case(library: Library, document: Document, nominated: list[Candidate]) -> str:
    """The case one call reads: the new file's card and each candidate's latest version."""
    value: dict[str, Any] = {"new_file": library.of(document, library.latest(document)).card}
    if document.description:
        value["description_on_page"] = document.description
    value["candidates"] = [
        {
            "candidate": number,
            "versions_so_far": len(library.known[c.uid].versions),
            "shared_in_the_same_thread": c.same_thread,
            "share_of_text_in_common": f"{c.text:.0%}",
            **candidate_card(library.of(library.known[c.uid], library.latest(library.known[c.uid]))),
        }
        for number, c in enumerate(nominated, 1)
    ]
    return json.dumps(value, ensure_ascii=False, indent=1)


def verdict(
    reply: dict[str, Any] | None, nominated: list[Candidate], allowed: dict[str, str]
) -> tuple[Verdict | None, list[str]]:
    """The reply as a verdict, or the problems to send back. Only ids the call was shown are taken."""
    if reply is None:
        return None, ["the reply was not the JSON object asked for"]
    problems: list[str] = []
    decision, number = reply.get("decision"), reply.get("candidate")
    if decision not in {"bind", "new", "unsure"}:
        problems.append('decision is one of "bind", "new" or "unsure"')
    if type(number) is not int:
        problems.append("candidate is a number")
        number = 0
    if decision in {"bind", "unsure"} and not 1 <= number <= len(nominated):
        problems.append(
            f"candidate {number} is not in the case; {decision} names a candidate from 1 to {len(nominated)}"
            if nominated
            else "there are no candidates, so the decision is new with candidate 0"
        )
    subjects = reply.get("subjects")
    if not isinstance(subjects, list) or not all(isinstance(s, str) for s in subjects):
        problems.append("subjects is a list of subject ids")
        subjects = []
    # Each subject comes back as the handle the map showed for it, or as its full id.
    subjects = [resolve(s, allowed) for s in subjects]
    unknown = [s for s in subjects if s not in allowed]
    if unknown:
        problems.append(f"these subject ids are not in the map: {', '.join(unknown[:5])}")
    if len(set(subjects)) > SUBJECTS:
        problems.append(f"name at most {SUBJECTS} subjects")
    description = reply.get("description")
    if not isinstance(description, str) or not description.strip():
        problems.append("description is two sentences of text")
        description = ""
    elif len(" ".join(description.split())) > DESCRIPTION_CHARS:
        problems.append(f"the description is over {DESCRIPTION_CHARS} characters")
    if problems:
        return None, problems
    target = nominated[number - 1].uid if decision != "new" and number else ""
    return Verdict(str(decision), target, tuple(dict.fromkeys(subjects)), " ".join(description.split())), []


def _refuse(settings: Settings, db: sqlite3.Connection, rows: list[queue.Source], reason: str) -> bool:
    """Use an attempt on each queued version of the page; True when they now need attention."""
    now = datetime.now(UTC)
    attention = False
    for row in rows:
        queue.settle(db, row.source_id, row.version, "retrying", reason, now=now)
        if row.attempts + 1 >= settings.queue.max_attempts:
            queue.settle(db, row.source_id, row.version, "attention", reason, now=now)
            attention = True
    return attention


def _land(db: sqlite3.Connection, rows: list[queue.Source], state: str, reason: str) -> None:
    now = datetime.now(UTC)
    for row in rows:
        queue.settle(db, row.source_id, row.version, state, reason, now=now)


@dataclass
class _Job:
    uid: str
    rows: list[queue.Source]
    prompt: librarian.Prompt
    nominated: list[Candidate]
    allowed: dict[str, str]


Rows = list[queue.Source]


def _prepare(settings: Settings, rows: Rows, limit: int | None) -> tuple[Library, list[tuple[str, Rows]], list[Rows]]:
    """The pass's library, the pages to judge in the order first shared, and rows whose page is gone."""
    known = documents.scan(settings)
    pages: dict[str, list[queue.Source]] = {}
    for row in rows:
        pages.setdefault(row.source_id.removeprefix(documents.PREFIX), []).append(row)
    gone = [group for uid, group in pages.items() if uid not in known]
    live = sorted(
        ((uid, group) for uid, group in pages.items() if uid in known),
        key=lambda pair: (known[pair[0]].first_shared, pair[0]),
    )
    return Library(settings, known), live[:limit] if limit is not None else live, gone


def bind(settings: Settings, db: sqlite3.Connection, limit: int | None = None) -> BindStats:
    """One pass over the documents due for judgment, each written in the order first shared."""
    if limit is not None and limit < 1:
        raise ValueError("bind.limit: must be positive")
    template = briefs.prompt(settings.brief, "bind")
    with librarian.one_pass(settings) as free:
        if not free:
            return BindStats(busy=True)
        queue_unjudged(settings, db, datetime.now(UTC))
        library, due, gone = _prepare(settings, queue.due(db, -1, family=documents.FAMILY), limit)
        for group in gone:
            _land(db, group, "skipped", "the page is no longer a document; it was joined into another")
        stats: Counter[str] = Counter()
        first_failure = ""
        maps: dict[str, tuple[str, dict[str, str]]] = {}
        with ExitStack() as stack:
            routing = librarian.WriterPass(settings, stack)
            jobs: list[_Job] = []
            for uid, group in due:
                document = library.known[uid]
                scope = document.scope or "shared"
                if scope not in maps:
                    entries = map_entries(settings, scope)
                    offered, handles = handle_map(entries, template=template)
                    maps[scope] = offered, handles or {entry.uid: entry.uid for entry in entries}
                nominated = candidates(library, document)
                prompt = librarian.render(
                    template,
                    owner=settings.owner.name,
                    agent=settings.owner.agent,
                    subjects=maps[scope][0],
                    case=case(library, document, nominated),
                )
                jobs.append(_Job(uid, group, prompt, nominated, maps[scope][1]))
            requests = [
                librarian.ReadRequest(librarian.writer(settings, source_id(job.uid)), [job.prompt]) for job in jobs
            ]
            for job, (actual, (reply,)) in zip(jobs, routing.read(requests), strict=True):
                counted, failure = _settle(settings, db, job, actual, reply, routing)
                stats.update(counted)
                first_failure = first_failure or failure
        for state in ("retrying", "attention"):
            stats[state] = db.execute(
                "SELECT COUNT(*) FROM source_versions WHERE family = ? AND state = ?", (documents.FAMILY, state)
            ).fetchone()[0]
    return BindStats(
        routing.calls,
        stats["judged"],
        stats["joined"],
        stats["unsure"],
        stats["refused"],
        stats["retrying"],
        stats["attention"],
        stats["call_failed"],
        stats["write_failed"],
        first_failure,
        blocked_writers=routing.blocked_writers(),
    )


def _settle(
    settings: Settings,
    db: sqlite3.Connection,
    job: _Job,
    writer: Writer,
    reply: librarian.Reply,
    routing: librarian.WriterPass,
) -> tuple[Counter[str], str]:
    """Take one page from its reply to a written verdict, with one retry of a reply that fails a check."""
    stats: Counter[str] = Counter()
    for attempt in range(2):
        if reply.timed_out:
            stats["refused"] += 1
            _refuse(settings, db, job.rows, "call_timeout")
            return stats, ""
        if reply.failed:
            # The command's own failure says nothing about the page: it stays due and uses no attempt.
            stats["call_failed"] += 1
            return stats, reply.failed
        found, problems = verdict(reply.value, job.nominated, job.allowed)
        if found is not None:
            return _write(settings, db, job, found, stats)
        if attempt == 0:
            retry = job.prompt.extended(
                "\n\nYour last reply was rejected. Fix these and reply again in full:\n"
                + "\n".join(f"- {p}" for p in problems)
            )
            reply = routing.submit(writer, retry).result()
            continue
        stats["refused"] += 1
        _refuse(settings, db, job.rows, "bad_reply")
    return stats, ""


def _write(
    settings: Settings, db: sqlite3.Connection, job: _Job, found: Verdict, stats: Counter[str]
) -> tuple[Counter[str], str]:
    bound = documents.record_binding(settings, job.uid, found)
    if bound.code in {"write_failed", "wrong_branch"}:
        stats["write_failed"] += 1
        return stats, bound.code
    if bound.code == "gone":
        _land(db, job.rows, "skipped", "the page is no longer a document; it was joined into another")
        return stats, ""
    _land(db, job.rows, "landed", "")
    stats[bound.code] += 1
    target, latest, scope = bound.rejudge
    if target:
        # A join that changed the target's latest version is judged again on its next pass.
        _enqueue(settings, db, target, latest, scope, datetime.now(UTC))
    return stats, ""
