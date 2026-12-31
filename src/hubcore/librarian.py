"""Run the configured reader command and send its decisions through the core's checks."""

from __future__ import annotations

import fcntl
import json
import os
import re
import sqlite3
import subprocess
from collections import Counter, defaultdict
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import ExitStack, closing, contextmanager
from dataclasses import dataclass, replace
from dataclasses import field as dataclass_field
from datetime import UTC, date, datetime
from itertools import pairwise
from pathlib import Path
from threading import Lock
from typing import Any

from hubcore import activity, briefs, corrections, document_reads, documents, queue, reader, topics, versions
from hubcore.layout import Subject, participant_keys, subjects, topic_key
from hubcore.publish import (
    CORRECTED,
    Capture,
    Filing,
    HistoryBatch,
    PublishResult,
    Refusal,
    doubt_ids,
    filing_id,
    normalize_quote,
    publish,
    reread_filings,
    settle_filed,
    skip,
)
from hubcore.records import KINDS, RECORD_IDS, Record, citations, cited_lines, line_quote, parse, record_id
from hubcore.settings import Judge, Settings, SettingsError, Writer
from hubcore.subject_map import MapEntry, handle_map, map_entries, participant_context, render_map, resolve

NIGHTLY_MARKER = "librarian.nightly"
# The command's environment names how many leading characters of the prompt are the stable
# instruction, so a writer can cache it apart from the source without searching the text.
STABLE_ENV = "HUB_PROMPT_STABLE"
# And the reply's shape as a JSON Schema, for a command that can hold its model to one. Empty when the
# prompt has none. The checks on the reply stay, because a command may ignore it.
SCHEMA_ENV = "HUB_REPLY_SCHEMA"
_TEXT, _TEXT_OR_NULL = {"type": "string"}, {"type": ["string", "null"]}
WRITER_SCHEMA = json.dumps(
    {
        "type": "object",
        "required": ["outcome", "skip_reason", "records"],
        "properties": {
            "outcome": {"enum": ["records", "skip"]},
            "skip_reason": _TEXT_OR_NULL,
            "records": {
                "type": "array",
                "items": {
                    "type": "object",
                    "required": ["subject", "topic", "date", "kind", "statement", "quote", "sensitive"],
                    "properties": {
                        "subject": _TEXT,
                        "topic": _TEXT_OR_NULL,
                        "date": {"type": "string", "pattern": r"^\d{4}-\d{2}-\d{2}$"},
                        "kind": {"enum": sorted(KINDS)},
                        "statement": _TEXT,
                        "quote": _TEXT,
                        "sensitive": {"type": "boolean"},
                        # Only a reread asks for it.
                        "replaces": _TEXT_OR_NULL,
                    },
                },
            },
        },
    }
)
SOURCE_LINE = "\n\nSource\n"
# What `hermes chat` reads as a context reference in a prompt; no setting there turns references off.
_REFERENCE_NAME = r"(?=(?:diff|staged)\b|[A-Za-z][\w-]*:(?=\S|$))"
REFERENCE = re.compile(r"(?<![\w/])@" + _REFERENCE_NAME)
PLAIN_REFERENCE = re.compile(r"\uff20" + _REFERENCE_NAME)
REASONS = {
    "topic_missing": "a record under a root subject needs a topic",
    "bad_topic": "a topic is at most 80 characters and holds no | character",
    "shared_root": "this source belongs to one scope, so no record of it may go under the shared root; "
    "use the root of the source's own scope",
    "scope_mismatch": "the subject belongs to another scope than this source",
    "person_not_named": "the record is filed under the person {title} but its statement does not name them. "
    "Name the person in full, or file it under the subject the record is about.",
    "person_namesake_in_source": "the record is filed under someone outside the source and names them only by a "
    "name shared with {people} in the source. If the lines are about the person in the source, refile under their "
    "subject id. If the lines name the outside person by more than the shared name, write that person's full name "
    "in the statement. Otherwise file the record under the root with a topic.",
    "quote_missing": "the quote is not in the source word for word",
    "history_evidence": "copy the quote from one message line in this stretch and use that line's calendar date",
    "unknown_subject": "the subject id is not in the map",
    "statement_too_long": "the statement is over 280 characters",
    "empty_statement": "the statement must not be empty",
    "future_day": "the date is in the future",
    "bad_kind": "the kind is not one of decision, ask, commitment, proposal, learned or status",
    "bad_date": "the date is not a calendar date written YYYY-MM-DD",
    "source_changed": "the queued source version no longer matches the source file",
    "bad_reply": "the reply was not the JSON object asked for",
    "call_timeout": "the call ran out of time",
    "source_missing": "the source file cannot be read",
    CORRECTED: "replace or withdraw the record named by the owner's correction.",
    "topic_taken": "this topic now belongs to the subject {id} ({title}, scope {scope}); when the record is that "
    "work and this source may file there, file it under that id with no topic, "
    "else give the work a different topic title",
}


@dataclass(frozen=True)
class BlockedWriter:
    writer: str
    fallback: str
    sources: int


@dataclass(frozen=True)
class IntakeStats:
    calls: int = 0
    landed: int = 0
    skipped: int = 0
    refused: int = 0
    attention: int = 0
    call_failed: int = 0
    write_failed: int = 0
    # The first command or write failure of the pass, for the one line an operator reads.
    first_failure: str = ""
    # Another pass held the lock, so this one did nothing.
    busy: bool = False
    blocked_writers: tuple[BlockedWriter, ...] = ()


@dataclass(frozen=True)
class NightlyStats:
    # Call counts are per root request, including requests that needed two commands.
    calls: int
    failed_calls: int
    results: dict[str, int]
    first_failure: str = ""
    busy: bool = False
    # What got a usable, written decision: subject ids and "<root id>:<topic key>" keys.
    decided: frozenset[str] = frozenset()
    blocked_writers: tuple[BlockedWriter, ...] = ()


@dataclass(frozen=True)
class NightFlag:
    reason: str
    judge_family: str = ""


@dataclass(frozen=True)
class NightCall:
    prompt: Prompt
    root: str
    topics: dict[str, topics.Topic]
    due: tuple[str, ...]
    reviews: dict[str, str]
    handles: dict[str, str]
    judge_family: str


def parts(text: str, limit: int) -> list[str]:
    """Drop leading frontmatter and cut at headings, then blank lines, then the size limit."""
    if limit < 1:
        raise ValueError("part_chars: must be positive")
    text = re.sub(r"\A---\r?\n.*?^---(?:\r?\n|\Z)", "", text, count=1, flags=re.S | re.M)
    sections = re.split(r"(?m)(?=^#{2,3} )", text)
    pieces: list[str] = []
    for section in sections:
        while len(section) > limit:
            cut = section.rfind("\n\n", 0, limit)
            if cut <= limit // 2:
                cut = limit
            pieces.append(section[:cut])
            section = section[cut:]
        if section:
            pieces.append(section)
    result: list[str] = []
    current = ""
    for piece in pieces:
        if current and len(current) + len(piece) > limit:
            result.append(current)
            current = ""
        current += piece
    return [*result, current] if current or not result else result


def _template(settings: Settings, name: str, *, document: bool = False) -> str:
    if not settings.librarian.command:
        raise SettingsError("librarian.command: required for intake and nightly")
    path = settings.librarian.writer_prompt if name == "writer" else settings.librarian.nightly_prompt
    return load_template(settings, name, path, f"librarian.{name}_prompt", document=document)


