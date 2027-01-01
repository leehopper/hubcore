from __future__ import annotations

import fcntl
import hashlib
import json
import re
import sqlite3
import subprocess
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import nullcontext
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime
from itertools import groupby
from pathlib import Path

from hubcore import corrections, queue, versions
from hubcore.layout import Subject, filing_refusal, header_fields, subjects, topic_key
from hubcore.queue import Source
from hubcore.records import (
    KINDS,
    RECORD_IDS,
    Record,
    cited_lines,
    cites,
    line_citation,
    line_quote,
    normalize_text,
    parse,
    record_files,
    record_id,
    record_path,
    render,
)
from hubcore.records import normalize_quote as normalize_quote
from hubcore.settings import Settings, valid_model_family

CORRECTED = "owner_correction_unchanged"
_SAMPLE_DOUBT = re.compile(r"^sample (r-[0-9a-f]{12}): ")
_WRITER_TRAILER = "Hub-Writer-Families"
HISTORY_TRAILER = "Hub-History-Source"
# Checks available in historical validation, including the two checks on the filed line itself.
HISTORICAL_CHECK_CODES = frozenset(
    {
        "bad_kind",
        "bad_record_path",
        "bad_topic",
        "empty_statement",
        "future_day",
        "person_namesake_in_source",
        "person_not_named",
        "quote_missing",
        "scope_mismatch",
        "shared_root",
        "source_changed",
        "statement_too_long",
        "topic_missing",
        "unknown_subject",
        "unparseable_record",
    }
)
# Publish and librarian refusals can leave a source in attention before it has any filed records.
REOPEN_CHECK_CODES = HISTORICAL_CHECK_CODES | {
    "bad_date",
    "bad_reply",
    "call_timeout",
    "history_evidence",
    CORRECTED,
    "reread_record_missing",
    "source_missing",
    "topic_taken",
}


class UnfiledDoubt(ValueError):
    """A doubt no longer identifies a filing for the requested version."""


@dataclass(frozen=True)
class Refusal:
    position: int
    code: str
    namesakes: tuple[Subject, ...] = ()


@dataclass(frozen=True)
class PublishResult:
    code: str
    refusals: tuple[Refusal, ...] = ()
    committed: bool = False
    replacements: dict[str, list[str]] | None = None
    records: tuple[str, ...] = ()


@dataclass(frozen=True)
class Capture:
    content: bytes
    day: date
    sensitive: bool
    reopen: Callable[[], bool]


@dataclass(frozen=True)
class Filing:
    path: Path
    line: str
    identifier: str
    record: Record | None
    doubted: bool


@dataclass(frozen=True)
class HistoryBatch:
    sources: tuple[Source, ...]
    paths: frozenset[Path]
    stretch: str
    dry_run: bool = False


@dataclass(frozen=True)
class HistoryCitation:
    citation: str
    day: date
    group: str
    stretch: str
    path: str
    scope: str
    family: str


def history_citations(trailers: str) -> list[HistoryCitation]:
    result = []
    for item in filter(None, trailers.split("\x1f")):
        citation, day, group, stretch, path, scope, family = json.loads(item)
        result.append(HistoryCitation(citation, date.fromisoformat(day), group, stretch, path, scope, family))
    return result


def git(settings: Settings, *args: str) -> str:
    result = subprocess.run(["git", "-C", str(settings.root), *args], capture_output=True, text=True, check=True)
    return result.stdout.strip()


def write_failure_detail(error: Exception) -> str:
    if isinstance(error, subprocess.CalledProcessError) and error.stderr:
        return str(error.stderr).strip() or str(error)
    return str(error)


def repository_branch(settings: Settings) -> str | None:
    try:
        root = Path(git(settings, "rev-parse", "--show-toplevel")).resolve()
        if root != settings.root:
            return None
        return git(settings, "symbolic-ref", "--quiet", "--short", "HEAD")
    except (OSError, subprocess.CalledProcessError):
        return None


def published_writers(settings: Settings, citations: set[str], head: str = "HEAD") -> dict[str, frozenset[str]]:
    """Read writer provenance at the same Git revision as the filings being judged."""
    if not citations:
        return {}
    format_arg = (
        f"--format=%s%x09%(trailers:key={_WRITER_TRAILER},valueonly,separator=%x2C)"
        f"%x09%(trailers:key={HISTORY_TRAILER},valueonly,separator=%x1F)"
    )
    log = git(settings, "log", "--first-parent", format_arg, head, "--", settings.layout.records)
    found: dict[str, frozenset[str]] = {}
    for line in log.splitlines():
        subject, _, trailers = line.partition("\t")
        writer_labels, _, history_citations = trailers.partition("\t")
        labels = writer_labels.split(",")
        families = frozenset(labels) if all(map(valid_model_family, labels)) else frozenset()
        for citation in commit_citations(subject, history_citations):
            if citation in citations:
                found.setdefault(citation, families)
        if found.keys() == citations:
            break
    return found