def load_template(settings: Settings, name: str, path: Path | None, key: str, *, document: bool = False) -> str:
    if path:
        template = briefs.worded(settings.brief, path.read_text(encoding="utf-8"))
    else:
        template = briefs.prompt(settings.brief, name, document=document)
    try:
        template.format(owner="", agent="", subjects="", header="", text="")
    except (KeyError, ValueError, IndexError, AttributeError) as error:
        raise SettingsError(f"{key}: invalid template") from error
    return template


@dataclass(frozen=True)
class Prompt:
    """A prompt and the length of its stable instruction: the text before the template's blank line
    and "Source" line, which the source follows. 0 when the template has no such line."""

    text: str
    stable: int = 0
    schema: str = ""

    def extended(self, more: str) -> Prompt:
        return replace(self, text=self.text + more)


@dataclass(frozen=True)
class IntakePart:
    prompt: Prompt
    targets: frozenset[str]
    corrected: frozenset[str] = frozenset()
    # The short handle the prompt shows for each full subject id.
    handles: dict[str, str] = dataclass_field(default_factory=dict, hash=False)


def render(template: str, *, schema: str = "", **fields: str) -> Prompt:
    """The template filled in. The boundary is found in the template, never in the filled-in text."""
    cut = template.find(SOURCE_LINE)
    return Prompt(template.format(**fields), len(template[:cut].format(**fields)) if cut >= 0 else 0, schema)


def _render(settings: Settings, template: str, subject_map: str, header: str, text: str, *, schema: str = "") -> Prompt:
    owner, agent = settings.owner.name, settings.owner.agent
    return render(template, schema=schema, owner=owner, agent=agent, subjects=subject_map, header=header, text=text)


@dataclass(frozen=True)
class Reply:
    """What one call gave: a JSON object, or why there is none.

    `failed` is the command's own failure, which says nothing about the source. An empty `failed`
    with no `value` is a reply the model got wrong.
    """

    value: dict[str, Any] | None = None
    failed: str = ""
    timed_out: bool = False


def writer(settings: Settings, source_id: str) -> Writer:
    """The first writer whose prefix starts the source id, else the default command."""
    for candidate in settings.librarian.writers:
        if source_id.startswith(candidate.prefixes):
            return candidate
    return settings.librarian.default_writer


def plain_references(text: str) -> str:
    """The text with each context reference's @ made fullwidth, so a prompt carries it as words."""
    return REFERENCE.sub("\uff20", text)


def restored_references(reply: str) -> str:
    """The reply with those references written as the source has them."""
    return PLAIN_REFERENCE.sub("@", reply)


def call(settings: Settings, command: tuple[str, ...], prompt: Prompt, *, timeout: int | None = None) -> Reply:
    timeout = settings.librarian.timeout if timeout is None else timeout
    try:
        result = subprocess.run(
            command,
            input=plain_references(prompt.text),
            env={**os.environ, STABLE_ENV: str(prompt.stable), SCHEMA_ENV: prompt.schema},
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return Reply(failed=f"timed out after {timeout} seconds", timed_out=True)
    except OSError as error:
        return Reply(failed=" ".join(str(error).split()))
    if result.returncode != 0:
        return Reply(failed=" ".join(result.stderr.split())[-200:] or f"exit {result.returncode}")
    stdout = restored_references(result.stdout)
    start, end = stdout.find("{"), stdout.rfind("}")
    try:
        reply = json.loads(stdout[start : end + 1]) if 0 <= start < end else None
    except ValueError:
        # A model that corrects itself replies twice; the last whole object is its answer.
        reply = _last_object(stdout)
    return Reply(reply if isinstance(reply, dict) else None)


def command_failure(replies: Sequence[Reply]) -> str:
    if any(reply.timed_out for reply in replies):
        return ""
    return next((reply.failed for reply in replies if reply.failed), "")


_ReadResult = tuple[Writer, list[Reply], bool | None]


@dataclass(frozen=True)
class ReadRequest:
    writer: Writer
    prompts: list[Prompt]
    judge_family: str = ""


def _after_replies(
    pending: list[Future[Reply]], ready: Callable[[list[Reply]], None], outcome: Future[_ReadResult]
) -> None:
    """Continue once every part has answered, without occupying a writer worker to wait."""
    remaining = len(pending)
    lock = Lock()

    def part_done(_: Future[Reply]) -> None:
        nonlocal remaining
        with lock:
            remaining -= 1
            if remaining:
                return
        try:
            ready([future.result() for future in pending])
        except BaseException as error:
            outcome.set_exception(error)

    if not pending:
        ready([])
    for future in pending:
        future.add_done_callback(part_done)


class WriterPass:
    """Keep each writer's worker pool for one pass."""

    def __init__(self, settings: Settings, stack: ExitStack) -> None:
        self.settings = settings
        self.stack = stack
        default = settings.librarian.default_writer
        writers = (*settings.librarian.writers, default)
        named = {writer.name: writer for writer in writers if writer.name}
        self.fallbacks = {writer: named[writer.fallback] for writer in writers if writer.fallback}
        self.routed: Counter[Writer] = Counter()
        self.calls = 0
        self._pools: dict[Writer, ThreadPoolExecutor] = {}
        self._count_lock = Lock()

    def pool(self, writer: Writer) -> ThreadPoolExecutor:
        if writer not in self._pools:
            self._pools[writer] = self.stack.enter_context(ThreadPoolExecutor(max_workers=writer.workers))
        return self._pools[writer]

    def submit(self, writer: Writer, prompt: Prompt) -> Future[Reply]:
        return self._submit(self.pool(writer), writer, prompt)

    def _submit(self, pool: ThreadPoolExecutor, writer: Writer, prompt: Prompt) -> Future[Reply]:
        future = pool.submit(call, self.settings, writer.command, prompt)
        with self._count_lock:
            self.calls += 1
        return future

    def _read_source(self, request: ReadRequest) -> Future[_ReadResult]:
        outcome = Future[_ReadResult]()
        writer, prompts = request.writer, request.prompts
        fallback = self.fallbacks.get(writer)
        if (
            fallback
            and request.judge_family
            and (fallback.prefixes or fallback.model_family in {"", request.judge_family})
        ):
            fallback = None
        backup = (fallback, self.pool(fallback)) if fallback is not None else None

        def primary_done(replies: list[Reply]) -> None:
            if backup is None or not command_failure(replies):
                outcome.set_result((writer, replies, None))
                return
            backup_writer, backup_pool = backup

            def fallback_done(alternate: list[Reply]) -> None:
                if command_failure(alternate):
                    outcome.set_result((writer, replies, False))
                else:
                    took = not any(reply.failed or reply.timed_out for reply in alternate)
                    outcome.set_result((backup_writer, alternate, took))

            pending = [self._submit(backup_pool, backup_writer, prompt) for prompt in prompts]
            _after_replies(pending, fallback_done, outcome)

        _after_replies([self.submit(writer, prompt) for prompt in prompts], primary_done, outcome)
        return outcome

    def read(self, requests: Sequence[ReadRequest]) -> Iterator[tuple[Writer, list[Reply]]]:
        """Let calls and fallbacks run ahead while the caller settles in submission order."""
        pending = [self._read_source(request) for request in requests]
        for request, outcome in zip(requests, pending, strict=True):
            actual, replies, took = outcome.result()
            if took is not None:
                self.routed[request.writer] += int(took)
            yield actual, replies

    def blocked_writers(self) -> tuple[BlockedWriter, ...]:
        return tuple(
            BlockedWriter(writer.name or ", ".join(writer.prefixes), self.fallbacks[writer].name, count)
            for writer, count in self.routed.items()
        )


def _last_object(text: str) -> dict[str, Any] | None:
    decoder = json.JSONDecoder()
    found: dict[str, Any] | None = None
    at = text.find("{")
    while at >= 0:
        try:
            value, end = decoder.raw_decode(text, at)
        except ValueError:
            at = text.find("{", at + 1)
            continue
        if isinstance(value, dict):
            found = value
        at = text.find("{", end)
    return found


def subject_map(settings: Settings, scope: str | frozenset[str] | None = None) -> str:
    """The scoped map with reusable topics, or the complete active map for nightly."""
    return render_map(map_entries(settings, scope))


def _writer_reply(reply: dict[str, Any] | None) -> bool:
    """A usable reply is a skip, or a list of records. An empty list reads as nothing worth recording."""
    if reply is None:
        return False
    records = reply.get("records")
    if not isinstance(records, list):
        return False
    if reply.get("outcome") == "skip":
        reason = reply.get("skip_reason")
        return not records and isinstance(reason, str) and bool(reason.strip())
    return reply.get("outcome") == "records" and all(isinstance(r, dict) for r in records)


def _edit_distance(left: str, right: str) -> int:
    previous = list(range(len(right) + 1))
    for row, left_char in enumerate(left, 1):
        current = [row]
        for column, right_char in enumerate(right, 1):
            current.append(min(previous[column] + 1, current[-1] + 1, previous[column - 1] + (left_char != right_char)))
        previous = current
    return previous[-1]


def _repair_subject_id(uid: str, subject_ids: Collection[str]) -> str:
    # A reply can carry a subject that is not text; publish refuses it as it always has.
    if not isinstance(uid, str) or uid in subject_ids:
        return uid
    nearby: tuple[str, int] | None = None
    for candidate in subject_ids:
        if abs(len(uid) - len(candidate)) > 4:
            continue
        distance = _edit_distance(uid, candidate)
        if distance <= 4:
            if nearby is not None:
                return uid
            nearby = candidate, distance
    if nearby is not None:
        candidate, distance = nearby
        if distance <= 2:
            return candidate
    return uid


def _subject_id(uid: str, handles: dict[str, str], subject_ids: Collection[str]) -> str:
    """The full id a reply's subject names: a handle only through its own prompt's map, never guessed."""
    if uid in handles.values() or (isinstance(uid, str) and len(uid) < 26 - 4):
        return resolve(uid, handles)
    return _repair_subject_id(uid, subject_ids)


def _records(
    settings: Settings,
    source: queue.Source,
    replies: list[dict[str, Any]],
    cite: Callable[[date, str], queue.Source | None] | None = None,
    handles: Sequence[dict[str, str]] = (),
) -> tuple[list[Record], list[tuple[int, int]], tuple[Refusal, ...]]:
    # A subject omitted from the prompt can still make a typo ambiguous.
    subject_ids = subjects(settings).keys()
    records: list[Record] = []
    positions: list[tuple[int, int]] = []
    invalid: list[Refusal] = []
    for part, reply in enumerate(replies):
        for number, raw in enumerate(reply.get("records") or [], 1):
            value = {key: item for key, item in raw.items() if isinstance(item, str)}
            quote = value.get("quote", "")
            cited = source
            try:
                stated = value.get("date", "")
                day = date.fromisoformat(stated)
                if cite is not None and day.isoformat() != stated:
                    raise ValueError
            except ValueError:
                day = date.min
                invalid.append(Refusal(len(records) + 1, "bad_date"))
            else:
                if cite is not None:
                    match = cite(day, quote)
                    if match is None:
                        invalid.append(Refusal(len(records) + 1, "history_evidence"))
                    else:
                        cited = match
            records.append(
                Record(
                    _subject_id(value.get("subject", ""), handles[part] if handles else {}, subject_ids),
                    day,
                    value.get("kind", ""),
                    value.get("statement", ""),
                    quote,
                    cited.source_id,
                    cited.version,
                    raw.get("sensitive") is True,
                    value.get("topic", ""),
                )
            )
            positions.append((part, number))
    return records, positions, tuple(invalid)


def _problems(
    settings: Settings,
    records: list[Record],
    positions: list[tuple[int, int]],
    refusals: tuple[Refusal, ...],
    handles: Sequence[dict[str, str]] = (),
) -> dict[int, list[str]]:
    known = subjects(settings)
    holders = {(root, topic_key(title)): s for s in known.values() for root, title in s.topics}
    problems: dict[int, list[str]] = {}
    for refusal in refusals:
        part, number = positions[refusal.position - 1]
        shown = handles[part] if handles else {}
        reason = REASONS.get(refusal.code, refusal.code)
        if refusal.code == "topic_taken":
            record = records[refusal.position - 1]
            holder = holders[(record.subject, topic_key(record.topic))]
            reason = reason.format(id=shown.get(holder.uid, holder.uid), title=holder.title, scope=holder.scope)
        elif refusal.code == "person_not_named":
            uid = records[refusal.position - 1].subject
            subject = known.get(uid)
            reason = reason.format(title=subject.title if subject is not None else uid)
        elif refusal.code == "person_namesake_in_source":
            people = (f"{shown.get(person.uid, person.uid)} ({person.title})" for person in refusal.namesakes)
            reason = reason.format(people=", ".join(people))
        problems.setdefault(part, []).append(f"- record {number}: {reason}")
    return problems


LOCK_FD_ENV = "HUB_LIBRARIAN_LOCK_FD"


def _holds(value: str, path: Path) -> bool:
    """Whether the inherited descriptor is the lock file and holds its lock.

    Locking again through the holder's own descriptor succeeds; any other holder refuses. The
    lock is never released here: the descriptor is shared with the holder.
    """
    try:
        descriptor = int(value)
        if not os.path.samestat(os.fstat(descriptor), os.stat(path)):
            return False
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except (ValueError, OSError):
        return False
    return True


@contextmanager
def one_pass(settings: Settings, *, dry_run: bool = False) -> Iterator[bool]:
    """One librarian pass at a time: a second one finds the lock held and does nothing.

    A nightly pass that overlapped an intake could move its marker past a source that was still landing.
    A caller that holds the lock across several steps passes its open descriptor in `LOCK_FD_ENV`;
    the pass then runs under that holder and leaves the lock to it.
    """
    path = settings.state / "librarian.lock"
    if LOCK_FD_ENV in os.environ:
        yield _holds(os.environ[LOCK_FD_ENV], path)
        return
    if not dry_run:
        settings.state.mkdir(parents=True, exist_ok=True)
    try:
        lock = path.open("rb" if dry_run else "a+b")
    except FileNotFoundError:
        if not dry_run:
            raise
        yield True
        return
    with lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        yield True


def _reread_parts(pieces: list[str], previous: list[Filing], limit: int) -> tuple[list[list[Filing]], list[Filing]]:
    """Assign each filing once, adding a bounded source excerpt when its quote crosses a cut."""
    if len(pieces) == 1:
        return [previous], []
    filed: list[list[Filing]] = [[] for _ in pieces]
    if not previous:
        return filed, []
    normalized = [normalize_quote(piece) for piece in pieces]
    # A changed part size or a quote spanning a heading can put an old quote across a cut.
    half = limit // 2
    windows = [left[-half:] + right[: limit - half] for left, right in pairwise(pieces)] if half else []
    boundary = [(window, normalize_quote(window)) for window in windows]
    unplaced: list[Filing] = []
    for entry in previous:
        quote = normalize_quote(line_quote(entry.line) or "")
        at = next((i for i, text in enumerate(normalized) if quote and quote in text), None)
        if at is None:
            window = next((window for window, text in boundary if quote and quote in text), None)
            if window is not None:
                at = len(pieces)
                pieces.append(window)
                normalized.append(normalize_quote(window))
                filed.append([])
        if at is None:
            if entry.doubted:
                unplaced.append(entry)
        else:
            filed[at].append(entry)
    return filed, unplaced


def filing_list(prompt: Prompt, title: str, entries: Sequence[Filing], handles: dict[str, str] | None = None) -> Prompt:
    if not entries:
        return prompt
    lines = "\n".join(
        f"{entry.identifier} | {(handles or {}).get(uid := entry.path.parent.parent.name, uid)}: {entry.line}"
        for entry in entries
    )
    return prompt.extended(f"\n\n{title}\n{lines}")


def document_before(
    settings: Settings, db: sqlite3.Connection, source: queue.Source
) -> tuple[str | None, list[Filing]]:
    earlier, citations = versions.document_history(settings, db, source)
    if not citations:
        return earlier, []
    return earlier, [
        Filing(path, line, filing_id(settings, path, line), None, False)
        for path, line, citation in cited_lines(settings)
        if citation in citations
    ]


def document_revision(prompt: Prompt, replaced: str, records: Sequence[Filing], handles: dict[str, str]) -> Prompt:
    if replaced:
        prompt = prompt.extended(
            "\n\n"
            "The earlier wording of the marked parts comes next, so you can tell what is new. A fact it already "
            "states in the same sense was there before and needs no record now, even when no record lists it. A "
            "change in its certainty, condition or agreement is a change. Never quote from the earlier wording.\n"
            + replaced
        )
    if records:
        prompt = prompt.extended(
            "\n\n"
            "This document was read before, in an earlier version. The records filed from it then are listed "
            "below and stay in the hub as they are, so never record one of them again in new words. Write a "
            "record only for what this version adds or changes: a fact none of them states, or one whose "
            "date, number, person, status, condition or certainty is now different, such as a proposal that "
            "is now agreed. State what it is now. A listed record on the same matter does not cover a new "
            "fact about that matter. A new date on the document alone is no change, and the NEW marks can "
            "also cover text that was only moved or reworded. When nothing was added or changed, the outcome "
            "is skip."
        )
        prompt = filing_list(
            prompt,
            "Records already filed from this document",
            records,
            handles,
        )
    return prompt


def _prompts(
    settings: Settings,
    db: sqlite3.Connection,
    source: queue.Source,
    template: str,
    maps: dict[str, list[MapEntry]],
    previous: list[tuple[Path, str]],
    *,
    owner_corrections: Sequence[corrections.Correction] = (),
    supplement: str = "",
    capture: Capture | None = None,
) -> list[IntakePart]:
    """Build part prompts from captured bytes or a queued version."""
    rereading = source.rereading
    document = source.family == queue.DOCUMENT_TEXT
    if capture is not None:
        body = capture.content.decode("utf-8")
    elif document or rereading:
        body = versions.cited_text(settings, source)
        if body is None:
            publish(settings, db, source, [], invalid=(Refusal(1, "source_missing"),))
            return []
    else:
        try:
            path = queue.source_path(settings, source.path)
            changed = queue.file_version(path) != source.version
            body = path.read_text(encoding="utf-8", errors="replace")
        except (OSError, ValueError):
            # A file that cannot be read counts against the source, so it ends in attention, not in a loop.
            publish(settings, db, source, [], invalid=(Refusal(1, "source_missing"),))
            return []
        if changed:
            # These bytes are gone; the adapter queues the file's new version on its own.
            skip(settings, db, source, queue.UNREAD, now=datetime.now(UTC))
            return []
    if document:
        # One call holds the whole document, so its limit on records is the document's and not a part's.
        pieces = [body]
        template = _template(settings, "writer", document=True)
    else:
        pieces = parts(body, settings.librarian.part_chars)
    if document:
        earlier, records = document_before(settings, db, source)
        if rereading and previous:
            # Its own records can rest on any line, so they are checked against the text without marks.
            earlier = None
    else:
        earlier = None if rereading or capture is not None else versions.read_before(settings, db, source)
        records = []
    replaced = ""
    if earlier is not None:
        # A later version is sent whole, so the new part is read in its context, and only the
        # parts that hold something new are called.
        flags = versions.new_lines(earlier, "".join(pieces))
        if flags is None and not rereading:
            skip(settings, db, source, queue.NOTHING_NEW, now=datetime.now(UTC))
            return []
        if flags is not None:
            if document:
                replaced = versions.replaced_text(earlier, "".join(pieces))
            pieces = versions.mark_parts(pieces, flags)
    if source.scope not in maps:
        maps[source.scope] = map_entries(settings, source.scope)
    entries = maps[source.scope]
    contacts = participant_keys(body)
    keys = (*source.keys, *contacts) if settings.librarian.people_in_map == "keyed" else None
    offered, handles = handle_map(entries, keys, template=template)
    context = source.context
    if contacts and (people := participant_context(entries, contacts, handles)):
        context += f"\npeople in this conversation: {people}"
    filings: list[list[Filing]] = [[] for _ in pieces]
    unplaced: list[Filing] = []
    barred = corrections.record_ids(owner_corrections)
    corrected: set[str] = set()
    doubts = list(source.doubts)
    checker_note = ""
    if rereading:
        previous_filings = reread_filings(settings, source, previous, datetime.now(UTC), evidence=body, barred=barred)
        corrected = {entry.identifier for entry in previous_filings if entry.identifier in barred}
        if source.recapture and not any(entry.doubted for entry in previous_filings):
            publish(settings, db, source, [], skip_reason=queue.NO_FILED_CHANGES)
            return []
        filings, unplaced = _reread_parts(pieces, previous_filings, settings.librarian.part_chars)
        if corrected:
            doubts = []
            for doubt in source.doubts:
                named = set(doubt_ids(doubt))
                if corrected.isdisjoint(named):
                    doubts.append(doubt)
                elif named - corrected:
                    doubts.append(RECORD_IDS.sub(lambda m: "[corrected record]" if m[0] in corrected else m[0], doubt))
        if (
            not corrected
            or doubts
            or any(entry.doubted and entry.identifier not in corrected for entry in previous_filings)
        ):
            judged = (
                "The owner has changed the rules above since the doubted records were filed. Judge each one by the "
                "rules as they are now. "
                if any(doubt.startswith(queue.RULES_CHANGED) for doubt in source.doubts)
                else "A doubt is a question from a checker that is often wrong, not a verdict. "
                "Change or withdraw a record only when the source clearly shows the doubt is right. "
            )
            checker_note = (
                judged + "Read the source for each doubted record. When it stands as filed, confirm it: "
                "return it exactly as filed, same subject, kind, statement and quote, with replaces set to its ID. "
                "Include replaces with the doubted record ID in each replacement. "
                "To withdraw a doubted record, omit it and name its ID and the reason in skip_reason. "
            )
    supplement += corrections.context(owner_corrections)
    prompts: list[IntakePart] = []
    for i, (text, filed) in enumerate(zip(pieces, filings, strict=True), 1):
        prompt = _render(
            settings,
            template,
            offered,
            context + (f"\npart: {i} of {len(pieces)}" if len(pieces) > 1 else ""),
            text,
            schema=WRITER_SCHEMA,
        )
        unmatched = unplaced if i == 1 else []
        corrected_here = any(entry.identifier in corrected for entry in (*filed, *unmatched))
        if rereading:
            kinds = " or ".join(
                kind for active, kind in ((corrected_here, "corrected"), (bool(checker_note), "doubted")) if active
            )
            task = [f"replacements for {kinds} records"] if kinds else []
            # History keeps only lasting facts, so its reread corrects what is filed and adds nothing.
            adds = not source.recapture and not corrected and source.history_day is None
            if adds:
                task.append("new facts that no kept record already states")
            note = (
                "\n\nReread the source text you were given. "
                "The kept records are context and will stay exactly as filed. "
            )
            if source.recapture:
                note += "This is a recapture of existing talk. "
            if task:
                note += "Return only " + " and ".join(task) + ". "
            if adds:
                note += "Use a distinct supporting quote for a new fact. "
            note += checker_note + "Return an empty list when there are no replacements or additions.\n"
            if len(pieces) > 1:
                note += "The filed lists cover this part. Return only records supported by this part.\n"
            if doubts:
                note += "\nDoubts\n" + "\n".join(f"- {doubt}" for doubt in doubts)
            prompt = prompt.extended(note)
            for title, entries in (
                ("Kept records (by subject)", [entry for entry in filed if not entry.doubted] + records),
                (
                    "Doubted records (by subject)",
                    [entry for entry in filed if entry.doubted and entry.identifier not in corrected],
                ),
                (
                    "Doubted records without a matching passage",
                    [entry for entry in unmatched if entry.identifier not in corrected],
                ),
            ):
                prompt = filing_list(prompt, title, entries, handles)
        if supplement:
            prompt = prompt.extended(supplement)
        if corrected_here:
            prompt = prompt.extended(
                "\n\nReplace each corrected record with a statement this source supports that leaves out what the "
                "owner corrected, with replaces set to its ID. To withdraw it, omit it and name its ID and the reason "
                "in skip_reason. Never return a corrected record as filed."
            )
            prompt = filing_list(
                prompt,
                "Corrected records (by subject)",
                [entry for entry in filed if entry.identifier in corrected],
                handles,
            )
            prompt = filing_list(
                prompt,
                "Corrected records without a matching passage",
                [entry for entry in unmatched if entry.identifier in corrected],
                handles,
            )
        if document:
            prompt = document_revision(prompt, replaced, () if rereading else records, handles)
        targets = frozenset(entry.identifier for entry in (*filed, *unmatched) if entry.doubted)
        prompts.append(IntakePart(prompt, targets, targets.intersection(corrected), handles))
    return prompts


def _reread_operations(
    parts: list[IntakePart], replies: list[dict[str, Any]], positions: list[tuple[int, int]]
) -> tuple[dict[int, str], dict[str, str]]:
    corrected = {identifier for part in parts for identifier in part.corrected}
    replaces: dict[int, str] = {}
    for position, (part, number) in enumerate(positions, 1):
        target = replies[part]["records"][number - 1].get("replaces")
        if isinstance(target, str) and target.strip():
            target = target.strip()
            replaces[position] = "" if target in corrected and target not in parts[part].corrected else target
    withdrawals: dict[str, str] = {}
    for part, reply in zip(parts, replies, strict=True):
        reason = reply.get("skip_reason")
        if isinstance(reason, str) and any(c.isalnum() for c in RECORD_IDS.sub("", reason)):
            named = part.targets.intersection(RECORD_IDS.findall(reason))
            if not RECORD_IDS.search(reason) and not reply.get("records") and len(part.targets) == 1:
                named = part.targets - corrected
            withdrawals.update(dict.fromkeys(named, reason.strip()))
    return replaces, withdrawals


def settle_replies(
    settings: Settings,
    db: sqlite3.Connection,
    source: queue.Source,
    prompts: list[IntakePart],
    replies: list[Reply],
    writer: Writer,
    pool: ThreadPoolExecutor,
    *,
    routing: WriterPass | None = None,
    history: HistoryBatch | None = None,
    cite: Callable[[date, str], queue.Source | None] | None = None,
    capture: Capture | None = None,
) -> tuple[Counter[str], str, PublishResult | None]:
    """Take one source from its replies to an outcome, with one retry of refused parts."""
    stats: Counter[str] = Counter()
    retried: set[int] = set()
    targeted = history is None and source.rereading
    owner = capture or corrections.read(settings, source)
    report_failure = history is not None or capture is not None or any(part.corrected for part in prompts)
    for attempt in range(2):
        timed_out = any(reply.timed_out for reply in replies)
        if failed := command_failure(replies):
            # A command failure other than a timeout leaves the queue row and attempt count unchanged.
            stats["call_failed"] += 1
            return stats, failed, None
        usable = [reply.value for reply in replies if reply.value is not None and _writer_reply(reply.value)]
        # An ordinary retry keeps returning records. Publish accounts for each doubted record on reread.
        if (
            timed_out
            or len(usable) != len(replies)
            or (not targeted and any(not usable[part].get("records") for part in retried))
        ):
            reason = "call_timeout" if timed_out else "bad_reply"
            if capture is None:
                publish(settings, db, source, [], invalid=(Refusal(1, reason),), history=history)
            stats["refused"] += 1
            return stats, reason if report_failure else "", None
        shown = [part.handles for part in prompts]
        records, positions, invalid = _records(settings, source, usable, cite, shown)
        if owner is not None:
            records = [
                replace(record, day=owner.day, sensitive=record.sensitive or owner.sensitive) for record in records
            ]
        replaces, withdrawals = _reread_operations(prompts, usable, positions) if targeted else ({}, {})
        skip_reason = None
        if not records:
            reason = next((r["skip_reason"] for r in usable if isinstance(r.get("skip_reason"), str)), "")
            skip_reason = reason.strip() or "nothing worth finding later"
        result = publish(
            settings,
            db,
            source,
            records,
            invalid=invalid,
            skip_reason=skip_reason,
            replaces=replaces,
            withdrawals=withdrawals,
            writer_family=writer.model_family,
            history=history,
            retrying_check=history is not None and attempt == 0,
            terminal=history is not None and attempt == 1,
            capture=capture,
        )
        if result.code in {"landed", "skipped"}:
            stats[result.code] += 1
            return stats, "", result if capture is not None or result.replacements is not None else None
        if result.code != "refused":
            # A failed or superseded publish leaves the queue row as it was.
            failure = result.code if result.code in {"write_failed", "wrong_branch"} else ""
            stats["write_failed"] += int(bool(failure))
            return stats, result.code if report_failure else failure, None
        stats["refused"] += 1
        if attempt == 1 or any(item.position == 0 and item.code != CORRECTED for item in result.refusals):
            reason = ",".join(dict.fromkeys(item.code for item in result.refusals))
            return stats, reason if report_failure else "", None
        problems = _problems(
            settings, records, positions, tuple(item for item in result.refusals if item.position), shown
        )
        if any(item.position == 0 for item in result.refusals):
            for part in range(len(prompts)):
                problems.setdefault(part, []).append("- " + REASONS[CORRECTED])
        again = {}
        for part, lines in problems.items():
            retry = prompts[part].prompt.extended(
                "\n\nYour last reply was rejected. Fix these and reply again in full:\n" + "\n".join(lines)
            )
            again[part] = (
                routing.submit(writer, retry)
                if routing
                else pool.submit(
                    call, settings, writer.command, retry, timeout=settings.history.timeout if history else None
                )
            )
        stats["calls"] += len(again)
        barred_positions = {item.position for item in result.refusals if item.code == CORRECTED}
        retried = {
            part
            for position, (part, _) in enumerate(positions, 1)
            if part in again and position not in barred_positions
        }
        for part, future in again.items():
            replies[part] = future.result()
    return stats, "", None


@dataclass(frozen=True)
class FiledCorrection:
    source_id: str
    records: tuple[str, ...]


@dataclass(frozen=True)
class CorrectionResult:
    code: str = ""
    correction: FiledCorrection | None = None
    replacements: dict[str, list[str]] | None = None


def _read_now(
    settings: Settings,
    db: sqlite3.Connection,
    source: queue.Source,
    prompts: list[IntakePart],
    routing: WriterPass,
    *,
    capture: Capture | None = None,
) -> tuple[str, PublishResult | None]:
    if not prompts:
        return "source_missing", None
    chosen = writer(settings, source.source_id)
    try:
        actual, replies = next(routing.read([ReadRequest(chosen, [part.prompt for part in prompts])]))
        stats, failure, result = settle_replies(
            settings, db, source, prompts, replies, actual, routing.pool(actual), routing=routing, capture=capture
        )
    except UnicodeDecodeError:
        return "bad_reply", None
    return f"call_failed: {failure}" if stats["call_failed"] else failure, result


def correct(settings: Settings, source_id: str, version: str, reasons: list[str]) -> CorrectionResult:
    named, words = corrections.reasons(reasons)
    with one_pass(settings) as free:
        if not free:
            return CorrectionResult("busy")
        with closing(queue.open_db(settings)) as db, ExitStack() as stack:
            routing = WriterPass(settings, stack)
            source = queue.reopen_target(db, source_id, version)
            if source is None:
                raise ValueError("correct: version is not queued")
            cited = queue.repair_versions(db, source)
            previous = [
                (path, line)
                for path, line, (key, filed_version) in cited_lines(settings)
                if key == source_id and filed_version in cited
            ]
            now = datetime.now(settings.timezone)
            filed = [
                Filing(path, line, identifier, parse(line, path.parent.parent.name), doubted=True)
                for path, line in previous
                if (identifier := filing_id(settings, path, line)) in named
            ]
            if set(named) != {entry.identifier for entry in filed}:
                raise ValueError("correct: name the record id for this source version")
            original = source
            if source.scope == queue.RECOVERED:
                known = subjects(settings)
                scopes = {
                    subject.scope
                    for path, _ in previous
                    if (subject := known.get(path.parent.parent.name)) is not None and subject.scope != "shared"
                }
                if len(scopes) <= 1:
                    original = replace(source, scope=next(iter(scopes), "shared"))
            sensitive = any(entry.record is not None and entry.record.sensitive for entry in filed)
            item, content = corrections.prepare(original, version, named, words, now.date(), sensitive)
            new_source = item.source
            template = _template(settings, "writer")
            standing = corrections.list_for(settings, {source_id}).get(source_id, [])
            reasons_to_repair = corrections.repair_reasons(named)
            # Commit the owner's source and records first, then register that commit and reopen the
            # original in one queue transaction before calling the writer for the original.
            if any(prior.source.source_id == new_source.source_id for prior in standing):
                queue.reopen(settings, source_id, version, reasons_to_repair)
                record_ids = tuple(
                    record_id(record)
                    for path, line, citation in cited_lines(settings)
                    if citation == (new_source.source_id, new_source.version)
                    and (record := parse(line, path.parent.parent.name)) is not None
                )
            else:
                if failure := corrections.scan(settings, new_source, content):
                    return CorrectionResult(failure)
                placement = filing_list(
                    Prompt(""),
                    "Records being corrected (context for placement only). Use them to resolve references. "
                    "File the owner's correction even when it only withdraws a claim. "
                    "Quote only the owner's words above.",
                    filed,
                ).text
                capture = Capture(
                    content,
                    item.day,
                    item.sensitive,
                    lambda: queue.reopen_row(settings, db, source_id, version, reasons_to_repair),
                )
                prompts = _prompts(settings, db, new_source, template, {}, [], capture=capture, supplement=placement)
                failure, result = _read_now(settings, db, new_source, prompts, routing, capture=capture)
                if result is None:
                    return CorrectionResult(failure)
                record_ids = result.records
                standing.append(item)
            correction = FiledCorrection(new_source.source_id, record_ids)
            pending = queue.reopen_target(db, source_id, version)
            assert pending is not None
            prompts = _prompts(settings, db, pending, template, {}, previous, owner_corrections=standing)
            failure, result = _read_now(settings, db, pending, prompts, routing)
            if result is None:
                return CorrectionResult(failure, correction)
            replacements = result.replacements or {}
            return CorrectionResult(
                correction=correction, replacements={key: replacements.get(key, []) for key in named}
            )


def intake(settings: Settings, db: sqlite3.Connection, limit: int | None = None) -> IntakeStats:
    template = _template(settings, "writer")
    if limit is not None and limit < 1:
        raise ValueError("intake.limit: must be positive")
    with one_pass(settings) as free:
        if not free:
            return IntakeStats(busy=True)
        stats: Counter[str] = Counter()
        first_failure = ""
        # One map per scope for the whole pass: every call is prepared before the first publish.
        maps: dict[str, list[MapEntry]] = {}
        with ExitStack() as stack:
            routing = WriterPass(settings, stack)
            jobs: list[tuple[queue.Source, list[IntakePart]]] = []
            document_reads.offer(settings, db)
            due = queue.due(db, limit if limit is not None else -1, other_than=documents.FAMILY)
            # A version the vault already holds records for was read before the queue was lost.
            filed = citations(settings) if due else {}
            context = corrections.list_for(settings, {source.source_id for source in due})
            previous: dict[tuple[str, str], list[tuple[Path, str]]] = {}
            repair: dict[tuple[str, str], list[tuple[Path, str]]] = {}
            for source in due:
                if source.rereading:
                    key = (source.source_id, source.version)
                    previous[key] = []
                    for version in queue.repair_versions(db, source):
                        repair[(source.source_id, version)] = previous[key]
            if repair:
                for path, line, citation in cited_lines(settings):
                    if citation in repair:
                        repair[citation].append((path, line))
            for source in due:
                key = source.source_id, source.version
                files = filed.get(key)
                owner_corrections = context.get(source.source_id, [])
                previous_lines = previous.get(key, [])
                if not source.rereading and files:
                    if settle_filed(settings, db, source, files, now=datetime.now(UTC)):
                        stats["landed"] += 1
                        continue
                    if owner_corrections and (queued := queue.get(db, *key)) and queued.rereading:
                        source = queued
                        versions_to_read = queue.repair_versions(db, source)
                        previous_lines = [
                            (path, line)
                            for path, line, (source_id, version) in cited_lines(settings)
                            if source_id == source.source_id and version in versions_to_read
                        ]
                reason = (
                    queue.AUTOMATED_NOTICE
                    if source.automated_notice
                    else queue.SETTLED_BY_CODE
                    if source.source_id.startswith(settings.librarian.settle_by_code)
                    else ""
                )
                if reason and not source.rereading:
                    result = publish(settings, db, source, [], skip_reason=reason)
                    if result.code in {"landed", "skipped", "refused"}:
                        stats[result.code] += 1
                    if result.code in {"write_failed", "wrong_branch"}:
                        stats["write_failed"] += 1
                        first_failure = first_failure or result.code
                    continue
                prompts = _prompts(
                    settings,
                    db,
                    source,
                    template,
                    maps,
                    previous_lines,
                    owner_corrections=owner_corrections,
                )
                if prompts:
                    jobs.append((source, prompts))
                elif source.recapture or source.family == queue.DOCUMENT_TEXT:
                    finished = queue.get(db, source.source_id, source.version)
                    if finished and finished.state in {"landed", "skipped"}:
                        stats[finished.state] += 1
                    elif finished and finished.attempts > source.attempts:
                        stats["refused"] += 1
            requests = [
                ReadRequest(writer(settings, source.source_id), [part.prompt for part in parts])
                for source, parts in jobs
            ]
            for (source, prompts), (actual, replies) in zip(jobs, routing.read(requests), strict=True):
                counted, failure, _ = settle_replies(
                    settings, db, source, prompts, replies, actual, routing.pool(actual), routing=routing
                )
                stats.update(counted)
                if counted["call_failed"] or counted["write_failed"]:
                    first_failure = first_failure or failure
        stats["attention"] = queue.counts(db)["attention"]
    return IntakeStats(
        routing.calls,
        stats["landed"],
        stats["skipped"],
        stats["refused"],
        stats["attention"],
        stats["call_failed"],
        stats["write_failed"],
        first_failure,
        blocked_writers=routing.blocked_writers(),
    )


def _touched(settings: Settings, db: sqlite3.Connection) -> set[tuple[str, str]]:
    marker = queue.get_marker(db, NIGHTLY_MARKER)
    since = datetime.fromisoformat(marker) if marker else None
    opened = topics.open_topics(settings, None if since else topics.ACTIVE)
    touched: set[tuple[str, str]] = set()
    for topic in opened:
        for record in topic.records:
            source = queue.get(db, record.source_id, record.version) if since else None
            if since is None or (
                source and source.state == "landed" and source.settled_at and source.settled_at > since
            ):
                touched.add((topic.root, topic_key(topic.title)))
                break
    return touched


def _night_calls(
    settings: Settings, template: str, touched: set[tuple[str, str]], flags: Mapping[str, NightFlag], shared: bool
) -> list[NightCall]:
    known = subjects(settings)
    active = topics.open_topics(settings, topics.ACTIVE)
    opened = topics.open_topics(settings)
    calls: list[NightCall] = []
    roots = {
        s.uid: s
        for s in known.values()
        if s.type == "root" and s.status == "active" and (s.scope == "shared") == shared
    }
    due: dict[tuple[str, str], list[topics.Topic]] = defaultdict(list)
    reviews: dict[tuple[str, str], list[Subject]] = defaultdict(list)
    noted: dict[topics.Topic, NightFlag] = {}
    for topic in opened:
        if topic.root not in roots:
            continue
        key = topic_key(topic.title)
        flag = flags.get(f"{topic.root}:{key}")
        if flag:
            noted[topic] = flag
            due[topic.root, flag.judge_family].append(topic)
        elif (topic.root, key) in touched:
            due[topic.root, ""].append(topic)
    flagged_subjects = sorted(
        (s for s in known.values() if s.uid in flags and s.status == "active"), key=lambda s: s.uid
    )
    for root in roots.values():
        for subject in flagged_subjects:
            if subject.scope == root.scope:
                reviews[root.uid, flags[subject.uid].judge_family].append(subject)
    offered, handles = handle_map(map_entries(settings, None), template=template)
    for root_id, family in sorted(due.keys() | reviews.keys()):
        root, pending, reviewed = roots[root_id], due[root_id, family], reviews[root_id, family]
        for start in range(0, max(1, len(pending)), 25):
            chunk = pending[start : start + 25]
            # same_work can absorb a context topic, so keep flags in their own confirmation batches.
            rest = [
                t
                for t in active
                if t.root == root_id and t not in chunk and (t not in noted or noted[t].judge_family == family)
            ]
            numbered = {f"T{i}": t for i, t in enumerate([*chunk, *rest], 1)}
            lines = ["Topics marked DECIDE"] if chunk else []
            for number, topic in numbered.items():
                if rest and topic is rest[0]:
                    lines.append("\nOther open topics under this root")
                days = sorted({r.day for r in topic.records})
                line = (
                    f"{number} | {topic.title} | {len(topic.records)} records from {topic.sources} sources on "
                    f"{topic.days} days, {days[0]} to {days[-1]}"
                )
                if topic in chunk:
                    anywhere = topics.source_scopes(settings, known, [topic]) == {"shared"}
                    line += f" | may go to: {'any scope' if anywhere else 'this scope or shared'} | DECIDE"
                lines.append(line)
                if topic in chunk and topic in noted:
                    lines.append(f"    second reader: {noted[topic].reason}")
                for record in topic.records[-6:] if topic in chunk else topic.records[-2:]:
                    lines.append(f"    - {record.day} [{record.kind}] {record.statement}")
            shown: dict[str, str] = {}
            if start == 0 and reviewed:
                lines.append("\nSubjects marked REVIEW")
                for i, subject in enumerate(reviewed, 1):
                    records = reader.timeline(settings, subject.uid, date.min, date.max)
                    span = f"{records[0].day} to {records[-1].day}" if records else "no dates"
                    lines.append(
                        f"S{i} | {handles.get(subject.uid, subject.uid)} | {subject.scope} | {subject.title} | "
                        f"{subject.about} | {len(records)} records "
                        f"from {len({r.source_id for r in records})} sources, {span} | REVIEW"
                    )
                    lines.append(f"    second reader: {flags[subject.uid].reason}")
                    spread = records if len(records) <= 12 else [records[i * len(records) // 12] for i in range(12)]
                    for record in spread:
                        lines.append(f"    - {record.day} [{record.kind}] {record.statement}")
                    shown[f"S{i}"] = subject.uid
            prompt = _render(settings, template, offered, f"Root: {root.title} (scope {root.scope})", "\n".join(lines))
            calls.append(
                NightCall(
                    prompt,
                    root_id,
                    numbered,
                    tuple(n for n, t in numbered.items() if t in chunk),
                    shown,
                    handles,
                    family,
                )
            )
    return calls


def _usable(call: NightCall, reply: dict[str, Any] | None) -> tuple[list[dict[str, Any]], list[dict[str, Any]]] | None:
    """The decisions and reviews of a reply that can be applied, or None when it has neither list.

    Failure is per item: a row that names nothing in the call, repeats one or is malformed is dropped,
    and a topic left without a decision stays due.
    """
    if reply is None or not isinstance(reply.get("decisions"), list):
        return None
    kept: list[list[dict[str, Any]]] = []
    for field, key, expected, outcomes in (
        ("decisions", "topic", set(call.due), {"join", "subject", "party", "wait"}),
        ("reviews", "subject", set(call.reviews), {"keep", "fold"}),
    ):
        rows: list[dict[str, Any]] = []
        seen: set[str] = set()
        for row in reply.get(field) or []:
            if not isinstance(row, dict) or row.get(key) not in expected or row[key] in seen:
                continue
            if row.get("outcome") not in outcomes:
                continue
            if any(
                row.get(k) is not None and not isinstance(row[k], str)
                for k in ("subject_id", "title", "about", "kind", "scope")
            ):
                continue
            row["subject_id"] = resolve(row.get("subject_id"), call.handles)
            same = row.get("same_work") or []
            row["same_work"] = (
                [n for n in same if isinstance(n, str) and n in call.topics] if isinstance(same, list) else []
            )
            seen.add(row[key])
            rows.append(row)
        kept.append(rows)
    # A reply that decides nothing it was asked is a failed call, so its topics are asked again.
    if (call.due and not kept[0]) or (not call.due and call.reviews and not kept[1]):
        return None
    return kept[0], kept[1]


def _apply(
    settings: Settings, call: NightCall, decisions: list[dict[str, Any]], reviews: list[dict[str, Any]]
) -> tuple[Counter[str], set[str]]:
    results: Counter[str] = Counter()
    answered = {decision["topic"] for decision in decisions}
    for decision in decisions:
        outcome, number = decision["outcome"], decision["topic"]
        if outcome == "wait":
            code = "wait"
        elif outcome == "join" and not decision.get("subject_id"):
            code = "unknown_subject"
        else:
            numbers: list[str] = list(dict.fromkeys([number, *(decision.get("same_work") or [])]))
            growth = topics.Growth(
                tuple((call.root, call.topics[n].title) for n in numbers),
                into=decision.get("subject_id") or "" if outcome == "join" else "",
                title=decision.get("title") or "",
                about=decision.get("about") or "",
                kind=decision.get("kind") or "project",
                scope=decision.get("scope") or "" if outcome == "subject" else "",
                party=outcome == "party",
            )
            grown = topics.grow(settings, growth)
            if grown.code == "unknown_topic" and len(growth.topics) > 1:
                grown = topics.grow(settings, replace(growth, topics=growth.topics[:1]))
            elif grown.code == "grown":
                answered.update(numbers)
            code = grown.code
        results[f"{outcome}:{code}"] += 1
    for review in reviews:
        outcome = review["outcome"]
        code = (
            topics.fold(settings, call.reviews[review["subject"]], review.get("subject_id") or "").code
            if outcome == "fold"
            else "keep"
        )
        results[f"{outcome}:{code}"] += 1
    return results, answered


def _night_writer(settings: Settings, judge_family: str) -> Writer | None:
    default = settings.librarian.default_writer
    if not judge_family:
        return default
    for writer in (default, *settings.librarian.writers):
        if not writer.prefixes and writer.command and writer.model_family and writer.model_family != judge_family:
            return writer
    sample = settings.sample
    for judge in (*sample.judges, Judge(sample.model_family, sample.command)):
        if judge.command and judge.model_family and judge.model_family != judge_family:
            return Writer((), judge.command, default.workers, judge.model_family)
    return None


def nightly(settings: Settings, db: sqlite3.Connection, flags: Mapping[str, NightFlag] | None = None) -> NightlyStats:
    template = _template(settings, "nightly")
    flags = flags or {}
    with one_pass(settings) as free:
        if not free:
            return NightlyStats(0, 0, {}, busy=True)
        started = datetime.now(UTC)
        touched = _touched(settings, db)
        calls, failed, first_failure = 0, 0, ""
        results: Counter[str] = Counter()
        decided: set[str] = set()
        omissions: list[set[str]] = []
        with ExitStack() as stack:
            routing = WriterPass(settings, stack)
            for shared in (False, True):
                batch: list[NightCall] = []
                requests: list[ReadRequest] = []
                for night in _night_calls(settings, template, touched, flags, shared):
                    calls += 1
                    writer = _night_writer(settings, night.judge_family)
                    if writer is None:
                        failed += 1
                        first_failure = (
                            first_failure or f"no confirmation command outside model family {night.judge_family}"
                        )
                        continue
                    batch.append(night)
                    requests.append(ReadRequest(writer, [night.prompt], night.judge_family))
                replies = routing.read(requests)
                for night, (_, (reply,)) in zip(batch, replies, strict=True):
                    usable = _usable(night, reply.value)
                    if usable is None:
                        failed += 1
                        first_failure = first_failure or reply.failed or "a reply was not the JSON object asked for"
                        continue
                    decisions, reviews = usable
                    applied, answered = _apply(settings, night, decisions, reviews)
                    results.update(applied)
                    # A decision the hub could not write is asked again: the marker stays where it is.
                    unwritten = [key for key in applied if key.endswith((":write_failed", ":wrong_branch"))]
                    if unwritten:
                        failed += 1
                        first_failure = first_failure or f"a decision could not be written ({unwritten[0]})"
                        continue
                    decided.update(f"{night.root}:{topic_key(night.topics[number].title)}" for number in answered)
                    decided.update(night.reviews[row["subject"]] for row in reviews)
                    due = {f"{night.root}:{topic_key(night.topics[number].title)}" for number in night.due}
                    # Omitted flags stay pending with the caller. Unflagged topics still need the touched window.
                    if missing := due - decided - flags.keys():
                        omissions.append(missing)
        # A later call can absorb a topic that an earlier call omitted.
        if incomplete := sum(bool(missing - decided) for missing in omissions):
            failed += incomplete
            first_failure = first_failure or "a reply omitted decisions for due topics"
        activity.refresh_map(settings)
        if not failed:
            queue.set_marker(db, NIGHTLY_MARKER, queue.utc_iso(started))
    return NightlyStats(
        calls,
        failed,
        dict(results),
        first_failure,
        decided=frozenset(decided),
        blocked_writers=routing.blocked_writers(),
    )


def read_flags(path: Path) -> dict[str, NightFlag]:
    values = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(values, dict):
        raise ValueError("nightly.flags: expected an object mapping subject ids or topics to flag objects")
    flags: dict[str, NightFlag] = {}
    for uid, value in values.items():
        if not isinstance(value, dict) or not isinstance(reason := value.get("reason"), str):
            raise ValueError(f"nightly.flags: {uid} needs a flag object with a reason")
        proposal = value.get("proposal", "")
        if not isinstance(proposal, str):
            raise ValueError(f"nightly.flags: {uid} needs a subject id for the proposal")
        flags[uid] = NightFlag(f"Proposes {proposal}. {reason}" if proposal else reason)
    return flags