def record_writers(settings: Settings, record: Record, families: frozenset[str], head: str) -> frozenset[str]:
    """The family that wrote one record of a version these families wrote; all of them when history cannot say.

    A label names every family with a record under the version, so the one a commit adds wrote that commit's new lines.
    """
    path = record_path(settings, record).relative_to(settings.root)
    added = git(settings, "log", "-1", "--first-parent", "--format=%H", f"-S{render(record)}", head, "--", str(path))
    if not added:
        return families
    citation = f"{record.source_id}@{record.version}"
    after, before = (
        published_writers(settings, {citation}, commit).get(citation, frozenset()) for commit in (added, f"{added}^")
    )
    return after - before or families


def commit_citations(subject: str, history_trailers: str) -> list[str]:
    if subject.startswith("records: "):
        return [subject.removeprefix("records: ").split(" ", 1)[0]]
    return [entry.citation for entry in history_citations(history_trailers)]


def uncommitted_paths(settings: Settings) -> list[str]:
    """Staged, changed and untracked paths under the hub root, git-ignored ones left out; sorted. Takes no
    git lock, so a check never blocks a commit."""
    result = subprocess.run(
        [
            "git",
            "-C",
            str(settings.root),
            "--no-optional-locks",
            "status",
            "--porcelain",
            "-z",
            "--untracked-files=all",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    entries = iter(result.stdout.split("\0"))
    paths = []
    for entry in entries:
        if entry:
            paths.append(entry[3:])
            if entry[0] in "RC":
                next(entries, None)  # a rename or copy is followed by its old path
    return sorted(paths)


def commit_files(settings: Settings, paths: list[Path], message: str) -> None:
    relative = [str(path.relative_to(settings.root)) for path in paths]
    git(settings, "add", "--", *relative)
    email = f"{settings.name}@hub.invalid"
    git(
        settings,
        "-c",
        f"user.name={settings.name}",
        "-c",
        f"user.email={email}",
        "commit",
        f"--author={settings.name} <{email}>",
        "-m",
        message,
        "--only",
        "--",
        *relative,
    )


def _alphabetic_words(text: str, *, minimum: int) -> Iterator[str]:
    for is_word, letters in groupby(text, key=str.isalpha):
        if is_word and len(word := "".join(letters)) >= minimum:
            yield word.casefold()


def _person_name_words(person: Subject, *, minimum: int = 3) -> Iterator[str]:
    for name in (person.title, *person.aliases):
        yield from _alphabetic_words(name, minimum=minimum)


def _names_person(person: Subject, statement: str) -> bool:
    folded = statement.casefold()
    return any(word in folded for word in _person_name_words(person))


def _calendar_field_value(key: str, value: str) -> bool:
    if key == "status":
        return value in {"confirmed", "tentative", "cancelled"}
    if key not in {"start", "end"} or not re.fullmatch(
        r"\d{4}-\d{2}-\d{2}(?:T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})?)?", value
    ):
        return False
    try:
        datetime.fromisoformat(value)
    except ValueError:
        return False
    return True


def _calendar_field_quotes(source: Source, text: str) -> set[str]:
    """Short structured evidence, never arbitrary two-word calendar prose."""
    if source.family != "calendar":
        return set()
    fields = header_fields(text)
    if fields.get("type") != "calendar-event":
        return set()
    return {
        normalize_quote(f"{key}: {value}")
        for key in ("status", "start", "end")
        if _calendar_field_value(key, value := fields.get(key, ""))
    }


def _validate(
    settings: Settings,
    source: Source,
    records: list[Record],
    now: datetime,
    *,
    historical: bool = False,
    known: dict[str, Subject] | None = None,
    repeated: frozenset[Record] = frozenset(),
    evidence: str | None = None,
) -> tuple[Refusal, ...]:
    if not records:
        return ()
    known = subjects(settings) if known is None else known
    if (
        source.family == queue.DOCUMENT_TEXT
        or evidence is not None
        or historical
        or source.rereading
        or source.history_day is not None
    ):
        text = versions.cited_text(settings, source) if evidence is None else evidence
        changed = text is None
    else:
        try:
            content = queue.source_path(settings, source.path).read_bytes()
        except (OSError, ValueError):
            content = None
        changed = content is None or queue.content_version(content) != source.version
        text = content.decode("utf-8", errors="replace") if content is not None else None
    normalized = normalize_quote(versions.body(text or "") if corrections.is_source(source) else text or "")
    short_quotes = _calendar_field_quotes(source, text or "")
    today = now.astimezone(settings.timezone).date()
    refusals: list[Refusal] = []
    taken = {(root, topic_key(title)) for holder in known.values() for root, title in holder.topics}
    keys = set(source.keys)
    people = [
        (person, set(_person_name_words(person, minimum=2)))
        for person in known.values()
        if keys and person.type == "person" and person.status == "active" and not keys.isdisjoint(person.keys)
    ]
    for position, record in enumerate(records, 1):
        codes: list[str] = []
        subject = known.get(record.subject)
        filing = not historical and record not in repeated
        if subject is None or (filing and subject.status != "active"):
            codes.append("unknown_subject")
        else:
            refusal = filing_refusal(subject, source.scope)
            if refusal and (source.scope != queue.RECOVERED or filing):
                codes.append(refusal)
            if subject.type == "person":
                if not _names_person(subject, record.statement):
                    codes.append("person_not_named")
                elif people and subject.keys and keys.isdisjoint(subject.keys):
                    statement_words = set(_alphabetic_words(record.statement, minimum=2))
                    matched = statement_words.intersection(_person_name_words(subject, minimum=2))
                    namesakes = tuple(person for person, words in people if matched and matched <= words)
                    if namesakes:
                        refusals.append(Refusal(position, "person_namesake_in_source", namesakes))
            if subject.type == "root" and not record.topic:
                codes.append("topic_missing")
            # A taken title cannot collect new work under a root, even from an allowed source.
            if filing and subject.type == "root" and (subject.uid, topic_key(record.topic)) in taken:
                codes.append("topic_taken")
        # A topic title is a key in a subject's header line, so it stays short and holds no separator.
        if len(record.topic) > 80 or "|" in record.topic or not record.topic.isprintable():
            codes.append("bad_topic")
        if record.kind not in KINDS:
            codes.append("bad_kind")
        if not record.statement:
            codes.append("empty_statement")
        if len(record.statement) > 280:
            codes.append("statement_too_long")
        if record.day > today:
            codes.append("future_day")
        quote = normalize_quote(record.quote)
        short_field = quote in short_quotes
        if historical and text is None and source.family == "calendar":
            # Missing historical bytes cannot disprove a filed field, just as for longer quotes.
            # With bytes present, only the matching source header above authorizes short evidence.
            key, _, value = quote.partition(": ")
            short_field = _calendar_field_value(key, value if key == "status" else value.upper())
        if (len(quote.split()) < 3 and not short_field) or (
            quote not in normalized and (text is not None or not historical)
        ):
            codes.append("quote_missing")
        if changed or (record.source_id, record.version) != (source.source_id, source.version):
            codes.append("source_changed")
        refusals.extend(Refusal(position, code) for code in codes)
    return tuple(refusals)


def filing_id(settings: Settings, path: Path, line: str) -> str:
    identifier = line.removeprefix("- ").partition(" ")[0]
    if RECORD_IDS.fullmatch(identifier):
        return identifier
    key = f"{path.relative_to(settings.root)}\0{line}"
    return "r-" + hashlib.sha256(key.encode()).hexdigest()[:12]


def doubt_ids(reason: str) -> list[str]:
    # A judge's explanation can mention other records. Only its sampled record is challenged.
    sampled = _SAMPLE_DOUBT.match(reason)
    return [sampled[1]] if sampled else RECORD_IDS.findall(reason)


def validate_reopen_reasons(
    settings: Settings, source_id: str, versions: frozenset[str], reasons: Iterable[str]
) -> None:
    targets = [set(doubt_ids(reason)) for reason in reasons if reason not in REOPEN_CHECK_CODES]
    if not targets:
        return
    error = "reopen: name the record id for this source version or use a known check code"
    if not all(targets):
        raise ValueError(error)
    filed = {
        filing_id(settings, path, line)
        for path, line, (source, version) in cited_lines(settings)
        if source == source_id and version in versions
    }
    if any(filed.isdisjoint(ids) for ids in targets):
        raise UnfiledDoubt(error)


def reread_filings(
    settings: Settings,
    source: Source,
    lines: Iterable[tuple[Path, str]],
    now: datetime,
    *,
    evidence: str | None = None,
    barred: set[str],
) -> list[Filing]:
    """Resolve corrections, named doubts and historical checks to their filed lines."""
    ids: set[str] = set()
    codes: set[str] = set()
    for doubt in source.doubts:
        named = doubt_ids(doubt)
        if named:
            ids.update(named)
        else:
            codes.add(doubt)
    parsed: list[Filing] = []
    records: list[Record] = []
    positions: list[int] = []
    normalized = normalize_quote(evidence or "") if source.recapture else ""
    for path, line in lines:
        identifier = filing_id(settings, path, line)
        record = parse(line, path.parent.parent.name)
        doubted = identifier in ids or identifier in barred
        if source.recapture:
            quote = normalize_quote(line_quote(line) or "")
            doubted |= not quote or quote not in normalized
        if record is None:
            doubted |= "unparseable_record" in codes
        else:
            doubted |= "bad_record_path" in codes and record_path(settings, record) != path
            if codes and not doubted:
                records.append(replace(record, version=source.version) if source.recapture else record)
                positions.append(len(parsed))
        parsed.append(Filing(path, line, identifier, record, doubted))
    for refusal in _validate(settings, source, records, now, historical=True, evidence=evidence):
        if refusal.code in codes:
            at = positions[refusal.position - 1]
            entry = parsed[at]
            parsed[at] = replace(entry, doubted=True)
    return parsed


def _reject(
    settings: Settings,
    db: sqlite3.Connection,
    sources: tuple[Source, ...],
    refusals: tuple[Refusal, ...],
    records: list[Record],
    now: datetime,
    *,
    history_stretch: str | None = None,
    terminal: bool = False,
    retrying_check: bool = False,
) -> None:
    reason = ",".join(dict.fromkeys(refusal.code for refusal in refusals))
    citations = [(source.source_id, source.version) for source in sources]
    refused_quotes: dict[tuple[str, str], list[str]] = {}
    for refusal in refusals:
        if refusal.code == "quote_missing" and 1 <= refusal.position <= len(records):
            record = records[refusal.position - 1]
            citation = citations[0] if history_stretch is None else (record.source_id, record.version)
            quote = " ".join(record.quote.split())
            preview = quote if len(quote) <= 120 else quote[:119] + "…"
            refused_quotes.setdefault(citation, []).append(preview)
    previous = max(
        (source.attempts for source in sources if source.state in {"due", "retrying", "attention"}), default=0
    )
    exhausted = previous + 1 >= settings.queue.max_attempts
    state = "attention" if terminal or (exhausted and not retrying_check) else "retrying"
    queue.settle_many(
        db,
        citations,
        state,
        reason,
        now=now,
        history_stretch=history_stretch,
        refused=True,
        refused_quotes=refused_quotes,
    )


def _cited_files(settings: Settings, source_id: str, versions: frozenset[str]) -> dict[Path, bytes]:
    found: dict[Path, bytes] = {}
    for path in record_files(settings):
        content = path.read_bytes()
        if any(
            citation[0] == source_id and citation[1] in versions
            for line in content.splitlines()
            if (citation := line_citation(line.decode("utf-8", errors="replace")))
        ):
            found[path] = content
    return found


def _keep_lines(content: bytes, doubted: set[str], desired: set[bytes]) -> bytes:
    kept: list[bytes] = []
    for line in content.splitlines(keepends=True):
        bare = line.rstrip(b"\r\n")
        if bare.decode("utf-8", errors="replace") not in doubted:
            kept.append(line)
            continue
        # An exact repeat stays in place so the diff only shows the records that changed.
        if bare in desired:
            kept.append(line)
            desired.remove(bare)
    return b"".join(kept)


def _changes(
    settings: Settings,
    records: list[Record],
    replaced: dict[Path, bytes],
    doubted: dict[Path, set[str]],
    *,
    preserve_unterminated: bool = False,
) -> dict[Path, bytes]:
    additions: dict[Path, dict[bytes, bytes]] = {}
    for record in records:
        path = record_path(settings, record)
        if not path.resolve().is_relative_to(settings.root):
            raise ValueError("record path: must stay under hub.root")
        prefix = f"- {record_id(record)} ".encode()
        additions.setdefault(path, {}).setdefault(prefix, render(record).encode("utf-8"))
    after: dict[Path, bytes] = {}
    for path in sorted(replaced.keys() | additions.keys()):
        pending = additions.get(path, {})
        before = replaced.get(path)
        if before is None:
            before = path.read_bytes() if path.exists() else b""
        content = before
        if path in doubted:
            content = _keep_lines(content, doubted[path], set(pending.values()))
        # Insert ahead of an unterminated last line so appending cannot change its bytes.
        prefix_content, ending = content, b""
        if (path in replaced or preserve_unterminated) and content and not content.endswith(b"\n"):
            end = content.rfind(b"\n") + 1
            prefix_content, ending = content[:end], content[end:]
        for prefix, line in pending.items():
            if any(existing.startswith(prefix) for existing in content.splitlines()):
                continue
            separator = b"\n" if prefix_content and not prefix_content.endswith(b"\n") else b""
            prefix_content += separator + line + b"\n"
        content = prefix_content + ending
        if content != before:
            after[path] = content
    return after


def _restore(before: dict[Path, bytes | None], created_dirs: list[Path]) -> None:
    for path, content in before.items():
        if content is None:
            path.unlink(missing_ok=True)
        else:
            path.write_bytes(content)
    for path in reversed(created_dirs):
        path.rmdir()


def write_commit(
    settings: Settings, after: Mapping[Path, bytes | None], message: str, *, finish: Callable[[], object] | None = None
) -> None:
    """Commit writes and deletions, or restore the previous Git state. The caller holds the lock."""
    before = {path: path.read_bytes() if path.exists() else None for path in after}
    index_path = Path(git(settings, "rev-parse", "--path-format=absolute", "--git-path", "index"))
    index_before = index_path.read_bytes() if index_path.exists() else None
    parent_commit = git(settings, "rev-parse", "HEAD") if finish else ""
    created_dirs: list[Path] = []
    try:
        for path, content in after.items():
            if content is None:
                path.unlink()
                continue
            missing: list[Path] = []
            parent = path.parent
            while not parent.exists():
                missing.append(parent)
                parent = parent.parent
            for parent in reversed(missing):
                parent.mkdir()
                created_dirs.append(parent)
            path.write_bytes(content)
        commit_files(settings, list(after), message)
        if finish:
            committed = git(settings, "rev-parse", "HEAD")
            try:
                finish()
            except (OSError, ValueError, sqlite3.Error):
                git(settings, "update-ref", "HEAD", parent_commit, committed)
                raise
    except (OSError, ValueError, sqlite3.Error, subprocess.CalledProcessError) as error:
        if isinstance(error, ValueError) and finish is None:
            raise
        _restore(before, created_dirs)
        if index_before is None:
            index_path.unlink(missing_ok=True)
        else:
            index_path.write_bytes(index_before)
        raise


def drop_withheld(settings: Settings, paths: Mapping[str, str]) -> int:
    """Remove the records that quote a turn their source's file now withholds, and return how many went.

    `paths` gives each source's file, by source id.
    """
    if not paths:
        return 0
    with (settings.state / "publish.lock").open("a+b") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if repository_branch(settings) != settings.branch:
            raise ValueError("hub.branch: repository is not ready")
        texts = {
            source_id: queue.source_path(settings, path).read_text(encoding="utf-8")
            for source_id, path in paths.items()
        }
        cited: dict[tuple[str, str], str] = {}
        gone: dict[Path, set[str]] = {}
        for path, line, citation in cited_lines(settings):
            source_id, version = citation
            quote = normalize_quote(line_quote(line) or "")
            if not quote or source_id not in texts or quote in normalize_quote(texts[source_id]):
                continue
            if citation not in cited:
                cited[citation] = versions.text_at(settings, paths[source_id], version, history=None) or ""
            text = cited[citation]
            kept = versions.without_withheld(text, texts[source_id])
            if quote in normalize_quote(text) and quote not in normalize_quote(kept):
                gone.setdefault(path, set()).add(line)
        after = _changes(settings, [], {path: path.read_bytes() for path in gone}, gone)
        count = sum(map(len, gone.values()))
        if after:
            write_commit(settings, after, f"withhold: remove {count} records that quote withheld words")
        return count


def _same_evidence(quote: str, existing: str) -> bool:
    return bool(quote and existing and (quote in existing or existing in quote))


def _statement(record: Record) -> str:
    return normalize_text(record.statement).rstrip(".!?")


def _reread_reply(
    records: list[Record],
    filed: list[Filing],
    replaces: Mapping[int, str],
    *,
    recapture: bool,
    adds: bool,
    barred: set[str],
) -> tuple[list[tuple[int, Record]], set[str], dict[str, list[str]]]:
    kept = [entry.record for entry in filed if not entry.doubted and entry.record is not None]
    kept_statements = {_statement(record) for record in kept}
    kept_quotes = {normalize_quote(line_quote(entry.line) or "") for entry in filed if not entry.doubted}
    targets = {entry.identifier: normalize_quote(line_quote(entry.line) or "") for entry in filed if entry.doubted}
    corrected = targets.keys() & barred
    replacements: dict[str, list[str]] = {identifier: [] for identifier in sorted(corrected)}
    selected: list[tuple[int, Record]] = []
    resolved: set[str] = set()
    for position, record in enumerate(records, 1):
        target = replaces.get(position)
        if target is not None and target in corrected:
            if (identifier := record_id(record)) not in replacements[target]:
                replacements[target].append(identifier)
            resolved.add(target)
            selected.append((position, record))
            continue
        if (target is not None or recapture or corrected) and target not in targets:
            continue
        if _statement(record) in kept_statements:
            if target:
                resolved.add(target)
            continue
        quote = normalize_quote(record.quote)
        if any(_same_evidence(quote, kept) for kept in kept_quotes) and (
            not target or not _same_evidence(quote, targets[target])
        ):
            continue
        if not target:
            identifier = record_id(record)
            matches = [key for key, old_quote in targets.items() if _same_evidence(quote, old_quote)]
            target = identifier if identifier in targets else matches[0] if len(matches) == 1 else None
        if not target and not adds:
            continue
        if target:
            resolved.add(target)
        selected.append((position, record))
    return selected, targets.keys() - resolved, replacements


def _unrepeated(
    settings: Settings, db: sqlite3.Connection, source: Source, records: list[tuple[int, Record]]
) -> list[tuple[int, Record]]:
    """Leave out what an earlier version of this source already filed: the same kind, on the same old words.

    A later version reaches the writer whole, so it can record talk that was read before. Old words under
    another kind stay, because a new reply such as "yes" can turn a filed proposal into a decision.
    """
    earlier = versions.read_before(settings, db, source) if records else None
    latest = versions.cited_text(settings, source) if earlier is not None else None
    if earlier is None or latest is None:
        return records
    text = versions.body(latest)
    flags = versions.new_lines(earlier, text) or []
    # A break stands in for each run of old lines, so only a quote that touches no old line is found here.
    new = normalize_quote(
        "\n".join(line if flag else "\0" for line, flag in zip(text.splitlines(), flags, strict=False))
    )
    old = normalize_quote(versions.body(earlier))
    quotes = {position: normalize_quote(record.quote) for position, record in records}
    again = {position for position, quote in quotes.items() if quote and quote in old and quote not in new}
    if not again:
        return records
    ids = versions.source_ids(settings, source)
    filed = [
        (record.kind, normalize_quote(record.quote))
        for path, line, (source_id, version) in cited_lines(settings)
        if source_id in ids
        and version != source.version
        and (record := parse(line, path.parent.parent.name)) is not None
    ]
    return [
        (position, record)
        for position, record in records
        if position not in again
        or not any(kind == record.kind and _same_evidence(quotes[position], quote) for kind, quote in filed)
    ]


def _writer_trailer(
    settings: Settings, source: Source, writer_family: str, filed: list[Filing], records: list[Record]
) -> str:
    citation = (source.source_id, source.version)
    proposed = {(record_path(settings, record), render(record)) for record in records}
    current = {(entry.path, entry.line): entry for entry in filed if line_citation(entry.line) == citation}
    kept = any(not entry.doubted or key in proposed for key, entry in current.items())
    families = set()
    if kept:
        # A targeted reread can leave records from the previous writer under this same citation.
        key = f"{source.source_id}@{source.version}"
        families.update(published_writers(settings, {key}).get(key, ()))
        if not families:
            return ""
    if proposed.difference(current):
        if not writer_family:
            return ""
        families.add(writer_family)
    return f"{_WRITER_TRAILER}: {','.join(sorted(families))}" if families else ""


def _history_filed(db: sqlite3.Connection, batch: HistoryBatch) -> tuple[dict[Path, bytes], dict[Path, set[str]]]:
    citations = {
        (source.source_id, version) for source in batch.sources for version in queue.repair_versions(db, source)
    }
    replaced: dict[Path, bytes] = {}
    doubted: dict[Path, set[str]] = {}
    for path in batch.paths:
        if not path.is_file():
            continue
        content = path.read_bytes()
        lines = {
            line
            for raw in content.splitlines()
            if line_citation(line := raw.decode("utf-8", errors="replace")) in citations
        }
        if lines:
            replaced[path], doubted[path] = content, lines
    return replaced, doubted


def _history_checks(
    settings: Settings,
    sources: list[Source],
    records: list[tuple[int, Record]],
    invalid: tuple[Refusal, ...],
    now: datetime,
) -> tuple[Refusal, ...]:
    invalid_positions = {refusal.position for refusal in invalid}
    batches: dict[tuple[str, str], list[tuple[int, Record]]] = {}
    for position, record in records:
        if position not in invalid_positions:
            batches.setdefault((record.source_id, record.version), []).append((position, record))
    known = subjects(settings)
    refusals = list(invalid)
    for source in sources:
        batch = batches.pop((source.source_id, source.version), [])
        if batch:
            checked = _validate(settings, source, [record for _, record in batch], now, known=known)
            refusals.extend(replace(item, position=batch[item.position - 1][0]) for item in checked)
    refusals.extend(Refusal(position, "source_changed") for batch in batches.values() for position, _ in batch)
    return tuple(refusals)


def publish(
    settings: Settings,
    db: sqlite3.Connection,
    source: Source,
    records: list[Record],
    *,
    invalid: tuple[Refusal, ...] = (),
    skip_reason: str | None = None,
    replaces: Mapping[int, str] | None = None,
    withdrawals: Mapping[str, str] | None = None,
    writer_family: str = "",
    history: HistoryBatch | None = None,
    retrying_check: bool = False,
    terminal: bool = False,
    capture: Capture | None = None,
) -> PublishResult:
    """Validate and settle a whole read, including refusals found while decoding its records."""
    if writer_family and not valid_model_family(writer_family):
        raise ValueError("publish: invalid writer family")
    dry_run = bool(history and history.dry_run)
    path = settings.state / "publish.lock"
    lock_file = (path.open("rb") if path.is_file() else nullcontext()) if dry_run else path.open("a+b")
    with lock_file as lock:
        if lock is not None:
            fcntl.flock(lock, fcntl.LOCK_SH if dry_run else fcntl.LOCK_EX)
        sources = history.sources if history else (source,)
        barred = {
            source_id: corrections.record_ids(items)
            for source_id, items in corrections.list_for(settings, {item.source_id for item in sources}).items()
        }
        source_barred = barred.get(source.source_id, set())
        currents = []
        for item in sources:
            if capture is not None:
                currents.append(item)
                continue
            queued = queue.get(db, item.source_id, item.version)
            if queued is None:
                raise ValueError("source: version is not queued")
            if (
                history is None
                and queued.history_day is not None
                and not queued.names_records
                and not any(source_barred.intersection(doubt_ids(doubt)) for doubt in queued.doubts)
            ):
                return PublishResult("history_required")
            if history is None and queued.state in {"landed", "skipped"}:
                return PublishResult(f"already_{queued.state}")
            if queued.doubts != item.doubts:
                return PublishResult("doubts_changed")
            if queued.recapture != item.recapture:
                return PublishResult("recapture_changed")
            currents.append(queued)
        current = currents[0]
        now = datetime.now(UTC)
        history_stretch = history.stretch if history else None

        def refuse(refusals: tuple[Refusal, ...]) -> PublishResult:
            if not dry_run and capture is None:
                _reject(
                    settings,
                    db,
                    tuple(currents),
                    refusals,
                    records,
                    now,
                    history_stretch=history_stretch,
                    terminal=terminal,
                    retrying_check=retrying_check,
                )
            return PublishResult("refused", refusals)

        if skip_reason is not None and (records or not skip_reason.strip()):
            raise ValueError("publish: a skip needs a reason and no records")
        if capture is not None and not records and not invalid:
            return PublishResult("records_required")
        rereading = current.rereading
        versions_to_read: frozenset[str] | None = None
        replaced: dict[Path, bytes] = {}
        if history is None and source_barred and not rereading:
            try:
                versions_to_read = queue.repair_versions(db, current)
                replaced = _cited_files(settings, current.source_id, versions_to_read)
            except OSError:
                return PublishResult("write_failed")
            rereading = bool(replaced)
        if history is None and skip_reason is not None and not rereading and not invalid:
            queue.settle(db, source.source_id, source.version, "skipped", skip_reason, now=now)
            return PublishResult("skipped")
        if invalid and not records:
            return refuse(invalid)
        kept = 0
        withdrawal_reason = ""
        try:
            if refusals := tuple(
                Refusal(position, CORRECTED)
                for position, record in enumerate(records, 1)
                if (ids := barred.get(record.source_id)) and record_id(record) in ids
            ):
                return refuse(refusals)
            doubted: dict[Path, set[str]] = {}
            filed: list[Filing] = []
            selected = list(enumerate(records, 1))
            unresolved: set[str] = set()
            replacements: dict[str, list[str]] = {}
            evidence = None
            if capture is not None:
                evidence = capture.content.decode("utf-8")
                if queue.content_version(capture.content) != current.version:
                    return PublishResult("source_changed")
            if history is not None:
                replaced, doubted = _history_filed(db, history)
            elif rereading:
                evidence = versions.cited_text(settings, current)
                if evidence is None:
                    return refuse((Refusal(0, "source_missing"),))
                if versions_to_read is None:
                    versions_to_read = queue.repair_versions(db, current)
                    replaced = _cited_files(settings, current.source_id, versions_to_read)
                filed = reread_filings(
                    settings,
                    current,
                    (
                        (path, line)
                        for path, content in replaced.items()
                        for raw in content.splitlines()
                        if (citation := line_citation(line := raw.decode("utf-8", errors="replace")))
                        and citation[0] == current.source_id
                        and citation[1] in versions_to_read
                    ),
                    now,
                    evidence=evidence,
                    barred=source_barred,
                )
                selected, unresolved, replacements = _reread_reply(
                    records,
                    filed,
                    replaces or {},
                    recapture=current.recapture,
                    adds=current.history_day is None,
                    barred=source_barred,
                )
                for entry in filed:
                    if entry.doubted:
                        doubted.setdefault(entry.path, set()).add(entry.line)
                    else:
                        kept += 1
                accepted = {position for position, _ in selected}
                invalid = tuple(refusal for refusal in invalid if refusal.position in accepted)
            elif capture is None:
                selected = _unrepeated(settings, db, current, selected)
                if records and not selected and not invalid:
                    queue.settle(db, source.source_id, source.version, "skipped", queue.NOTHING_NEW, now=now)
                    return PublishResult("skipped")
            proposed = [record for _, record in selected]
            if history is not None:
                refusals = _history_checks(settings, currents, selected, invalid, now)
            else:
                repeated = frozenset(
                    entry.record
                    for entry in filed
                    if entry.record is not None and record_path(settings, entry.record) == entry.path
                )
                refusals = invalid + tuple(
                    replace(refusal, position=selected[refusal.position - 1][0])
                    for refusal in _validate(settings, current, proposed, now, repeated=repeated, evidence=evidence)
                )
            if not refusals and unresolved:
                explained = withdrawals if withdrawals is not None else dict.fromkeys(unresolved, skip_reason or "")
                missing = {
                    identifier
                    for identifier in unresolved
                    if not (reason := explained.get(identifier, "")).strip()
                    or (identifier in source_barred and identifier not in RECORD_IDS.findall(reason))
                }
                if missing:
                    refusals = (Refusal(0, CORRECTED if missing & source_barred else "reread_record_missing"),)
                else:
                    withdrawal_reason = "\n".join(
                        dict.fromkeys(explained[identifier] for identifier in sorted(unresolved))
                    )
            if refusals:
                return refuse(refusals)
            if repository_branch(settings) != settings.branch:
                return PublishResult("wrong_branch")
            after = _changes(settings, proposed, replaced, doubted, preserve_unterminated=capture is not None)
            if capture is not None:
                path = queue.source_path(settings, current.path)
                if path != settings.root / current.path or path.exists() or path in after:
                    return PublishResult("source_exists")
                after[path] = capture.content
            count = kept + len(proposed)
            message = ""
            if after and not dry_run and history is not None:
                trailers = []
                for item in currents:
                    assert item.history_day is not None
                    metadata = [
                        f"{item.source_id}@{item.version}",
                        item.history_day.isoformat(),
                        item.history_group,
                        history.stretch,
                        item.path,
                        item.scope,
                        item.family,
                    ]
                    trailers.append(f"{HISTORY_TRAILER}: {json.dumps(metadata)}")
                if writer_family:
                    trailers.append(f"{_WRITER_TRAILER}: {writer_family}")
                message = "history: file a conversation stretch\n\n" + "\n".join(trailers)
            elif after and not dry_run:
                message = f"records: {source.source_id}@{source.version} ({count})"
                replaced_versions = sorted(
                    {citation[1] for entry in filed if entry.doubted if (citation := line_citation(entry.line))}
                    - {source.version}
                )
                if replaced_versions:
                    message += " replaces " + ",".join(replaced_versions)
                trailer = _writer_trailer(settings, current, writer_family, filed, proposed)
                if trailer:
                    message += f"\n\n{trailer}"
            if message:
                if capture is None:
                    write_commit(settings, after, message)
                else:
                    write_commit(
                        settings,
                        after,
                        message,
                        finish=lambda: queue.restore_landed(
                            db, replace(current, settled_at=now), reopen=capture.reopen
                        ),
                    )
        except (OSError, ValueError, subprocess.CalledProcessError):
            return PublishResult("write_failed")
        except sqlite3.Error:
            if capture is None:
                raise
            return PublishResult("write_failed")
        if capture is not None:
            return PublishResult("landed", committed=True, records=tuple(dict.fromkeys(map(record_id, proposed))))
        state = "landed" if history or count or not rereading else "skipped"
        reason = (skip_reason or "") if history else withdrawal_reason
        if history is None and current.history_day is not None:
            state, reason = ("landed", reason) if current.reread_was_read else ("skipped", queue.FILED_FOR_SEARCH)
        if state == "skipped" and not reason:
            reason = skip_reason or "nothing worth finding later"
        if not dry_run:
            queue.settle_many(
                db,
                ((item.source_id, item.version) for item in currents),
                state,
                reason,
                now=now,
                history_stretch=history_stretch,
            )
        return PublishResult(state, committed=bool(after) and not dry_run, replacements=replacements or None)


def settle_filed(
    settings: Settings, db: sqlite3.Connection, source: Source, files: set[Path], *, now: datetime
) -> bool:
    """Land a version whose records the vault already holds, as after a lost queue; False when it is not.

    `files` are the record files seen citing it. They are read again under the lock: a publish that
    failed may have shown records it then removed.
    """
    with (settings.state / "publish.lock").open("a+b") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        current = queue.get(db, source.source_id, source.version)
        if current is None or current.rereading or current.state not in {"due", "retrying"}:
            return False
        barred = corrections.record_ids(corrections.list_for(settings, {source.source_id}).get(source.source_id, []))
        if barred:
            for path, line, citation in cited_lines(settings, (path for path in files if path.is_file())):
                if (
                    citation == (source.source_id, source.version)
                    and (identifier := filing_id(settings, path, line)) in barred
                ):
                    with db:
                        queue.reopen_row(
                            settings, db, source.source_id, source.version, corrections.repair_reasons([identifier])
                        )
                    return False
        if not any(cites(path, source.source_id, source.version) for path in files):
            return False
        queue.settle(db, source.source_id, source.version, "landed", "", now=now)
        return True


def skip(settings: Settings, db: sqlite3.Connection, source: Source, reason: str, *, now: datetime) -> None:
    # Skip and publish settle the same row, so both hold the one lock.
    with (settings.state / "publish.lock").open("a+b") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        current = queue.get(db, source.source_id, source.version)
        if current is not None and current.state == "skipped" and current.reason in {queue.RECAPTURED, queue.UNREAD}:
            return
        if current is not None and current.rereading:
            # A reread that failed its check again may be skipped while no record rests on a version it repairs.
            cited = _cited_files(settings, current.source_id, queue.repair_versions(db, current))
            if current.state != "attention" or cited:
                raise ValueError("source: a reopened version must be reread")
        queue.settle(db, source.source_id, source.version, "skipped", reason, now=now)
