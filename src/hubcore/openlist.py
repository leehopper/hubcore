"""Read new messages against the open ledger and publish their edits with the read cursors."""

from __future__ import annotations

import fcntl
import hashlib
import json
import re
import sqlite3
import sys
import unicodedata
from collections import Counter, deque
from collections.abc import Callable, Iterable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, date, datetime, time, timedelta, tzinfo
from itertools import groupby, islice
from pathlib import Path
from string import Formatter
from time import monotonic, sleep
from typing import Any, Literal, TypeGuard, TypeVar

from hubcore import briefs, index, librarian, queue, reader, versions
from hubcore.layout import header_fields
from hubcore.publish import repository_branch, write_commit
from hubcore.records import normalize_quote, normalize_text
from hubcore.rundown_report import FAMILY as RUNDOWNS
from hubcore.rundown_report import RECEIPT_TIME, parse_report
from hubcore.settings import OpenList, OpenReader, Settings

KINDS = ("owes", "waiting", "coming", "wants")
LOOK_OUTCOMES = ("settled", "moved", "brought", "let_go", "could_not_look")
LOCKED_CLOSURES = {"looked_settled": "settled_with_proof", "owner_closed": "owner_closed"}
CONTEXT_LINES = 40
CHECK_CONTEXT_LINES = 12
LOOK_CHUNK_SIZE = 25
LOOK_LOCK_WAIT_SECONDS = 30 * 60
CLOSED_DAYS = 30
CHECK_CALL_FAILURES = {"check_reader_failed", "check_timeout"}
LOOK_DAYS = 14
FIRST_LOOK_LIMIT = 12
CLOSE_REASONS = ("done", "cancelled", "not_owners", "replaced")
MOVES = ("owner", "other")
WEEK_DAYS = 7
NEW_DAYS = 3
VIEW_TITLES = {
    "overdue": "Overdue",
    "week": f"Due in the next {WEEK_DAYS} days",
    "new": f"New in the last {NEW_DAYS} days",
    "later": "Later",
    "undated": "Undated",
    "older": "Older",
    "wishes": "Wishes",
}
URGENT = ("overdue", "week", "new")
MESSAGE_LINK = re.compile(r"\r?\n(?:to: [^\r\n]*\r?\n)?(?:cc: [^\r\n]*\r?\n)?link: ([^\r\n]+)")
MESSAGE_HEADING = re.compile(
    r"^\*\*(?:.*\*\* — (?P<sent>\d{4}-\d{2}-\d{2}T\S+)"
    r"|.* — (?P<bold_sent>\d{4}-\d{2}-\d{2}T[^\s*]+)(?: · edited \S+)?\*\*)\r?$",
    re.M,
)
MEETING_TITLE = "# Transcript for: "
MEETING_TURN = re.compile(r"^### ([^\r\n]+)\r?$", re.M)
MEETING_UNNAMED = re.compile(r"Speaker[\s_]*\d+|Unattributed", re.I)
TEXT_TIME = re.compile(r"^((?:[01]\d|2[0-3]):[0-5]\d(?::[0-5]\d(?:\.\d{1,6})?)?) ")
WITHHELD_ATTACHMENTS = re.compile(rf"\r?\n\r?\n---\r?\n\r?\n{re.escape(versions.MAIL_ATTACHMENTS_WITHHELD)}\r?\n")
REPLY_BLOCK = re.compile(
    r"^[ \t]*(?:On\s+(?:[^\n]+\n[ \t]*(?!\n)){0,6}?[^\n]*\bwrote:[ \t]*$"
    r"|-{2,}[ \t]*(?:Original Message|Forwarded message)[ \t]*-{2,}[ \t]*$)",
    re.M | re.I,
)
RULE_HEADING = re.compile(r"^## ([A-Za-z][A-Za-z0-9_-]*)[ \t]*$", re.M)
Conversation = tuple[str, str]
OWNER_CONVERSATION: Conversation = ("owner", "")
Position = tuple[str, int]
Writer = Callable[[Settings, dict[Path, bytes], str], None]


@dataclass(frozen=True)
class Mark:
    action: str
    on: str
    note: str = ""


@dataclass(frozen=True)
class Look:
    at: str
    outcome: str
    where: str
    quote: str = ""
    proves: str = ""
    next_look: str = ""
    rule: str = ""


@dataclass(frozen=True)
class Contest:
    citation: str
    day: str
    quote: str
    sent: str
    origin: Literal["reader", "look", "said"] = "reader"
    reopen_words: str = ""


@dataclass(frozen=True)
class Evidence:
    id: str
    origin: str
    conversation: Conversation
    title: str
    citation: str
    path: str
    sent: str
    quote: str


@dataclass(frozen=True)
class Item:
    id: str
    kind: str
    statement: str
    people: tuple[str, ...]
    due: str
    lapses: bool
    sensitive: bool
    asked: str
    state: str
    evidence: tuple[Evidence, ...]
    marks: tuple[Mark, ...] = ()
    closed_on: str = ""
    joined_into: str = ""
    move: str = ""
    why: str = ""
    closed_at: str = ""
    close_evidence: str = ""
    reopened_at: str = ""
    blocked_quotes: tuple[str, ...] = ()
    opening_quote: str = ""
    looks: tuple[Look, ...] = ()
    contest: Contest | None = None
    lists: tuple[str, ...] = ()


@dataclass(frozen=True)
class Cursor:
    position: Position = ("", 0)
    # A read can finish before the rest of this conversation's new messages can be read.
    # Keep those message keys until the whole source snapshot can become the baseline.
    # Meetings keep their keys across versions because a transcript correction can restore old words.
    processed: tuple[str, ...] = ()
    start: str = ""


@dataclass
class Ledger:
    written_at: str = ""
    items: dict[str, Item] = field(default_factory=dict)
    cursors: dict[Conversation, Cursor] = field(default_factory=dict)
    splits: set[tuple[str, str]] = field(default_factory=set)
    looked: dict[str, tuple[str, ...]] = field(default_factory=dict)

    def copy(self) -> Ledger:
        return replace(
            self,
            items=self.items.copy(),
            cursors=self.cursors.copy(),
            splits=self.splits.copy(),
            looked=self.looked.copy(),
        )

    def resolve(self, item_id: str) -> Item | None:
        item = self.items.get(item_id)
        while item is not None and item.joined_into:
            item = self.items[item.joined_into]
        return item

    def groups(self) -> dict[str, list[Item]]:
        groups: dict[str, list[Item]] = {}
        for item in self.items.values():
            root = self.resolve(item.id)
            if root is not None:
                groups.setdefault(root.id, []).append(item)
        return groups


@dataclass(frozen=True)
class ViewEntry:
    item: Item
    view: str | None
    day: str
    kept_on: str = ""


@dataclass(frozen=True)
class ViewSelection:
    today: date
    timezone: tzinfo
    views: tuple[str, ...]
    readers: dict[str, list[ViewEntry]]
    kept: list[ViewEntry] | None = None
    brought: list[ViewEntry] | None = None
    list_name: str | None = None
    by_id: bool = False


@dataclass(frozen=True)
class DueEntry:
    id: str
    kind: str
    statement: str
    due: str
    people: tuple[str, ...]
    latest_look: str
    reason: str
    sensitive: bool
    contest: Contest | None = None
    # Days since the last new words, once the line is past the quiet window.
    quiet_days: int = 0


@dataclass(frozen=True)
class Filing:
    source: queue.Source
    position: Position
    day: str


@dataclass(frozen=True)
class Pending:
    conversation: Conversation
    since: str
    position: Position
    start: str
    latest: dict[str, Filing]
    previous: dict[str, Filing]


@dataclass(frozen=True)
class Waiting:
    since: datetime
    cause: Literal["calls_failing", "failing", "not_run", "not_reached"]
    cause_since: datetime
    detail: str = ""


@dataclass(frozen=True)
class Message:
    key: str
    source: queue.Source
    title: str
    sent: str
    day: str
    text: str
    own_words: tuple[str, ...]
    authored: str
    preceding: str = ""
    turn: int | None = None


@dataclass(frozen=True)
class Batch:
    conversation: Conversation
    context: str
    messages: tuple[Message, ...]


@dataclass(frozen=True)
class Event:
    item_id: str
    operation: str
    why: str
    source_version: str
    sent: str
    quote: str
    reader: str
    at: str
    conversation: Conversation | None = None
    applied: bool = False
    reason: str = ""


@dataclass(frozen=True)
class Proposal:
    event: Event
    message: Message | None = None
    fields: dict[str, Any] = field(default_factory=dict)
    correction: str = ""


@dataclass(frozen=True)
class Usage:
    """One model call. Only the final reader or fallback reply for a read sets completed_read."""

    read: str
    sent: str
    reader: str
    route: Literal["reader", "fallback", "check"]
    at: str
    input_chars: int | None = None
    input_tokens: int | None = None
    completed_read: bool = False
    failure: str = ""


@dataclass(frozen=True)
class Read:
    proposals: tuple[Proposal, ...] = ()
    failure: str = ""
    retried: bool = False
    dropped: int = 0
    usage: tuple[Usage, ...] = ()
    check_failures: tuple[tuple[Conversation, str], ...] = ()


@dataclass(frozen=True)
class Stats:
    rewritten: int = 0
    retried: int = 0
    dropped: int = 0
    fallback: int = 0
    failures: tuple[tuple[str, str], ...] = ()
    usage: tuple[Usage, ...] = ()
    joined: int = 0
    looked: int = 0


def _day(value: object) -> bool:
    if not isinstance(value, str):
        return False
    try:
        return date.fromisoformat(value).isoformat() == value
    except ValueError:
        return False


def _conversation(family: str, source_id: str) -> tuple[Conversation, str]:
    name, _, day = source_id.rpartition(":")
    return ((family, name), day) if name and _day(day) else ((family, source_id), "")


def _options(settings: Settings) -> OpenList:
    if settings.open is None:
        raise ValueError("open: configure [open] in settings")
    return settings.open


def _rules(config: OpenList) -> str:
    if config.rules_prompt is None:
        return ""
    try:
        text = config.rules_prompt.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as error:
        raise ValueError(
            f"open.rules_prompt: cannot read {str(config.rules_prompt)!r} ({type(error).__name__})"
        ) from error
    intro, *parts = RULE_HEADING.split(text)
    blocks: dict[str, str] = {}
    for rule_id, body in zip(parts[::2], parts[1::2], strict=True):
        if rule_id in blocks:
            print(f"open.rules_prompt: duplicate rule id {rule_id}", file=sys.stderr)
        else:
            blocks[rule_id] = body
    return intro + "".join(f"## {rule_id}{body}" for rule_id, body in blocks.items())


def _key(*parts: str) -> str:
    return hashlib.sha256(json.dumps(parts).encode()).hexdigest()[:24]


def _json(value: object) -> bytes:
    return (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode()


def _ledger_path(settings: Settings, lane: str) -> Path:
    return settings.root / ".open-ledgers" / f"{lane}.json"


def _load(path: Path) -> Ledger:
    try:
        raw = json.loads(path.read_bytes())
    except FileNotFoundError:
        return Ledger()
    items = {}
    for row in raw["items"]:
        row["people"] = tuple(row["people"])
        for evidence in row["evidence"]:
            evidence["conversation"] = tuple(evidence["conversation"])
        row["evidence"] = tuple(Evidence(**evidence) for evidence in row["evidence"])
        row["marks"] = tuple(Mark(**mark) for mark in row["marks"])
        row["looks"] = tuple(Look(**look) for look in row.get("looks", ()))
        row["lists"] = tuple(row.get("lists", ()))
        if contest := row.get("contest"):
            row["contest"] = Contest(**contest)
        row["blocked_quotes"] = tuple(normalize_quote(q) for q in row.get("blocked_quotes", ()))
        row.setdefault("move", "other" if row["kind"] == "waiting" else "owner")
        if row["state"] == "closed" and "why" not in row:
            row["why"] = "owner_closed" if any(mark.action == "close" for mark in row["marks"]) else "done"
            row["closed_at"] = raw["written_at"]
            row["close_evidence"] = max(row["evidence"], key=lambda e: e.sent).id if row["evidence"] else ""
        items[row["id"]] = Item(**row)
    if any(not item.opening_quote for item in items.values()):
        openings: dict[tuple[str, str], str] = {}
        for item in items.values():
            for evidence in item.evidence:
                openings.setdefault((evidence.origin, evidence.sent), evidence.quote)
        for key, item in items.items():
            if not item.opening_quote:
                quote = openings.get((key, item.asked)) or next(
                    (evidence.quote for evidence in item.evidence if evidence.sent == item.asked),
                    "",
                )
                items[key] = replace(item, opening_quote=quote)
    cursors = {
        (row["conversation"][0], row["conversation"][1]): Cursor(
            tuple(row["position"]), tuple(row["processed"]), row["start"]
        )
        for row in raw["cursors"]
    }
    return Ledger(
        raw["written_at"],
        items,
        cursors,
        {tuple(pair) for pair in raw["splits"]},
        {key: tuple(messages) for key, messages in raw.get("looked", {}).items()},
    )


def _dump(ledger: Ledger) -> bytes:
    return _json(
        {
            "written_at": ledger.written_at,
            "items": [asdict(item) for item in ledger.items.values()],
            "cursors": [
                {"conversation": conversation, **asdict(cursor)}
                for conversation, cursor in sorted(ledger.cursors.items())
            ],
            "splits": sorted(ledger.splits),
            "looked": ledger.looked,
        }
    )


def _ledgers(settings: Settings, now: datetime) -> dict[str, Ledger]:
    cutoff = queue.utc_iso(now)
    lanes = ("primary", "second") if _options(settings).second else ("primary",)
    ledgers = {lane: _load(_ledger_path(settings, lane)) for lane in lanes}
    return {lane: ledger if ledger.written_at <= cutoff else Ledger() for lane, ledger in ledgers.items()}


@contextmanager
def _lock(settings: Settings, *, shared: bool = False) -> Iterator[None]:
    with (settings.state / "publish.lock").open("a+b") as lock:
        fcntl.flock(lock, fcntl.LOCK_SH if shared else fcntl.LOCK_EX)
        yield


def _filings(settings: Settings, db: sqlite3.Connection, now: datetime) -> Iterator[tuple[Conversation, Filing]]:
    config = _options(settings)
    today = now.astimezone(settings.timezone).date().isoformat()
    for row in db.execute(
        "SELECT rowid, source_id, version, family, path, scope, seen_at FROM source_versions "
        f"WHERE family IN ({','.join('?' for _ in config.families)}) AND seen_at <= ? ORDER BY seen_at, rowid",
        (*config.families, queue.utc_iso(now)),
    ):
        conversation, day = _conversation(row["family"], row["source_id"])
        if day > today:
            continue
        seen = row["seen_at"]
        position = (seen, row["rowid"])
        source = queue.Source(
            row["source_id"], row["version"], row["family"], row["path"], row["scope"], datetime.fromisoformat(seen)
        )
        yield conversation, Filing(source, position, day)


def _pending(settings: Settings, db: sqlite3.Connection, now: datetime, ledger: Ledger) -> list[Pending]:
    config = _options(settings)
    today = now.astimezone(settings.timezone).date()
    first = (today - timedelta(days=config.first_days - 1)).isoformat()
    latest: dict[Conversation, dict[str, Filing]] = {}
    previous: dict[Conversation, dict[str, Filing]] = {}
    waiting: dict[Conversation, str] = {}
    for conversation, filing in _filings(settings, db, now):
        day, position, source = filing.day, filing.position, filing.source
        cursor = ledger.cursors.get(conversation, Cursor())
        start = cursor.start or first
        seen = position[0]
        latest.setdefault(conversation, {})[source.source_id] = filing
        if position <= cursor.position:
            previous.setdefault(conversation, {})[source.source_id] = filing
        # A capture before the read window cannot contain a message in it.
        elif (
            cursor.position[0]
            or day >= start
            or (not day and (conversation in ledger.cursors or _local_day(settings.timezone, seen) >= start))
        ):
            waiting.setdefault(conversation, seen)

    result = []
    for conversation, since in waiting.items():
        filings = latest[conversation]
        cursor = ledger.cursors.get(conversation, Cursor())
        start = "" if cursor.position[0] else cursor.start or first
        meeting = conversation[0] == "meeting"
        if meeting or (start and not any(filing.day >= start for filing in filings.values())):
            whole = [filing for filing in filings.values() if not filing.day]
            if not any(_recent(settings, filing, start, today.isoformat()) for filing in whole):
                continue
            if meeting or (conversation not in ledger.cursors and all(not filing.day for filing in filings.values())):
                since = max(filings.values(), key=lambda filing: filing.position).position[0]
        result.append(
            Pending(
                conversation,
                since,
                max(f.position for f in filings.values()),
                start,
                filings,
                previous.get(conversation, {}),
            )
        )
    return sorted(result, key=lambda pending: (pending.since, pending.conversation))


def _recent(settings: Settings, filing: Filing, first: str, last: str) -> bool:
    filed = versions.cited_text(settings, filing.source)
    if filed is None:
        return True
    body = versions.body(filed)
    if filing.source.family == "meeting":
        fields = header_fields(filed)
        if not _named_meeting_transcript(fields, body):
            return False
        sent = _meeting_start(fields)
        return not sent or first <= _local_day(settings.timezone, sent) <= last
    starts = _message_starts(settings, filed, body)
    return starts is None or any(first <= day <= last for _, day, _ in starts)


def _timed_rows(path: Path) -> Iterator[tuple[datetime, dict[str, Any]]]:
    try:
        with path.open(encoding="utf-8", errors="replace") as log:
            for line in log:
                try:
                    row = json.loads(line)
                    if not isinstance(row, dict) or not isinstance(row.get("at"), str):
                        continue
                    at = datetime.fromisoformat(row["at"])
                except ValueError:
                    continue
                if at.tzinfo is not None:
                    yield at, row
    except OSError:
        return


def oldest_waiting_cause(settings: Settings, db: sqlite3.Connection, now: datetime) -> Waiting | None:
    if settings.open is None:
        return None
    with _lock(settings, shared=True):
        pending = _pending(settings, db, now, _ledgers(settings, now)["primary"])
    if not pending:
        return None
    oldest = pending[0]
    since = datetime.fromisoformat(oldest.since).astimezone(settings.timezone)
    reasons = []
    for at, row in _timed_rows(_ledger_path(settings, "primary").with_suffix(".journal.jsonl")):
        reason = row.get("reason")
        if (
            at >= since
            and row.get("conversation") == list(oldest.conversation)
            and isinstance(reason, str)
            and reason.startswith("check_")
        ):
            reasons.append((at, reason))
    if reasons:
        reasons.sort(key=lambda row: row[0])
        failures = [(at, reason) for at, reason in reasons if reason not in CHECK_CALL_FAILURES]
        if failures:
            return Waiting(since, "failing", failures[0][0].astimezone(settings.timezone), failures[-1][1])
        return Waiting(since, "calls_failing", reasons[0][0].astimezone(settings.timezone))

    reads = []
    latest_usage: datetime | None = None
    for at, row in _timed_rows(settings.state / "open-usage.jsonl"):
        route = row.get("route")
        if not isinstance(route, str):
            continue
        if latest_usage is None or at >= latest_usage:
            latest_usage = at
        if route in ("reader", "fallback") and at >= since:
            completed = row.get("completed_read") is True
            failure = row.get("failure", "" if completed else "reader_failed")
            if isinstance(failure, str):
                reads.append((at, completed, failure))
    if not reads:
        detail = latest_usage.astimezone(settings.timezone).isoformat() if latest_usage else ""
        return Waiting(since, "not_run", since, detail)
    if not any(completed for _, completed, _ in reads):
        # A reply can parse successfully and require a retry before the read completes.
        failures = [(at, failure) for at, _, failure in reads if failure]
        failures.sort(key=lambda row: row[0])
        other = [(at, failure) for at, failure in failures if failure not in {"reader_failed", "timeout"}]
        if other:
            return Waiting(since, "failing", other[0][0].astimezone(settings.timezone), other[-1][1])
        if failures:
            return Waiting(since, "calls_failing", failures[0][0].astimezone(settings.timezone))
    return Waiting(since, "not_reached", since)


def _local_day(timezone: tzinfo, sent: str) -> str:
    return datetime.fromisoformat(sent).astimezone(timezone).date().isoformat()


def _local_time(settings: Settings, day: str, clock: time = time.min) -> str:
    return queue.utc_iso(datetime.combine(date.fromisoformat(day), clock, settings.timezone))


def _filed_mail_keys(header: str) -> list[tuple[str, str]] | None:
    """The filer supplies message times and links outside the body people can write."""
    section = re.search(r"^messages:[ \t]*\n((?:[ -][^\n]*\n)*)", header, re.M)
    if section is None:
        return None
    keys = []
    for block in re.split(r"^- ", section[1], flags=re.M)[1:]:
        flat = "\n".join(line.lstrip() for line in block.splitlines())
        row = header_fields(f"---\n{flat}\n---")
        link = "" if row.get("withheld") == "true" else row.get("link", "")
        keys.append((row.get("sent", ""), link))
    return keys


def _message_starts(settings: Settings, filed: str, text: str) -> list[tuple[str, str, int]] | None:
    expected = _filed_mail_keys(filed.removesuffix(text).replace("\r\n", "\n"))
    keys = set(expected) if expected is not None else None
    opening = text.lstrip()
    if opening.startswith("# "):
        opening = opening.partition("\n")[2].lstrip()
    first = len(text) - len(opening)
    found = []
    starts = []
    for heading in MESSAGE_HEADING.finditer(text):
        offset = heading.start()
        if offset != first and not text.endswith(("\n\n---\n\n", "\r\n\r\n---\r\n\r\n"), 0, offset):
            continue
        stamp = heading["sent"] or heading["bold_sent"]
        if keys is not None:
            link = MESSAGE_LINK.match(text, heading.end())
            key = (stamp, link[1] if link else "")
            if key not in keys:
                continue
            found.append(key)
        try:
            sent = queue.utc_iso(datetime.fromisoformat(stamp))
        except (ValueError, OverflowError):
            if expected is not None:
                return None
            continue
        starts.append((sent, _local_day(settings.timezone, sent), offset))
    return starts if expected is None or found == expected else None


def _authored_mail(block: str) -> tuple[str, ...]:
    # Mail filing adds recipients and a link ahead of the sender's message.
    lines = block.splitlines()[1:]
    while lines and lines[0].startswith(("to: ", "cc: ", "link: ")):
        lines.pop(0)
    body = "\n".join(lines).split("\n\nattachments:\n", 1)[0]
    if (reply := REPLY_BLOCK.search(body)) is not None:
        body = body[: reply.start()]
    # Keep runs separate so a quote cannot bridge a removed passage.
    return tuple(
        words
        for quoted, lines in groupby(body.splitlines(), key=lambda line: line.lstrip().startswith((">", "&gt;")))
        if not quoted and (words := "\n".join(lines).strip())
    )


def _named_meeting_transcript(fields: dict[str, str], text: str) -> bool:
    if fields.get("type", "transcript") != "transcript" or not text.lstrip().startswith(MEETING_TITLE):
        return False
    return any(
        not MEETING_UNNAMED.fullmatch(speaker) for turn in MEETING_TURN.finditer(text) if (speaker := turn[1].strip())
    )


def _meeting_start(fields: dict[str, str]) -> str:
    try:
        return queue.utc_iso(datetime.fromisoformat(fields.get("created", "")))
    except (ValueError, OverflowError):
        return ""


def _meeting_messages(
    settings: Settings, source: queue.Source, fields: dict[str, str], body: str
) -> tuple[Message, ...] | None:
    if not _named_meeting_transcript(fields, body):
        return ()
    sent = _meeting_start(fields)
    if not sent:
        return None
    day = _local_day(settings.timezone, sent)
    heading = body.lstrip().partition("\n")[0].removeprefix(MEETING_TITLE)
    title = " ".join((fields.get("title", "").removesuffix(" - Transcript") or heading).splitlines())
    label = f"Meeting: {title} ({day})"
    messages = []
    counts: Counter[str] = Counter()
    turns = MEETING_TURN.split(body)[1:]
    for number, (speaker, paragraph) in enumerate(zip(turns[::2], turns[1::2], strict=True), 1):
        words = paragraph.strip()
        if not words:
            continue
        speaker = speaker.strip()
        # Turn numbers can shift when a version inserts or removes a turn.
        signature = _key(source.source_id, sent, speaker, " ".join(words.split()))
        counts[signature] += 1
        messages.append(
            Message(
                f"{signature}.{counts[signature]}",
                source,
                label,
                sent,
                day,
                f"**{speaker}** — {sent}\n\n{words}",
                (normalize_quote(words),),
                words,
                turn=number,
            )
        )
    return tuple(messages)


def _file_messages(settings: Settings, filing: Filing) -> tuple[Message, ...] | None:
    filed = versions.cited_text(settings, filing.source)
    if filed is None:
        return None
    if filing.source.family == RUNDOWNS:
        report = parse_report(filed, settings.timezone)
        if report is None or report.source_id != filing.source.source_id:
            return ()
        title = " ".join(report.title.splitlines())
        messages = []
        for turn in report.turns:
            if not turn.text.strip():
                continue
            sent = queue.utc_iso(turn.time)
            messages.append(
                Message(
                    _key(filing.source.source_id, sent, turn.text),
                    filing.source,
                    title,
                    sent,
                    filing.day,
                    f"**{settings.owner.name}** — {sent}{RECEIPT_TIME if turn.receipt_time else ''}\n\n{turn.text}",
                    (normalize_quote(turn.text),),
                    turn.text,
                )
            )
        return tuple(messages)
    text = versions.body(filed)
    fields = header_fields(filed)
    if filing.source.family == "meeting":
        return _meeting_messages(settings, filing.source, fields, text)
    heading = text.lstrip().partition("\n")[0]
    conversation, _ = _conversation(filing.source.family, filing.source.source_id)
    default = (heading[2:].partition(": ")[2] or heading[2:]) if heading.startswith("# ") else conversation[1]
    title = " ".join((fields.get("title") or fields.get("subject") or default).splitlines())
    starts = _message_starts(settings, filed, text)
    if starts is None:
        return None
    rows = []
    if starts:
        ends = [offset for _, _, offset in starts[1:]] + [len(text)]
        for (sent, day, offset), end in zip(starts, ends, strict=True):
            block = WITHHELD_ATTACHMENTS.split(text[offset:end], maxsplit=1)[0]
            block = block.rstrip().removesuffix("\r\n\r\n---").removesuffix("\n\n---")
            rows.append((sent, day, block, _authored_mail(block)))
    elif filing.day:
        for line in text.splitlines():
            if not line.strip():
                continue
            clock = TEXT_TIME.match(line)
            sent = _local_time(settings, filing.day, time.fromisoformat(clock[1]) if clock else time.min)
            words = line
            if clock:
                _, _, words = line[clock.end() :].partition(": ")
            rows.append((sent, filing.day, line, (words,)))

    counts: Counter[str] = Counter()
    messages = []
    for sent, day, text, own in rows:
        signature = _key(filing.source.source_id, sent, text.rstrip())
        counts[signature] += 1
        messages.append(
            Message(
                f"{signature}.{counts[signature]}",
                filing.source,
                title,
                sent,
                day,
                text,
                tuple(normalize_quote(part) for part in own),
                "\n\n".join(own),
            )
        )
    return tuple(messages)


def _messages(
    settings: Settings, pending: Pending, cursor: Cursor, today: str
) -> tuple[list[Message], set[str]] | None:
    all_messages = []
    new = set()
    for source_id, filing in pending.latest.items():
        messages = _file_messages(settings, filing)
        if messages is None:
            return None
        all_messages.extend(message for message in messages if message.day <= today)
        prior = pending.previous.get(source_id)
        if prior == filing:
            continue
        earlier = _file_messages(settings, prior) if prior else ()
        if earlier is None:
            return None
        read = {message.key for message in earlier}
        new.update(
            message.key for message in messages if pending.start <= message.day <= today and message.key not in read
        )
    unread = new.difference(cursor.processed)
    return list(_with_check_context(all_messages, unread)), unread


def _with_check_context(messages: Iterable[Message], cited: set[str] | None = None) -> Iterator[Message]:
    preceding: deque[str] = deque(maxlen=CHECK_CONTEXT_LINES)
    for message in sorted(messages, key=lambda message: message.sent):
        yield replace(message, preceding="\n".join(preceding)) if cited is None or message.key in cited else message
        preceding.extend(line for line in message.text.splitlines() if line.strip())


def _day_batches(messages: dict[Conversation, tuple[list[Message], set[str]]]) -> dict[str, list[Batch]]:
    days: dict[str, list[Batch]] = {}
    for conversation, (history, new) in messages.items():
        indices = (i for i, message in enumerate(history) if message.key in new)
        for day, indices_for_day in groupby(indices, key=lambda i: history[i].day):
            selected = list(indices_for_day)
            new_indices = set(selected)
            context = (
                f"{message.day} {line}"
                for i in range(selected[-1], -1, -1)
                if i not in new_indices
                for message in (history[i],)
                for line in reversed(message.text.splitlines())
                if line.strip()
            )
            older = "\n".join(reversed(list(islice(context, CONTEXT_LINES))))
            days.setdefault(day, []).append(Batch(conversation, older, tuple(history[i] for i in selected)))
    for batches in days.values():
        batches.sort(key=lambda batch: (batch.messages[0].sent, batch.conversation))
    return days


def _pack(batches: list[Batch], limit: int) -> Iterator[tuple[Batch, ...]]:
    packed: list[Batch] = []
    size = 0
    for batch in batches:
        chars = len(batch.context) + sum(len(message.text) for message in batch.messages)
        if packed and size + chars > limit:
            yield tuple(packed)
            packed = []
            size = 0
        packed.append(batch)
        size += chars
    if packed:
        yield tuple(packed)


def _latest(item: Item) -> Evidence:
    return max(reversed(item.evidence), key=lambda evidence: evidence.sent)


def _combined(ledger: Ledger) -> Iterator[Item]:
    for root, group in ledger.groups().items():
        item = ledger.items[root]
        if len(group) == 1:
            yield item
            continue
        closing_item = max(
            group,
            key=lambda member: (
                member.why == "looked_settled",
                member.why == "owner_closed",
                member.closed_on,
                member.closed_at,
            ),
        )
        yield replace(
            item,
            state=closing_item.state,
            closed_on=closing_item.closed_on,
            why=closing_item.why,
            closed_at=closing_item.closed_at,
            close_evidence=closing_item.close_evidence,
            reopened_at=max(member.reopened_at for member in group),
            blocked_quotes=tuple(dict.fromkeys(quote for member in group for quote in member.blocked_quotes)),
            people=tuple(dict.fromkeys(person for member in group for person in member.people)),
            evidence=tuple(sorted((e for member in group for e in member.evidence), key=lambda e: e.sent)),
            marks=tuple(mark for member in group for mark in member.marks),
            looks=tuple(sorted((look for member in group for look in member.looks), key=lambda look: look.at)),
        )


def _line(item: Item) -> dict[str, Any]:
    evidence = _latest(item)
    return {
        "id": item.id,
        "kind": item.kind,
        "move": item.move,
        "due": item.due,
        "asked": item.asked,
        "conversation": "Owner add" if evidence.conversation == OWNER_CONVERSATION else evidence.title,
        "statement": item.statement,
    }


def _finding(item: Item) -> Look | None:
    looks = tuple(look for look in item.looks if not item.reopened_at or look.at >= item.reopened_at)
    if item.state == "open" and item.reopened_at:
        looks = tuple(look for look in looks if look.outcome not in ("settled", "let_go"))
    latest = _settling_look(item) if item.why == "looked_settled" else (looks[-1] if looks else None)
    if latest is not None and latest.outcome == "could_not_look":
        confirmed = next(
            (look.proves for look in reversed(looks[:-1]) if look.outcome in ("moved", "brought") and look.proves), ""
        )
        if confirmed and confirmed not in latest.proves:
            latest = replace(latest, proves=f"{latest.proves}\nLast confirmed remainder: {confirmed}")
    return latest


def _reader_line(item: Item, findings: bool) -> dict[str, Any]:
    row = _line(item)
    if findings:
        row["sent"] = _latest(item).sent
        if finding := _finding(item):
            row["finding"] = {
                "at": finding.at,
                "outcome": finding.outcome,
                "where": finding.where,
                "proves": finding.proves,
                "next_look": finding.next_look,
            }
    return row


def _covered(item: Item, config: OpenList) -> bool:
    return any(e.conversation == OWNER_CONVERSATION or e.conversation[0] in config.families for e in item.evidence)


def _prompt_rows(items: Iterable[Item], *, findings: bool = False) -> str:
    return "\n".join(json.dumps(_reader_line(item, findings), ensure_ascii=False) for item in items)


def _batch_label(batch: Batch) -> str:
    return f"{batch.conversation[0]}/{batch.conversation[1]}"


def _new_message(message: Message) -> str:
    turn = f", turn {message.turn}" if message.turn is not None else ""
    return f"[NEW, sent {message.sent}, local day {message.day}{turn}]\n{message.text}"


def _blocks(batches: tuple[Batch, ...]) -> str:
    blocks = []
    for batch in batches:
        messages = "\n\n".join(_new_message(message) for message in batch.messages)
        directions = (
            "Quote the owner's words exactly from one turn and give `sent` from its NEW marker.\n"
            if batch.conversation[0] == RUNDOWNS
            else ""
        )
        blocks.append(
            f"Conversation: {batch.messages[-1].title}\n"
            f"Conversation ID: {json.dumps(_batch_label(batch))}\n"
            f"{directions}"
            f"===== OLDER MESSAGES (context only) =====\n{batch.context}\n"
            f"===== NEW MESSAGES =====\n{messages}"
        )
    return "\n\n".join(blocks)


def _closed_from(item: Item) -> str:
    # A late due-day message can refer to a close the clock recorded on the next day.
    if item.why == "date_passed" and item.due:
        return item.due
    return item.closed_on


def _prompt(
    settings: Settings, ledger: Ledger, template: str, rules: str, batches: tuple[Batch, ...], day: str
) -> librarian.Prompt:
    config = _options(settings)
    findings = config.reader_prompt is not None
    opened = []
    closed = []
    cutoff = (date.fromisoformat(day) - timedelta(days=CLOSED_DAYS)).isoformat()
    for item in _combined(ledger):
        if not _covered(item, config):
            continue
        if item.state == "open":
            opened.append(item)
        elif (
            cutoff <= item.closed_on <= day
            or (
                day < item.closed_on
                and _local_day(settings.timezone, item.asked) <= day
                and item.why in ("owner_closed", "looked_settled", "let_go")
            )
            or (
                item.why == "date_passed"
                and item.closed_at
                and _closed_from(item) <= day
                and _local_day(settings.timezone, item.closed_at) >= cutoff
            )
        ):
            closed.append(
                {
                    **_reader_line(item, findings),
                    "closed_on": item.closed_on,
                    "why": item.why,
                    "note": next((mark.note for mark in reversed(item.marks) if mark.action == "close"), ""),
                }
            )
    return librarian.render(
        template,
        owner=settings.owner.name,
        day=day,
        rules=rules,
        ledger=_prompt_rows(opened, findings=findings),
        closed="\n".join(json.dumps(row, ensure_ascii=False) for row in closed),
        conversations=_blocks(batches),
    )


def _statement(value: object) -> TypeGuard[str]:
    return isinstance(value, str) and bool(value.strip()) and value.splitlines() == [value]


def _list_name(value: str) -> str:
    if not _statement(value):
        raise ValueError("open: --list must be one nonempty line")
    return value.strip()


def _file_on_lists(item: Item, names: Iterable[str], day: str) -> Item:
    added = tuple(name for name in names if name not in item.lists)
    return replace(item, lists=(*item.lists, *added), marks=(*item.marks, *(Mark("file", day, name) for name in added)))


def _add_fields(row: dict[str, Any]) -> dict[str, Any] | None:
    kind, statement, due, people, lapses, sensitive = (
        row.get(key) for key in ("kind", "statement", "due", "people", "lapses", "sensitive")
    )
    move = row.get("move")
    if (
        kind not in KINDS
        or move not in MOVES
        or not _statement(statement)
        or (due != "" and not _day(due))
        or not isinstance(people, list)
        or not all(_statement(person) for person in people)
        or type(lapses) is not bool
        or type(sensitive) is not bool
    ):
        return None
    return dict(
        kind=kind,
        move=move,
        statement=statement,
        due=due,
        people=tuple(people),
        lapses=bool(due) and lapses,
        sensitive=sensitive,
    )


def _same_fields(row: dict[str, Any], item: Item) -> dict[str, Any] | None:
    statement, due, lapses, move, kind = (row.get(key) for key in ("statement", "due", "lapses", "move", "kind"))
    if (
        (statement is not None and not _statement(statement))
        or (due is not None and due != "" and not _day(due))
        or (lapses is not None and (due is None or type(lapses) is not bool))
        or move not in (None, *MOVES)
        # The one change of kind words can make: a want the person now owes someone.
        or (kind not in (None, item.kind) and (item.kind, kind) != ("wants", "owes"))
    ):
        return None
    fields = {}
    if kind is not None:
        fields["kind"] = kind
    if statement is not None:
        fields["statement"] = statement
    if move is not None:
        fields["move"] = move
    if due is not None:
        fields["due"] = due
        fields["lapses"] = bool(due) and (item.lapses if lapses is None else lapses)
    return fields


def _lapses_on_due(kind: str, lapses: bool) -> bool:
    return kind == "coming" or lapses


def _cite(batch: Batch, quote: str, sent: str | None, turn: int | None) -> tuple[Message | None, str]:
    rundown = batch.conversation[0] == RUNDOWNS
    if rundown and sent is None:
        return None, "turn_time_required"
    missing = "quote_not_in_turn" if turn is not None else "quote_not_found"
    normalized = normalize_quote(quote)
    if not normalized:
        return None, missing
    matches = (
        message
        for message in batch.messages
        if (sent is None or sent == message.sent)
        and (turn is None or turn == message.turn)
        and any(normalized in words for words in message.own_words)
    )
    first = next(matches, None)
    if first is None:
        return None, missing
    if first.turn is not None and next(matches, None) is not None:
        return None, "ambiguous_turn"
    return first, ""


def _shown_item(ledger: Ledger, item_id: str) -> Item | None:
    root = ledger.resolve(item_id)
    return next((item for item in _combined(ledger) if root and item.id == root.id), None)


def _validate(
    rows: list[Any], ledger: Ledger, batches: tuple[Batch, ...], reader_name: str, at: str, look_id: str = ""
) -> tuple[Proposal, ...]:
    by_label = {_batch_label(batch): batch for batch in batches}
    proposals = []
    for value in rows:
        row = value if isinstance(value, dict) else {}
        action, item_id, why, quote, sent, label = (
            row[key] if isinstance(row.get(key), str) else ""
            for key in ("op", "id", "why", "quote", "sent", "conversation")
        )
        batch = by_label.get(label)
        turn = row.get("turn")
        valid_turn = turn is None or (type(turn) is int and turn > 0)
        message, cite_error = (
            _cite(batch, quote, sent or None, turn) if batch is not None and valid_turn else (None, "")
        )
        known = message
        if known is None and batch is not None:
            candidates = [
                candidate
                for candidate in batch.messages
                if (not sent or candidate.sent == sent) and (turn is None or turn == candidate.turn)
            ]
            if len(candidates) == 1:
                known = candidates[0]
        event = Event(
            item_id,
            action,
            why,
            _citation(known) if known else "",
            known.sent if known else sent,
            quote,
            reader_name,
            at,
            batch.conversation if batch else None,
        )

        target = ledger.resolve(item_id) if item_id else None
        fields = {}
        if action not in (("done",) if look_id else ("add", "same", "done", "reopen")):
            reason = "invalid_operation"
        elif batch is None:
            reason = "unknown_conversation"
        elif not valid_turn:
            reason = "invalid_turn"
        elif message is None:
            reason = cite_error
        elif action != "add" and (target is None or (look_id and target.id != look_id)):
            reason = "unknown_item"
        elif action in ("done", "reopen") and target is not None and message.sent < target.asked:
            reason = "before_ask"
        elif action == "done" and why not in (("looks_done",) if look_id else CLOSE_REASONS):
            reason = "invalid_reason"
        else:
            if action == "add":
                fields = _add_fields(row)
            elif action in ("same", "reopen") and target is not None:
                fields = _same_fields(row, target)
            if fields is None:
                reason = "invalid_fields"
            elif (
                action == "same"
                and target is not None
                and (due := fields.get("due"))
                and due < message.day
                and _lapses_on_due(target.kind, fields["lapses"])
            ):
                reason = "due_before_message"
            else:
                reason = ""
            if target and action != "add":
                event = replace(event, item_id=target.id)
        proposals.append(Proposal(replace(event, reason=reason), message, fields or {}))
    return tuple(proposals)


def _citation(message: Message) -> str:
    return f"{message.source.source_id}@{message.source.version}"


_CHECK_ERRORS = {
    "invalid_operation": "unexpected operation",
    "unknown_conversation": "unknown or missing conversation ID",
    "quote_not_found": "quote not found in the new message's own words",
    "turn_time_required": "give the sent time from the NEW marker for the quoted owner turn",
    "ambiguous_turn": "quote matches several meeting turns. Give the `turn` number from the NEW marker",
    "quote_not_in_turn": "the specified turn does not hold the quote. Give the turn that contains those words",
    "invalid_turn": "expected a positive meeting turn number",
    "unknown_item": "unknown item id",
    "before_ask": "completion predates the ask",
    "invalid_reason": "invalid completion reason",
    "invalid_fields": "invalid fields",
    "different_item": "the proposed text is a different item",
    "due_before_message": (
        "the proposed due date has already passed for an item that lapses. Keep its existing date. "
        "Use done with words from the message that show the item finished"
    ),
}


def _problems(proposals: tuple[Proposal, ...]) -> list[str]:
    return [
        f"operation {n}: "
        + (proposal.correction or f"{_CHECK_ERRORS[proposal.event.reason]}: {json.dumps(proposal.event.quote)}")
        for n, proposal in enumerate(proposals, 1)
        if proposal.event.reason in _CHECK_ERRORS
    ]


def _input_tokens(value: dict[str, Any] | None) -> int | None:
    usage = value.get("usage") if value else None
    if not isinstance(usage, dict):
        return None
    for key in ("input_tokens", "prompt_tokens"):
        count = usage.get(key)
        if type(count) is int and count >= 0:
            cache = [usage.get(key, 0) for key in ("cache_creation_input_tokens", "cache_read_input_tokens")]
            return count + sum(part for part in cache if type(part) is int and part >= 0)
    return None


def _call(
    settings: Settings,
    route: OpenReader,
    prompt: librarian.Prompt,
    usage: list[Usage],
    label: str,
    sent: str,
    route_name: Literal["reader", "fallback", "check"],
) -> tuple[dict[str, Any] | None, str]:
    try:
        reply = librarian.call(settings, route.command, prompt)
    except UnicodeDecodeError:
        reply = librarian.Reply()
    failure = ""
    if reply.failed:
        failure = "timeout" if reply.timed_out else "reader_failed"
    elif reply.value is None:
        failure = "bad_reply"
    tokens = _input_tokens(reply.value)
    usage.append(
        Usage(
            read=label,
            sent=sent,
            reader=route.model_family,
            route=route_name,
            at=queue.utc_iso(datetime.now(UTC)),
            input_chars=len(prompt.text) if tokens is None else None,
            input_tokens=tokens,
            failure=failure,
        )
    )
    return (None if failure else reply.value), failure


def _held_by_checks(
    settings: Settings, lane: str, pending: Iterable[Pending]
) -> tuple[frozenset[Conversation], tuple[Usage, ...]]:
    """Due conversations to leave unread: a failed check call discarded their last read, and the route is still down.

    Reading them again would only repeat that read. One short call tells whether the route answers.
    """
    since = {candidate.conversation: datetime.fromisoformat(candidate.since) for candidate in pending}
    failed = set()
    for at, row in _timed_rows(_ledger_path(settings, lane).with_suffix(".journal.jsonl")):
        conversation = row.get("conversation")
        if row.get("reason") in CHECK_CALL_FAILURES and isinstance(conversation, list):
            key = tuple(conversation)
            if key in since and at >= since[key]:
                failed.add(key)
    route = _options(settings).check
    if not failed or route is None:
        return frozenset(), ()
    usage: list[Usage] = []
    prompt = librarian.Prompt('Reply with this JSON object and nothing else: {"ok": true}')
    _, failure = _call(settings, route, prompt, usage, "check/route", queue.utc_iso(datetime.now(UTC)), "check")
    # A reply of any shape shows that the route is up.
    return frozenset(failed if "check_" + failure in CHECK_CALL_FAILURES else ()), tuple(usage)


def _check_rewrites(
    settings: Settings,
    ledger: Ledger,
    proposals: tuple[Proposal, ...],
    failures: dict[Conversation, str],
    usage: list[Usage],
) -> tuple[Proposal, ...]:
    checked = []
    for proposal in proposals:
        event = proposal.event
        candidate = proposal.fields.get("statement")
        if event.reason or event.operation != "same" or candidate is None or event.conversation in failures:
            checked.append(proposal)
            continue

        item = ledger.items[event.item_id]
        if candidate == item.statement:
            checked.append(
                replace(proposal, fields={key: value for key, value in proposal.fields.items() if key != "statement"})
            )
            continue
        prompt = librarian.render(
            briefs.prompt(settings.brief, "open-rewrite"),
            kind=json.dumps(item.kind),
            old=json.dumps(item.statement, ensure_ascii=False),
            new=json.dumps(candidate, ensure_ascii=False),
        )
        message = proposal.message
        if message is not None and message.turn is not None and message.preceding:
            prompt = prompt.extended("\nPreceding lines in the same meeting (context only)\n" + _check_context(message))
        reason = _check_verdict(
            settings,
            prompt,
            event.reader,
            usage,
            f"rewrite/{item.id}",
            event.sent,
            "same",
            "different_item",
        )
        correction = ""
        if reason == "different_item":
            correction = (
                f"{reason} for id {item.id}. Text now: {json.dumps(item.statement, ensure_ascii=False)}. "
                f"Proposed text: {json.dumps(candidate, ensure_ascii=False)}. Return the right id or an add."
            )
        elif reason and event.conversation is not None:
            failures[event.conversation] = reason
        checked.append(replace(proposal, event=replace(event, reason=reason), correction=correction))

    return tuple(
        replace(proposal, event=replace(proposal.event, reason="conversation_failed"))
        if not proposal.event.reason and proposal.event.conversation in failures
        else proposal
        for proposal in checked
    )


def _read(
    settings: Settings,
    route: OpenReader,
    prompt: librarian.Prompt,
    ledger: Ledger,
    batches: tuple[Batch, ...],
    at: str,
    look_id: str = "",
    excluded: tuple[tuple[Conversation, str], ...] = (),
    *,
    route_name: Literal["reader", "fallback"],
) -> Read:
    usage: list[Usage] = []
    failures = dict(excluded)
    prior: tuple[Proposal, ...] = ()
    label = f"look/{look_id}" if look_id else ",".join(_batch_label(batch) for batch in batches)
    sent = min(message.sent for batch in batches for message in batch.messages)
    for attempt in range(2):
        call_index = len(usage)
        value, failure = _call(settings, route, prompt, usage, label, sent, route_name)
        rows = value.get("ops") if value is not None else None
        if not isinstance(rows, list):
            failure = failure or "bad_reply"
            usage[call_index] = replace(usage[call_index], failure=failure)
            return Read(
                prior,
                failure,
                bool(attempt),
                usage=tuple(usage),
                check_failures=tuple(failures.items()),
            )
        proposals = _validate(rows, ledger, batches, route.model_family, at, look_id)
        proposals = _check_rewrites(settings, ledger, proposals, failures, usage)
        problems = _problems(proposals)
        if not problems or attempt:
            usage[call_index] = replace(usage[call_index], completed_read=True)
            return Read(
                (*prior, *proposals),
                retried=bool(attempt),
                dropped=len(problems),
                usage=tuple(usage),
                check_failures=tuple(failures.items()),
            )
        prior = tuple(
            replace(proposal, event=replace(proposal.event, reason=proposal.event.reason or "retry_requested"))
            for proposal in proposals
        )
        prompt = prompt.extended(
            "\nThese operations failed checks. Return the full JSON reply with corrections:\n" + "\n".join(problems)
        )
    raise AssertionError("unreachable")


def _read_routes(
    settings: Settings,
    route: OpenReader,
    prompt: librarian.Prompt,
    ledger: Ledger,
    batches: tuple[Batch, ...],
    at: str,
    look_id: str = "",
) -> tuple[Read, int]:
    primary = _read(settings, route, prompt, ledger, batches, at, look_id, route_name="reader")
    fallback = _options(settings).fallback
    if not primary.failure or fallback is None:
        return primary, 0
    result = _read(
        settings, fallback, prompt, ledger, batches, at, look_id, primary.check_failures, route_name="fallback"
    )
    return replace(
        result,
        proposals=(*primary.proposals, *result.proposals),
        usage=(*primary.usage, *result.usage),
        retried=primary.retried or result.retried,
    ), int(not result.failure)


def _evidence(item_id: str, conversation: Conversation, message: Message, quote: str) -> Evidence:
    source = message.source
    citation = _citation(message)
    return Evidence(
        _key(item_id, message.key, quote),
        item_id,
        conversation,
        message.title,
        citation,
        source.path,
        message.sent,
        quote,
    )


def _legacy_marks(settings: Settings, now: datetime) -> dict[str, Item]:
    """Import the owner's saved entries and marks from the last listing format."""
    try:
        rows = json.loads((settings.state / "open-marks.json").read_bytes())
    except FileNotFoundError:
        return {}
    today = now.astimezone(settings.timezone).date().isoformat()
    items = {}
    for key, row in rows.items():
        conversation = tuple(row["conversation"])
        if conversation[0] == RUNDOWNS or conversation[0] not in _options(settings).families or row["on"] > today:
            continue
        old = row["entry"]
        fields = old["item"]
        mark = Mark(row["action"], row["on"], row["note"])
        source_id, _, version = old["citation"].rpartition("@")
        source = queue.Source(source_id, version, conversation[0], old["path"], "", now)
        _, day = _conversation(source.family, source_id)
        messages = _file_messages(settings, Filing(source, ("", 0), day)) or ()
        quote = fields["quote"]
        words = normalize_quote(quote)
        matching = [
            message
            for message in messages
            if message.day == fields["day"] and words and any(words in part for part in message.own_words)
        ]
        if matching:
            message = min(matching, key=lambda message: message.sent)
            evidence = _evidence(key, (conversation[0], conversation[1]), message, quote)
        else:
            evidence = Evidence(
                _key(key, old["citation"], quote),
                key,
                (conversation[0], conversation[1]),
                conversation[1],
                old["citation"],
                old["path"],
                _local_time(settings, fields["day"]),
                quote,
            )
        closed = mark.on if mark.action == "close" else ""
        items[key] = Item(
            key,
            fields["kind"],
            fields["statement"],
            tuple(fields["people"]),
            fields["due"],
            fields.get("lapses", False),
            fields["sensitive"],
            evidence.sent,
            "closed" if closed else "open",
            (evidence,),
            (mark,),
            closed,
            move="other" if fields["kind"] == "waiting" else "owner",
            why="owner_closed" if closed else "",
            closed_at=_local_time(settings, closed) if closed else "",
            close_evidence=evidence.id if closed else "",
            opening_quote=evidence.quote,
        )
    return items


def _legacy_match(ledger: Ledger, conversation: Conversation, message: Message, proposal: Proposal) -> str:
    for item in ledger.items.values():
        if not item.marks or item.kind != proposal.fields["kind"]:
            continue
        if normalize_text(item.statement) != normalize_text(proposal.fields["statement"]):
            continue
        if any(
            e.conversation == conversation
            and e.sent == message.sent
            and normalize_quote(e.quote) == normalize_quote(proposal.event.quote)
            for e in item.evidence
        ):
            return item.id
    return ""


def _expired(item: Item, day: str) -> bool:
    return bool(item.due) and item.due < day and _lapses_on_due(item.kind, item.lapses)


def _expire(settings: Settings, ledger: Ledger, day: str, at: str) -> list[Event]:
    config = _options(settings)
    events = []
    for item in _combined(ledger):
        if item.state == "open" and _covered(item, config) and _expired(item, day):
            closed = (date.fromisoformat(item.due) + timedelta(days=1)).isoformat()
            ledger.items[item.id] = replace(
                ledger.items[item.id],
                state="closed",
                closed_on=closed,
                why="date_passed",
                closed_at=at,
                close_evidence="",
            )
            events.append(
                Event(item.id, "done", "date_passed", "", "", "", "clock", at, applied=True, reason="applied")
            )
    return events


def _closure_evidence(item: Item) -> Evidence | None:
    return next((evidence for evidence in item.evidence if evidence.id == item.close_evidence), None)


def _settling_look(item: Item) -> Look | None:
    return next(
        (look for look in reversed(item.looks) if look.outcome == "settled" and look.at == item.closed_at), None
    )


def _record_contest(ledger: Ledger, item_id: str, contest: Contest) -> bool:
    root = ledger.items[item_id]
    # A reader or look can bring more evidence while the person's answer is still pending.
    if root.contest is not None and contest.origin != "said":
        contest = replace(contest, reopen_words=root.contest.reopen_words)
    if root.contest == contest:
        return False
    ledger.items[item_id] = replace(root, contest=contest)
    return True


def _reopen(ledger: Ledger, item: Item, day: str, at: str = "") -> None:
    # Joined members can retain earlier closures. Reopening the visible item clears the whole group.
    expired = _expired(item, day)
    previous = _settling_look(item) if item.why == "looked_settled" else _closure_evidence(item)
    for member in ledger.groups()[item.id]:
        blocked = member.blocked_quotes
        if at and previous is not None and member.id == item.id:
            blocked = (*blocked, normalize_quote(previous.quote))
        ledger.items[member.id] = replace(
            member,
            state="open",
            why="",
            closed_on="",
            closed_at="",
            close_evidence="",
            due="" if expired and member.id == item.id else member.due,
            lapses=False if expired and member.id == item.id else member.lapses,
            reopened_at=at or member.reopened_at,
            blocked_quotes=blocked,
            contest=None,
        )


def _conflicts_with_reopen(item: Item, message: Message, quote: str) -> bool:
    normalized = normalize_quote(quote)
    return bool(item.reopened_at) and (
        message.sent <= item.reopened_at
        or any(
            previous
            and (
                previous in normalized or normalized in previous or any(previous in part for part in message.own_words)
            )
            for previous in item.blocked_quotes
        )
    )


def _check_verdict(
    settings: Settings,
    prompt: librarian.Prompt,
    proposing_family: str,
    usage: list[Usage],
    label: str,
    sent: str,
    field: str,
    refusal: str,
) -> str:
    route = _options(settings).check
    if route is None:
        return "check_unconfigured"
    if route.model_family == proposing_family:
        return "check_same_family"
    reply, failure = _call(settings, route, prompt, usage, label, sent, "check")
    confirmed = reply.get(field) if reply else None
    if type(confirmed) is not bool:
        failure = failure or "bad_reply"
        usage[-1] = replace(usage[-1], failure=failure)
        return "check_" + failure
    return "" if confirmed else refusal


def _sender(message: Message) -> str:
    line = message.text.partition("\n")[0].rstrip("\r")
    header = message.sent
    if MESSAGE_HEADING.fullmatch(line.removesuffix(RECEIPT_TIME)):
        header = line
    elif clock := TEXT_TIME.match(line):
        speaker, separator, _ = line[clock.end() :].partition(": ")
        if separator:
            header = f"{message.day} {clock[1]} {speaker}"
    return f"{message.title} | {header}"


def _check_context(message: Message) -> str:
    return "\n".join(json.dumps(line, ensure_ascii=False) for line in message.preceding.splitlines())


def _confirm(settings: Settings, item: Item, message: Message, proposing_family: str, usage: list[Usage]) -> str:
    prompt = librarian.render(
        briefs.prompt(settings.brief, "open-check"),
        item=json.dumps(
            {key: getattr(item, key) for key in ("kind", "statement", "asked", "opening_quote")},
            ensure_ascii=False,
        ),
        context=_check_context(message),
        sender=json.dumps(_sender(message), ensure_ascii=False),
        message=json.dumps(message.authored, ensure_ascii=False),
    )
    return _check_verdict(
        settings, prompt, proposing_family, usage, f"check/{item.id}", message.sent, "shown", "not_shown"
    )


def _apply_one(
    ledger: Ledger,
    lane: str,
    proposal: Proposal,
    adds: dict[tuple, str],
    check: Callable[[Item, Message, str], str],
) -> Event:
    event, message = proposal.event, proposal.message
    if message is None or event.conversation is None:
        raise AssertionError("valid proposal without evidence")
    action, conversation = event.operation, event.conversation
    quote = " ".join(event.quote.split())
    fields = dict(proposal.fields)
    if action == "add":
        anchor = conversation, normalize_quote(quote), fields["kind"]
        key = _key(lane, message.key, fields["kind"], normalize_text(fields["statement"]))[:12]
        prior = adds.get(anchor) or _legacy_match(ledger, conversation, message, proposal)
        if prior or key in ledger.items:
            return replace(event, item_id=prior or key, reason="duplicate_add")
        evidence = _evidence(key, conversation, message, quote)
        ledger.items[key] = Item(
            id=key,
            asked=message.sent,
            state="open",
            evidence=(evidence,),
            opening_quote=quote,
            **fields,
        )
        adds[anchor] = key
        return replace(event, item_id=key, applied=True, reason="applied")

    item = _shown_item(ledger, event.item_id)
    if item is None:
        return replace(event, reason="unknown_item")
    if action == "done":
        if item.state == "closed":
            return replace(event, reason="already_closed")
        if _conflicts_with_reopen(item, message, quote):
            return replace(event, reason="reopened_evidence")
        if reason := check(item, message, event.reader):
            return replace(event, reason=reason)
    if action == "reopen":
        if item.state != "closed":
            return replace(event, reason="already_open")
        if reason := LOCKED_CLOSURES.get(item.why):
            root = ledger.items[item.id]
            if root.contest is None or message.sent >= root.contest.sent:
                _record_contest(ledger, root.id, Contest(event.source_version, message.day, event.quote, message.sent))
            return replace(event, reason=reason)
        prior = _closure_evidence(item)
        if message.day < _closed_from(item) or (prior and message.sent <= prior.sent):
            return replace(event, reason="before_close")
        _reopen(ledger, item, message.day)
    elif (
        action == "same"
        and item.state == "closed"
        and item.why == "date_passed"
        and (due := fields.get("due"))
        and due >= message.day
    ):
        _reopen(ledger, item, message.day)

    root = ledger.items[item.id]
    evidence = _evidence(root.id, conversation, message, quote)
    if evidence.id not in {row.id for row in root.evidence}:
        fields["evidence"] = tuple(sorted((*root.evidence, evidence), key=lambda row: row.sent))
    if action == "done":
        fields.update(
            state="closed",
            why=event.why,
            closed_on=message.day,
            closed_at=event.at,
            close_evidence=evidence.id,
        )
    ledger.items[root.id] = replace(root, **fields)
    return replace(event, applied=True, reason="applied")


def _apply_proposals(
    settings: Settings, ledger: Ledger, lane: str, proposals: list[Proposal], usage: list[Usage]
) -> tuple[Ledger, list[Event], dict[Conversation, str]]:
    checks: dict[tuple[str, str, str, str, str], str] = {}

    def check(item: Item, message: Message, proposing_family: str) -> str:
        key = item.id, item.statement, item.asked, message.key, proposing_family
        if key not in checks:
            checks[key] = _confirm(settings, item, message, proposing_family, usage)
        return checks[key]

    failures: dict[Conversation, str] = {}
    blamed: dict[int, Event] = {}

    def sent_order(i: int) -> tuple[str, int]:
        proposal = proposals[i]
        turn = proposal.message.turn if proposal.message is not None else None
        return proposal.event.sent, turn or 0

    order = sorted(range(len(proposals)), key=sent_order)
    # A checker outage leaves that whole conversation due. Reapply its siblings from
    # the slice snapshot, using cached answers for item/message pairs already checked.
    while True:
        working = ledger.copy()
        events = []
        adds: dict[tuple, str] = {}
        for i in order:
            proposal = proposals[i]
            event = proposal.event
            if event.reason:
                events.append(event)
                continue
            if event.conversation in failures:
                events.append(blamed.get(i) or replace(event, reason="conversation_failed"))
                continue
            result = _apply_one(working, lane, proposal, adds, check)
            if result.reason.startswith("check_") and event.conversation is not None:
                failures[event.conversation] = result.reason
                blamed[i] = result
                break
            events.append(result)
        else:
            return working, events, failures


def _pair(first: str, second: str) -> tuple[str, str]:
    return (first, second) if first < second else (second, first)


def _join(ledger: Ledger, keep_id: str, retire_id: str, *, automatic: bool = False) -> bool:
    keep, retire = ledger.resolve(keep_id), ledger.resolve(retire_id)
    if keep is None or retire is None or keep.id == retire.id:
        return False
    if automatic:
        groups = ledger.groups()
        keep_group, retire_group = groups[keep.id], groups[retire.id]
        if any(item.state == "closed" for item in (*keep_group, *retire_group)):
            return False
        if any(_pair(a.id, b.id) in ledger.splits for a in keep_group for b in retire_group):
            return False
    ledger.items[retire.id] = replace(retire, joined_into=keep.id)
    return True


def _descends(ledger: Ledger, item: Item, parent: str) -> bool:
    while item.id != parent and item.joined_into:
        item = ledger.items[item.joined_into]
    return item.id == parent


def _split(ledger: Ledger, item_id: str, evidence_ids: Iterable[str]) -> bool:
    root = ledger.resolve(item_id)
    if root is None:
        return False
    members = ledger.groups()[root.id]
    rows = {e.id: e for item in members for e in item.evidence}
    selected = set(evidence_ids)
    if not selected and item_id != root.id:
        selected = {e.id for item in members if _descends(ledger, item, item_id) for e in item.evidence}
    if not selected or not selected <= rows.keys():
        return False
    if selected == rows.keys():
        raise ValueError(f"open split: item {root.id} would have no evidence")
    for item in members:
        if not item.evidence:
            raise ValueError(f"open split: item {item.id} would have no evidence")
    for item in members:
        if item.id == root.id:
            continue
        branch = {e.id for other in members if _descends(ledger, other, item.id) for e in other.evidence}
        if selected == branch:
            ledger.items[item.id] = replace(item, joined_into="")
            ledger.splits.add(_pair(root.id, item.id))
            return True

    remaining = {item.id: tuple(e for e in item.evidence if e.id not in selected) for item in members}
    for item in members:
        if not remaining[item.id]:
            raise ValueError(f"open split: item {item.id} would have no evidence")
    key = _key(root.id, *sorted(selected))[:12]
    ordinal = 0
    while key in ledger.items:
        ordinal += 1
        key = _key(root.id, str(ordinal), *sorted(selected))[:12]
    moved = tuple(e for e in rows.values() if e.id in selected)
    for item in members:
        if remaining[item.id] != item.evidence:
            ledger.items[item.id] = replace(item, evidence=remaining[item.id])
    opening = min(moved, key=lambda evidence: evidence.sent)
    closure = dict(state="open", why="", closed_on="", closed_at="") if root.why == "looked_settled" else {}
    ledger.items[key] = replace(
        root,
        id=key,
        asked=opening.sent,
        opening_quote=opening.quote,
        evidence=moved,
        marks=(),
        looks=(),
        contest=None,
        lists=(),
        **closure,
    )
    ledger.splits.add(_pair(root.id, key))
    return True


def _is_wish(item: Item, config: OpenList) -> bool:
    """An undated want from the person's own messages that they never asked to have tracked, with no look ahead."""
    return (
        config.wishes_apart
        and item.kind == "wants"
        and not item.due
        and not item.lists
        and not (item.looks and item.looks[-1].next_look)
        and not any(mark.action in ("keep", "reopen") for mark in item.marks)
        and all(evidence.conversation != OWNER_CONVERSATION for evidence in item.evidence)
    )


def _quiet_since(item: Item, day: str, today_text: str) -> str:
    kept = (mark.on for mark in item.marks if mark.action == "keep" and mark.on <= today_text)
    return max(day, item.due, *kept)


def _last_active_day(item: Item, day: str, today: date, config: OpenList) -> str:
    since = date.fromisoformat(_quiet_since(item, day, today.isoformat()))
    return (since + timedelta(days=config.ask_after_days)).isoformat()


def _view(item: Item, day: str, today: date, config: OpenList) -> str | None:
    today_text = today.isoformat()
    if item.state == "closed" and item.closed_on <= today_text:
        return None
    fresh_view = "undated"
    if item.due:
        days_until_due = (date.fromisoformat(item.due) - today).days
        if days_until_due >= 0:
            return "week" if days_until_due <= WEEK_DAYS else "later"
        if _lapses_on_due(item.kind, item.lapses):
            return None
        fresh_view = "overdue"
    elif (today - date.fromisoformat(day)).days <= NEW_DAYS:
        return "new"
    if _is_wish(item, config):
        return "wishes"
    quiet_days = (today - date.fromisoformat(_quiet_since(item, day, today_text))).days
    return fresh_view if quiet_days <= config.ask_after_days else "older"


def _reader_views(
    settings: Settings,
    ledgers: dict[str, Ledger],
    today: date,
    *,
    for_show: bool = False,
    list_name: str | None = None,
    ids: tuple[str, ...] = (),
) -> dict[str, list[ViewEntry]]:
    config = _options(settings)
    direct = list_name is not None or bool(ids)
    readers = {}
    for lane, ledger in ledgers.items():
        entries = []
        if list_name is not None:
            items = _items_by_id(ledger, (item.id for item in ledger.items.values() if list_name in item.lists))
        else:
            items = _items_by_id(ledger, ids) if ids else _combined(ledger)
        for item in items:
            if not direct and not _covered(item, config):
                continue
            day = _local_day(settings.timezone, _latest(item).sent)
            view = _view(item, day, today, config)
            if view is None and not direct and not (for_show and item.state == "open"):
                continue
            kept_on = max((mark.on for mark in item.marks if mark.action == "keep"), default="") if for_show else ""
            entries.append(ViewEntry(item, view, day, kept_on))
        label = f"{lane.capitalize()} reader" if config.second else ""
        readers[label] = entries if ids else sorted(entries, key=lambda row: (row.item.due, row.day, row.item.id))
    return readers


def _items_by_id(ledger: Ledger, ids: Iterable[str]) -> Iterator[Item]:
    # A filed ID can still be used after a join. Its facts follow the surviving line.
    requested = [ledger.items[item_id] for item_id in ids if item_id in ledger.items]
    if requested:
        combined = {item.id: item for item in _combined(ledger)}
        for item in requested:
            root = ledger.resolve(item.id)
            assert root is not None
            yield replace(combined[root.id], id=item.id, lists=item.lists)


def _evidence_lines(item: Item) -> Iterator[str]:
    for evidence in item.evidence:
        origin = ", owner add" if evidence.conversation == OWNER_CONVERSATION else ""
        quote = " ".join(evidence.quote.splitlines())
        yield f"  - `{evidence.id}` (item `{evidence.origin}`, {evidence.sent}{origin}) {quote}"


def _look_line(look: Look, timezone: tzinfo, full: bool) -> str:
    day = _local_day(timezone, look.at)
    parts = [f"Look {day} {look.outcome}", look.where]
    parts.extend(
        f"{label} {value}"
        for label, value, visible in (
            ("Quote", look.quote, full),
            ("Proves", look.proves, True),
            ("Next look", look.next_look, full),
            ("Rule", look.rule, full),
        )
        if visible and value
    )
    return " | ".join(" ".join(part.split()) for part in parts if part)


def _look_lines(item: Item, timezone: tzinfo, full: bool) -> Iterator[str]:
    finding = _finding(item)
    for look in item.looks if full else (finding,) if finding else ():
        yield "  " + _look_line(look, timezone, full)


def _entry_lines(
    row: ViewEntry,
    today: date,
    evidence_ids: bool,
    look_timezone: tzinfo | None = None,
    *,
    show_state: bool = False,
) -> list[str]:
    item = row.item
    evidence = _latest(item)
    due = date.fromisoformat(item.due) if item.due else None
    flags = []
    if show_state and item.state == "closed":
        flags.append("closed")
    if row.view in ("overdue", "older") and due is not None:
        days = (today - due).days
        flags.append(f"overdue {days} {'day' if days == 1 else 'days'}")
    if due == today and _lapses_on_due(item.kind, item.lapses):
        flags.append("ends today")
    if item.sensitive:
        flags.append("sensitive")
    if row.kept_on:
        flags.append(f"kept {row.kept_on}")
    default_move = "other" if item.kind == "waiting" else "owner"
    if item.state == "open" and item.kind in ("owes", "wants", "waiting") and item.move != default_move:
        flags.append("Your move" if item.move == "owner" else "Their move")
    status = "".join(f" **{flag}**" for flag in flags)
    due_text = f"{due:%a %Y-%m-%d}" if due is not None else "—"
    discussed = date.fromisoformat(row.day)
    owner_added = evidence.conversation == OWNER_CONVERSATION
    discussion = (
        f"Added by owner: {discussed:%a %Y-%m-%d}"
        if owner_added
        else f"Last discussed: {discussed:%a %Y-%m-%d} | Conversation: {evidence.title}"
    )
    lines = [
        f"- `{item.id}` {item.statement}{status}",
        f"  Due: {due_text} | People: {', '.join(item.people) or '—'} | {discussion}",
        *(f"  > {line}" for line in evidence.quote.split("\n")),
    ]
    if not owner_added:
        lines.append(f"  [[{evidence.path}]] (`{evidence.citation}`)")
    if evidence_ids:
        lines.extend(_evidence_lines(item))
    if look_timezone is not None:
        lines.extend(_look_lines(item, look_timezone, evidence_ids))
    return lines


def _is_brought(item: Item) -> bool:
    return item.state == "open" and bool(item.looks) and item.looks[-1].outcome == "brought"


def _view_lines(
    entries: list[ViewEntry],
    views: Iterable[str],
    today: date,
    evidence_ids: bool = False,
    look_timezone: tzinfo | None = None,
) -> Iterator[str]:
    for view in views:
        selected = [row for row in entries if row.view == view]
        yield ""
        yield f"## {VIEW_TITLES[view]} ({len(selected)})"
        if not selected:
            yield "None."
        for kind in KINDS:
            group = [row for row in selected if row.item.kind == kind]
            if group:
                yield ""
                yield f"### {kind.capitalize()}"
                for row in group:
                    yield ""
                    yield from _entry_lines(row, today, evidence_ids, look_timezone)


def _count_lines(entries: list[ViewEntry]) -> Iterator[str]:
    counts = Counter((row.view, row.item.kind) for row in entries)
    yield ""
    yield "| View | " + " | ".join(kind.capitalize() for kind in KINDS) + " | Total |"
    yield "| --- |" + " ---: |" * (len(KINDS) + 1)
    for view in VIEW_TITLES:
        cells = [counts[view, kind] for kind in KINDS]
        if view == "wishes" and not sum(cells):
            continue
        yield f"| {view} | " + " | ".join(str(count) for count in (*cells, sum(cells))) + " |"


def _page(settings: Settings, ledgers: dict[str, Ledger], now: datetime, pending: list[Pending]) -> str:
    today = now.date()
    findings = _options(settings).reader_prompt is not None
    waiting = f"{pending[0].conversation[1]} since {pending[0].since}" if pending else "none"
    lines = [
        "# Open list",
        f"Generated {now.isoformat()}",
        f"Covers {', '.join(_options(settings).families)} and owner adds.",
        f"Oldest conversation still waiting: {waiting}",
    ]
    for label, entries in _reader_views(settings, ledgers, today).items():
        if label:
            lines.extend(("", f"## {label}"))
        lines.extend(_count_lines(entries))
        lines.extend(_view_lines(entries, URGENT, today, look_timezone=settings.timezone if findings else None))
        brought = [row for row in entries if findings and _is_brought(row.item) and row.view not in URGENT]
        if brought:
            lines.extend(("", f"## To bring, from the other views ({len(brought)})"))
        for row in brought:
            lines.extend(("", *_entry_lines(row, today, False, settings.timezone)))
    lines.extend(("", "Run `hub open show` to print the other views."))
    return "\n".join(lines) + "\n"


def _words(text: str) -> set[str]:
    decomposed = unicodedata.normalize("NFD", text.casefold())
    folded = "".join(char for char in decomposed if not unicodedata.category(char).startswith("M"))
    return set(re.findall(r"\w+", folded))


def _pending_contest(item: Item) -> Contest | None:
    if item.state != "closed" or item.why not in LOCKED_CLOSURES or item.contest is None:
        return None
    if item.contest.origin != "reader" or item.contest.reopen_words:
        return item.contest
    reviewed_at = item.looks[-1].at if item.looks else ""
    return item.contest if item.contest.sent > reviewed_at else None


def _look_due(
    settings: Settings, config: OpenList, item: Item, latest: Look | None, today: date
) -> tuple[str, str] | None:
    if item.state != "open":
        return (contest.day, "contested") if (contest := _pending_contest(item)) else None
    sent = _latest(item).sent
    day = _local_day(settings.timezone, sent)
    view = _view(item, day, today, config)
    if view is None or view == "wishes":
        return None
    if latest is not None:
        if sent > latest.at:
            return day, "new_message"
        today_text = today.isoformat()
        looked_on = _local_day(settings.timezone, latest.at)
        if view == "older" and not latest.next_look and latest.outcome != "could_not_look":
            waited = today - date.fromisoformat(looked_on) > timedelta(days=config.ask_after_days)
            if looked_on <= _last_active_day(item, day, today, config) or waited:
                return day, "quiet"
        if latest.outcome == "brought" and item.due == today_text:
            return item.due, "answer_due"
        if latest.next_look:
            if latest.next_look <= today_text:
                return latest.next_look, "next_look"
        elif latest.outcome == "could_not_look":
            return (looked_on, "could_not_look") if looked_on < today_text else None
        if latest.next_look or latest.outcome == "moved":
            return (item.due, view) if item.due and looked_on < item.due <= today_text else None
    if view in ("overdue", "week"):
        return item.due, view
    if view == "new":
        return day, view
    if view != "later":
        return sent, "quiet" if view == "older" else "first_look"
    return None


def due(settings: Settings, *, now: datetime) -> list[DueEntry]:
    """List due lines by date, followed by a limited batch of unscheduled looks."""
    today = now.astimezone(settings.timezone).date()
    config = _options(settings)
    with _lock(settings, shared=True):
        ledgers = _ledgers(settings, now)
    rows = []
    first_looks = []
    for ledger in ledgers.values():
        for item in _combined(ledger):
            if not _covered(item, config):
                continue
            latest = item.looks[-1] if item.looks else None
            if need := _look_due(settings, config, item, latest, today):
                when, reason = need
                if reason == "contested" and item.why == "looked_settled":
                    latest = _settling_look(item)
                summary = _look_line(latest, settings.timezone, full=True) if latest is not None else ""
                day = _local_day(settings.timezone, _latest(item).sent)
                quiet = _view(item, day, today, config) == "older"
                row = DueEntry(
                    item.id,
                    item.kind,
                    item.statement,
                    item.due,
                    item.people,
                    summary,
                    reason,
                    item.sensitive,
                    item.contest if reason == "contested" else None,
                    (today - date.fromisoformat(_quiet_since(item, day, today.isoformat()))).days if quiet else 0,
                )
                (first_looks if reason in ("first_look", "quiet") else rows).append((when, row))
    rows.sort(key=lambda pair: (pair[0], pair[1].id))
    priority = {"owes": 0, "waiting": 1}
    first_looks.sort(key=lambda pair: (priority.get(pair[1].kind, 2), pair[0], pair[1].id))
    rows.extend(first_looks[:FIRST_LOOK_LIMIT])
    return [row for _, row in rows]


def show(
    settings: Settings,
    *,
    now: datetime,
    views: Iterable[str] = (),
    kinds: Iterable[str] = (),
    person: str = "",
    list_name: str | None = None,
    ids: tuple[str, ...] = (),
) -> ViewSelection:
    today = now.astimezone(settings.timezone).date()
    wanted = set(views)
    if list_name is not None:
        if wanted:
            raise ValueError("open show: --list cannot be combined with --view")
        list_name = _list_name(list_name)
        if not settings.root.is_dir():
            raise ValueError("open show: hub folder is unavailable")
    if "urgent" in wanted:
        wanted.update(URGENT)
    offered = [view for view in VIEW_TITLES if view != "wishes" or _options(settings).wishes_apart]
    selected = tuple(view for view in VIEW_TITLES if view in (wanted or offered))
    wanted_kinds = set(kinds)
    words = _words(person)
    if person and not words:
        raise ValueError("open show: --person must contain at least one word")
    with _lock(settings, shared=True):
        ledgers = _ledgers(settings, now)
    readers = {}
    kept: list[ViewEntry] | None = [] if "kept" in wanted else None
    brought: list[ViewEntry] | None = [] if "brought" in wanted else None
    for label, entries in _reader_views(settings, ledgers, today, for_show=True, list_name=list_name, ids=ids).items():
        matching = [
            row
            for row in entries
            if (not wanted_kinds or row.item.kind in wanted_kinds)
            and (not words or words <= _words(" ".join((*row.item.people, *(e.title for e in row.item.evidence)))))
        ]
        if list_name is not None or ids:
            readers[label] = matching
        elif selected:
            readers[label] = [row for row in matching if row.view in selected]
        if kept is not None:
            kept.extend(row for row in matching if row.kept_on and row.item.state == "open")
        if brought is not None:
            brought.extend(row for row in matching if _is_brought(row.item))
    for rows in (kept, brought):
        if rows is not None:
            rows.sort(key=lambda row: (not row.item.due, row.item.due, row.item.id))
    return ViewSelection(
        today,
        settings.timezone,
        selected,
        readers,
        kept,
        brought,
        list_name,
        by_id=bool(ids),
    )


def _show_row(item: Item, timezone: tzinfo) -> dict[str, Any]:
    if item.state != "open" and item.why == "looked_settled":
        look = _settling_look(item)
    else:
        look = next((look for look in reversed(item.looks) if look.outcome != "could_not_look"), None)
    return {
        "id": item.id,
        "kind": item.kind,
        "statement": item.statement,
        "people": item.people,
        "due": item.due,
        "state": item.state,
        "move": item.move,
        "lists": item.lists,
        "look": {
            "outcome": look.outcome,
            "day": _local_day(timezone, look.at),
            "where": look.where,
            "quote": look.quote,
            "proves": look.proves,
            "next_look": look.next_look,
            "rule": look.rule,
        }
        if look is not None
        else None,
    }


def list_rows(selection: ViewSelection) -> Iterator[dict[str, Any]]:
    """Project selected lines and their standing looks into the tracker format."""
    seen = set()
    for entries in selection.readers.values():
        for row in entries:
            seen.add(row.item.id)
            yield _show_row(row.item, selection.timezone)
    for entries in (selection.kept, selection.brought):
        for row in entries or ():
            if row.item.id not in seen:
                seen.add(row.item.id)
                yield _show_row(row.item, selection.timezone)


def render_show(selection: ViewSelection, *, evidence_ids: bool = False) -> str:
    if not selection.kept and not selection.brought and not any(selection.readers.values()):
        if selection.by_id:
            return ""
        return "No list entries match.\n" if selection.list_name is not None else "No open entries match.\n"
    lines = [] if selection.list_name is None else [f"## {selection.list_name}"]
    for label, entries in selection.readers.items():
        if label and (entries or not selection.by_id):
            lines.extend(("", f"## {label}"))
        if selection.list_name is None and not selection.by_id:
            lines.extend(
                _view_lines(
                    entries,
                    selection.views,
                    selection.today,
                    evidence_ids,
                    selection.timezone,
                )
            )
            continue
        for row in entries:
            lines.append("")
            lines.extend(
                _entry_lines(
                    row,
                    selection.today,
                    evidence_ids,
                    selection.timezone,
                    show_state=True,
                )
            )
    for heading, rows in (("Kept", selection.kept), ("To bring", selection.brought)):
        if rows is None:
            continue
        lines.extend(("", f"## {heading}"))
        if not rows:
            lines.append("None.")
        for row in rows:
            lines.append("")
            lines.extend(
                _entry_lines(
                    row,
                    selection.today,
                    evidence_ids,
                    selection.timezone,
                )
            )
    return "\n".join(lines).lstrip("\n") + "\n"


def show_closed(
    settings: Settings,
    *,
    now: datetime,
    since: datetime | None = None,
    evidence_ids: bool = False,
    as_json: bool = False,
) -> str:
    cutoff = queue.utc_iso(since) if since is not None else ""
    with _lock(settings, shared=True):
        ledgers = _ledgers(settings, now)
    rows = [
        (item, lane)
        for lane, ledger in ledgers.items()
        for item in _combined(ledger)
        if item.state == "closed" and (not cutoff or item.closed_at > cutoff) and _covered(item, _options(settings))
    ]
    rows.sort(key=lambda row: (row[0].closed_at, row[0].id))
    if as_json:
        return json.dumps([_show_row(item, settings.timezone) for item, _ in rows], ensure_ascii=False) + "\n"
    lines = []
    for item, lane in rows:
        heading = f"- `{item.id}` {item.statement} ({item.why}, {item.closed_at})"
        lines.append(heading + (f" [{lane}]" if len(ledgers) > 1 else ""))
        evidence = _closure_evidence(item)
        if item.why == "date_passed":
            lines.append(f"  Due {item.due}")
        if evidence is None:
            lines.append("  Last item evidence")
            evidence = _latest(item)
        lines.extend(f"  > {line}" for line in evidence.quote.split("\n"))
        if evidence.conversation == OWNER_CONVERSATION:
            lines.append(f"  Added by owner ({evidence.sent})")
        else:
            lines.append(f"  [[{evidence.path}]] (`{evidence.citation}`, {evidence.sent})")
        note = next((mark.note for mark in reversed(item.marks) if mark.action == "close"), "")
        if note and item.why == "owner_closed":
            lines.append(f"  {note}")
        if evidence_ids:
            lines.extend(_evidence_lines(item))
        lines.extend(_look_lines(item, settings.timezone, evidence_ids))
    return "\n".join(lines) + "\n" if lines else "No closed entries match.\n"


def _publish(
    settings: Settings,
    db: sqlite3.Connection,
    ledgers: dict[str, Ledger],
    now: datetime,
    lane: str,
    changed: bool,
    writer: Writer,
    message: str,
    events: Iterable[Event] = (),
) -> None:
    if repository_branch(settings) != settings.branch:
        raise ValueError("hub.branch: repository is not ready")
    config = _options(settings)
    path = settings.root / config.page
    pending = _pending(settings, db, now, ledgers["primary"])
    page = _page(settings, ledgers, now.astimezone(settings.timezone), pending).encode()
    before = path.read_bytes() if path.is_file() else b""
    changes: dict[Path, bytes] = {}
    if changed:
        ledger = ledgers[lane]
        ledger.written_at = queue.utc_iso(now)
        changes[_ledger_path(settings, lane)] = _dump(ledger)
    appended = "".join(json.dumps(asdict(event), ensure_ascii=False) + "\n" for event in events)
    if appended:
        journal = _ledger_path(settings, lane).with_suffix(".journal.jsonl")
        before_journal = journal.read_bytes() if journal.is_file() else b""
        changes[journal] = before_journal + appended.encode()
    if changes or before.split(b"\n", 2)[2:] != page.split(b"\n", 2)[2:]:
        writer(settings, {**changes, path: page}, message)


def _discard(settings: Settings, changes: dict[Path, bytes], message: str) -> None:
    pass


def _reader_template(settings: Settings, path: Path) -> str:
    try:
        text = briefs.worded(settings.brief, path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError) as error:
        raise ValueError(f"open.reader_prompt: cannot read {str(path)!r} ({type(error).__name__})") from error
    fields = {"owner", "day", "rules", "ledger", "closed", "conversations"}
    try:
        names = {name for _, name, _, _ in Formatter().parse(text) if name is not None}
        if names != fields:
            raise ValueError
        librarian.render(text, **dict.fromkeys(fields, "text"))
    except (ValueError, KeyError, IndexError, AttributeError) as error:
        raise ValueError(f"open.reader_prompt: expected placeholders {', '.join(sorted(fields))}") from error
    return text


def _tidy(
    settings: Settings, route: OpenReader, ledger: Ledger, usage: list[Usage], now: datetime
) -> tuple[int, int, tuple[tuple[str, str], ...]]:
    config = _options(settings)
    day = now.astimezone(settings.timezone).date().isoformat()
    open_items = [
        item
        for item in _combined(ledger)
        if item.state == "open" and _covered(item, config) and not _expired(item, day)
    ]
    if not open_items:
        return 0, 0, ()
    allowed = {item.id for item in open_items}
    prompt = librarian.render(briefs.prompt(settings.brief, "open-tidy"), ledger=_prompt_rows(open_items))
    value, failure = _call(settings, route, prompt, usage, "tidy", queue.utc_iso(now), "reader")
    rows = value.get("joins") if value is not None else None
    if not isinstance(rows, list):
        failure = failure or "bad_reply"
        usage[-1] = replace(usage[-1], failure=failure)
        return 0, 0, (("tidy", failure),)
    joined = 0
    for row in rows:
        if not isinstance(row, dict):
            continue
        keep, retire = row.get("keep"), row.get("retire")
        if isinstance(keep, str) and isinstance(retire, str) and keep in allowed and retire in allowed:
            joined += _join(ledger, keep, retire, automatic=True)
    return joined, len(rows) - joined, ()


@dataclass(frozen=True)
class Change:
    ledger: Ledger
    stats: Stats = Stats()
    events: tuple[Event, ...] = ()
    failed: frozenset[Conversation] = frozenset()
    advanced: frozenset[Conversation] = frozenset()


def _sum_stats(left: Stats, right: Stats) -> Stats:
    return Stats(
        left.rewritten + right.rewritten,
        left.retried + right.retried,
        left.dropped + right.dropped,
        left.fallback + right.fallback,
        (*left.failures, *right.failures),
        (*left.usage, *right.usage),
        left.joined + right.joined,
        left.looked + right.looked,
    )


def _refusals(events: Iterable[Event]) -> int:
    return sum(
        bool(event.reason)
        and not event.applied
        and event.reason not in _CHECK_ERRORS
        and event.reason != "retry_requested"
        for event in events
    )


def _read_slice(
    settings: Settings,
    lane: str,
    route: OpenReader,
    ledger: Ledger,
    day: str,
    now: datetime,
    rules: str,
    batches: list[Batch],
    candidates: dict[Conversation, Pending],
    unread: dict[Conversation, set[str]],
    *,
    reader_template: str | None = None,
) -> Change:
    config = _options(settings)
    at = queue.utc_iso(now)
    working = ledger
    events = _expire(settings, working, day, at)
    stats = Stats()
    failures: dict[Conversation, str] = {}
    if batches:
        template = reader_template or briefs.prompt(settings.brief, "open")
        packed = list(_pack(batches, config.read_chars))

        def read(snapshot: Ledger, group: tuple[Batch, ...]) -> tuple[Read, int]:
            prompt = _prompt(settings, snapshot, template, rules, group, day)
            return _read_routes(settings, route, prompt, snapshot, group, at)

        def settle(reads: Iterable[tuple[tuple[Batch, ...], tuple[Read, int]]]) -> None:
            nonlocal working, stats
            proposals = []
            for group, (result, fallback) in reads:
                if result.failure:
                    failures.update((batch.conversation, result.failure) for batch in group)
                failures.update(result.check_failures)
                proposals.extend(result.proposals)
                stats = _sum_stats(
                    stats,
                    Stats(
                        retried=int(result.retried),
                        dropped=result.dropped,
                        fallback=fallback,
                        usage=result.usage,
                    ),
                )
            checks: list[Usage] = []
            working, applied, rejected = _apply_proposals(settings, working, lane, proposals, checks)
            failures.update(rejected)
            events.extend(applied)
            events.extend(_expire(settings, working, day, at))
            stats = _sum_stats(stats, Stats(dropped=_refusals(applied), usage=tuple(checks)))

        if config.workers == 1:
            for group in packed:
                settle(((group, read(working, group)),))
        else:
            with ThreadPoolExecutor(max_workers=config.workers) as pool:
                settle(zip(packed, pool.map(lambda group: read(ledger, group), packed), strict=True))
    processed = {
        batch.conversation: {message.key for message in batch.messages}
        for batch in batches
        if batch.conversation not in failures
    }
    advanced = set()
    for conversation, candidate in candidates.items():
        remaining = unread[conversation]
        cursor = working.cursors.get(conversation, Cursor())
        consumed = set(cursor.processed) | processed.get(conversation, set())
        if conversation not in failures and (not remaining or conversation in processed) and remaining <= consumed:
            turns = tuple(sorted(consumed)) if conversation[0] == "meeting" else ()
            working.cursors[conversation] = Cursor(candidate.position, turns)
        elif conversation in processed:
            working.cursors[conversation] = Cursor(cursor.position, tuple(sorted(consumed)), candidate.start)
        else:
            continue
        advanced.add(conversation)
    stats = replace(stats, failures=tuple((conversation[1], code) for conversation, code in failures.items()))
    return Change(working, stats, tuple(events), frozenset(failures), frozenset(advanced))


def _latest_filings(settings: Settings, db: sqlite3.Connection, now: datetime) -> dict[Conversation, list[Filing]]:
    latest = {}
    for conversation, filing in _filings(settings, db, now):
        latest.setdefault(conversation, {})[filing.source.source_id] = filing
    return {key: list(filings.values()) for key, filings in latest.items()}


@dataclass
class LookSources:
    conversations: dict[Conversation, list[Filing]]
    by_path: dict[str, Filing]
    history: dict[Conversation, tuple[str, tuple[Message, ...], set[queue.Source]]] = field(default_factory=dict)
    files: dict[Filing, tuple[Message, ...] | None] = field(default_factory=dict)

    def messages(
        self,
        settings: Settings,
        conversation: Conversation,
        oldest_day: str,
    ) -> tuple[tuple[Message, ...], set[queue.Source]]:
        cached = self.history.get(conversation)
        if cached is not None and cached[0] <= oldest_day:
            return cached[1], cached[2]

        selected: dict[Filing, tuple[Message, ...]] = {}
        unavailable = set()
        older_lines = 0
        ordered = sorted(self.conversations.get(conversation, ()), key=lambda entry: (entry.day, entry.position))
        for filing in reversed(ordered):
            older = bool(filing.day and filing.day < oldest_day)
            if older and older_lines >= CHECK_CONTEXT_LINES:
                continue
            if filing not in self.files:
                self.files[filing] = _file_messages(settings, filing)
            rows = self.files[filing]
            if rows is None:
                unavailable.add(filing.source)
                continue
            selected[filing] = rows
            if older:
                older_lines += sum(bool(line.strip()) for message in rows for line in message.text.splitlines())

        messages = (
            message for filing in sorted(selected, key=lambda entry: entry.position) for message in selected[filing]
        )
        history = tuple(_with_check_context(messages))
        self.history[conversation] = oldest_day, history, unavailable
        return history, unavailable


def _look_batches(
    settings: Settings,
    item: Item,
    sources: LookSources,
    paths: Iterable[str],
    at: str,
) -> tuple[Batch, ...] | None:
    related = {
        filing
        for evidence in item.evidence
        if evidence.conversation != OWNER_CONVERSATION
        for filing in sources.conversations.get(evidence.conversation, ())
    }
    related.update(sources.by_path[path] for path in paths if path in sources.by_path)
    wanted: dict[Conversation, set[queue.Source]] = {}
    oldest_day = _local_day(settings.timezone, item.asked)
    for filing in related:
        if filing.source.family != "meeting" and (not filing.day or filing.day >= oldest_day):
            source = filing.source
            conversation, _ = _conversation(source.family, source.source_id)
            wanted.setdefault(conversation, set()).add(source)
    batches = []
    for conversation, files in sorted(wanted.items()):
        history, unavailable = sources.messages(settings, conversation, oldest_day)
        if files & unavailable:
            return None
        rows = tuple(message for message in history if message.source in files and item.asked < message.sent <= at)
        if rows:
            batches.append(Batch(conversation, "", rows))
    return tuple(batches)


def _search_for_item(
    settings: Settings, db: sqlite3.Connection, item: Item, today: date, meeting_paths: set[str]
) -> tuple[tuple[str, ...], str]:
    answer = reader.search_answer(settings, db, item.statement, k=10, as_of=today)
    hits = [hit for hit in answer.hits if hit.path != _options(settings).page and hit.path not in meeting_paths]
    records = [
        record for record in answer.records if record.day <= today.isoformat() and record.source not in meeting_paths
    ]
    paths = (*(hit.path for hit in hits), *(record.source for record in records))
    # The index guides the search. Any closing quote must be in the as-of source version.
    hints = json.dumps(
        {
            "hits": [
                {"path": hit.path, "title": hit.title, "excerpt": hit.excerpt}
                for hit in hits
                if not _rundown_path(settings, hit.path)
            ],
            "records": [
                {"source": record.source, "day": record.day, "statement": record.statement}
                for record in records
                if not _rundown_path(settings, record.source)
            ],
        },
        ensure_ascii=False,
    )
    return paths, hints


def _look_needed(settings: Settings, ledger: Ledger, item: Item, today: date) -> bool:
    if item.state != "open" or not _covered(item, _options(settings)):
        return False
    touched = max(
        _local_day(settings.timezone, _latest(item).sent),
        *(mark.on for mark in item.marks if mark.action not in ("file", "unfile")),
        "",
    )
    return (
        item.id not in ledger.looked
        or bool(item.due and item.due < today.isoformat())
        or touched <= (today - timedelta(days=LOOK_DAYS)).isoformat()
    )


def _look_new(batches: tuple[Batch, ...], checked: set[str]) -> tuple[tuple[Batch, ...], str]:
    new = []
    prior = []
    for batch in batches:
        messages = tuple(message for message in batch.messages if message.key not in checked)
        earlier = "\n\n".join(message.text for message in batch.messages if message.key in checked)
        if messages:
            new.append(replace(batch, messages=messages, context=earlier))
        elif earlier:
            prior.append(f"{batch.messages[-1].title}\n{earlier}")
    return tuple(new), "\n\n".join(prior)


@dataclass(frozen=True)
class LookRead:
    item_id: str
    batches: tuple[Batch, ...]
    prompt: librarian.Prompt


def _look(
    settings: Settings,
    evidence_at: datetime,
    lane: str,
    route: OpenReader,
    ledger: Ledger,
    now: datetime,
    sources: LookSources,
    candidate_ids: tuple[str, ...],
) -> Change:
    at = queue.utc_iso(now)
    today = evidence_at.astimezone(settings.timezone).date()
    events = _expire(settings, ledger, today.isoformat(), at)
    stats = Stats()
    available = {item.id: item for item in _combined(ledger)}
    candidates = [
        item
        for key in candidate_ids
        if (item := available.get(key)) is not None and _look_needed(settings, ledger, item, today)
    ]
    if not candidates:
        return Change(ledger, events=tuple(events))
    try:
        searched = index.open_db(settings)
    except sqlite3.Error:
        return Change(ledger, Stats(failures=(("look", "search_unavailable"),)), tuple(events))
    reads = []
    meeting_paths = {path for path, filing in sources.by_path.items() if filing.source.family == "meeting"}
    template = briefs.prompt(settings.brief, "open-look")
    with closing(searched):
        for item in candidates:
            try:
                paths, hints = _search_for_item(settings, searched, item, today, meeting_paths)
            except (sqlite3.Error, OSError, ValueError):
                stats = _sum_stats(stats, Stats(failures=((item.id, "search_unavailable"),)))
                continue
            batches = _look_batches(settings, item, sources, paths, queue.utc_iso(evidence_at))
            if batches is None:
                stats = _sum_stats(stats, Stats(failures=((item.id, "source_unavailable"),)))
                continue
            batches, earlier = _look_new(batches, set(ledger.looked.get(item.id, ())))
            if batches:
                prompt = librarian.render(
                    template,
                    item=json.dumps(_line(item), ensure_ascii=False),
                    search=hints,
                    checked=earlier,
                    conversations=_blocks(batches),
                )
                reads.append(LookRead(item.id, batches, prompt))

    snapshot = ledger.copy()

    def read(work: LookRead) -> Change:
        item_id = work.item_id
        result, fallback = _read_routes(settings, route, work.prompt, snapshot, work.batches, at, item_id)
        called = Stats(
            retried=int(result.retried),
            dropped=result.dropped,
            fallback=fallback,
            failures=((item_id, result.failure),) if result.failure else (),
            usage=result.usage,
            looked=1,
        )
        if result.failure:
            return Change(snapshot, called, tuple(proposal.event for proposal in result.proposals))
        checks: list[Usage] = []
        checked, events, failures = _apply_proposals(settings, snapshot, lane, list(result.proposals), checks)
        if not failures:
            message_keys = {message.key for batch in work.batches for message in batch.messages}
            checked.looked[item_id] = tuple(sorted(message_keys.union(snapshot.looked.get(item_id, ()))))
        verified = Stats(
            dropped=_refusals(events),
            failures=tuple((item_id, code) for code in failures.values()),
            usage=tuple(checks),
        )
        return Change(checked, _sum_stats(called, verified), tuple(events))

    # Look proposals can only close their own candidate, so the checks can run alongside the reads.
    with ThreadPoolExecutor(max_workers=_options(settings).workers) as pool:
        for work, result in zip(reads, pool.map(read, reads), strict=True):
            item_id = work.item_id
            ledger.items[item_id] = result.ledger.items[item_id]
            if item_id in result.ledger.looked:
                ledger.looked[item_id] = result.ledger.looked[item_id]
            stats = _sum_stats(stats, result.stats)
            events.extend(result.events)
    return Change(ledger, stats, tuple(events))


Key = TypeVar("Key")
Value = TypeVar("Value")


def _merge_changes(target: dict[Key, Value], old: dict[Key, Value], new: dict[Key, Value]) -> None:
    for key in old.keys() - new.keys():
        target.pop(key, None)
    target.update((key, value) for key, value in new.items() if old.get(key) != value)


def _rebase(current: Ledger, previous: Ledger, latest: Ledger) -> Ledger:
    # In a dry run, retain earlier simulated slices while incorporating intervening owner edits.
    if current == previous:
        return latest.copy()
    result = current.copy()
    _merge_changes(result.items, previous.items, latest.items)
    _merge_changes(result.cursors, previous.cursors, latest.cursors)
    _merge_changes(result.looked, previous.looked, latest.looked)
    result.splits.difference_update(previous.splits - latest.splits)
    result.splits.update(latest.splits - previous.splits)
    return result


def _take_pass_lock(fd: int, wait: float) -> bool:
    deadline = monotonic() + wait
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            remaining = deadline - monotonic()
            if remaining <= 0:
                return False
            sleep(min(1, remaining))
        else:
            return True


def run(
    settings: Settings,
    db: sqlite3.Connection,
    *,
    now: datetime | None = None,
    second: bool = False,
    limit: int | None = None,
    dry_run: bool = False,
    tidy: bool = False,
    look: bool = False,
) -> Stats:
    config = _options(settings)
    route = config.second if second else config.reader
    if route is None:
        raise ValueError("open: configure [open.second] to run --second")
    lane = "second" if second else "primary"
    lock_name = "open-second.lock" if second else "open.lock"
    path = _ledger_path(settings, lane)
    writer = _discard if dry_run else write_commit

    with (settings.state / lock_name).open("a+b") as pass_lock:
        if not _take_pass_lock(pass_lock.fileno(), LOOK_LOCK_WAIT_SECONDS if look else 0):
            return Stats(failures=(("look", "busy"),)) if look else Stats()
        read_at = now or datetime.now(UTC)
        rules = _rules(config)
        own_reader = config.reader_prompt if not (tidy or look) else None
        template = _reader_template(settings, own_reader) if own_reader else None
        with _lock(settings, shared=True):
            original = _load(path)
            if original.written_at > queue.utc_iso(read_at):
                raise ValueError("open: --now precedes the stored ledger")
            current = original.copy()
            if not original.written_at and not tidy:
                current.items.update(_legacy_marks(settings, read_at))
            pending = [] if tidy or look else _pending(settings, db, read_at, current)
        added_this_pass: set[str] = set()

        def update(change: Callable[[Ledger, datetime], Change], description: str) -> Change:
            nonlocal current, original
            abandoned: list[Event] = []
            usage: list[Usage] = []
            while True:
                changed = change(current.copy(), now or datetime.now(UTC))
                usage.extend(changed.stats.usage)
                with _lock(settings):
                    disk = _load(path)
                    if disk != original:
                        current = _rebase(current, original, disk)
                        original = disk
                        abandoned.extend(
                            replace(event, applied=False, reason="slice_changed") if event.applied else event
                            for event in changed.events
                        )
                        continue
                    publish_at = now or datetime.now(UTC)
                    stamp = queue.utc_iso(publish_at)
                    added_this_pass.update(
                        event.item_id for event in changed.events if event.applied and event.operation == "add"
                    )
                    closes = {
                        event.item_id: event for event in changed.events if event.applied and event.operation == "done"
                    }
                    for item_id, event in closes.items():
                        item = changed.ledger.items.get(item_id)
                        if item and item.closed_at == event.at:
                            closed_at = event.sent if event.sent and item_id in added_this_pass else stamp
                            changed.ledger.items[item_id] = replace(item, closed_at=closed_at)
                    applied = (replace(event, at=stamp) if event.applied else event for event in changed.events)
                    ledgers = _ledgers(settings, publish_at)
                    ledgers[lane] = changed.ledger
                    _publish(
                        settings,
                        db,
                        ledgers,
                        publish_at,
                        lane,
                        changed.ledger != current or current != original,
                        writer,
                        description,
                        (*abandoned, *applied),
                    )
                    current = changed.ledger
                    original = _load(path)
                    return replace(changed, stats=replace(changed.stats, usage=tuple(usage)))

        if tidy:

            def join(ledger: Ledger, stamp: datetime) -> Change:
                usage: list[Usage] = []
                joined, dropped, failures = _tidy(settings, route, ledger, usage, stamp)
                return Change(ledger, Stats(joined=joined, dropped=dropped, failures=failures, usage=tuple(usage)))

            return update(join, "open: tidy ledger").stats
        if look:
            today = read_at.astimezone(settings.timezone).date()
            candidates = tuple(item.id for item in _combined(current) if _look_needed(settings, current, item, today))
            filings = _latest_filings(settings, db, read_at) if candidates else {}
            sources = LookSources(
                filings, {filing.source.path: filing for files in filings.values() for filing in files}
            )
            stats = Stats()
            for offset in range(0, len(candidates) or 1, LOOK_CHUNK_SIZE):
                chunk = candidates[offset : offset + LOOK_CHUNK_SIZE]
                result = update(
                    lambda ledger, stamp, chunk=chunk: _look(
                        settings, read_at, lane, route, ledger, stamp, sources, chunk
                    ),
                    "open: look forward",
                )
                stats = _sum_stats(stats, result.stats)
            return stats

        today = read_at.astimezone(settings.timezone).date().isoformat()
        failures = set()
        all_messages = {}
        candidates = {}
        held, probe = _held_by_checks(settings, lane, pending)
        for candidate in [candidate for candidate in pending if candidate.conversation not in held][:limit]:
            conversation = candidate.conversation
            cursor = current.cursors.get(conversation, Cursor())
            found = _messages(settings, candidate, cursor, today)
            if found is None:
                failures.add(conversation)
            else:
                all_messages[conversation] = found
                candidates[conversation] = candidate
        stats = Stats(
            failures=(
                *((name, "source_unavailable") for _, name in sorted(failures)),
                *((name, "check_reader_failed") for _, name in sorted(held)),
            ),
            usage=probe,
        )
        unread = {key: messages[1] for key, messages in all_messages.items()}
        days = _day_batches(all_messages)
        days.setdefault(today, [])
        advanced = set()
        for day, batches in sorted(days.items()):
            active = [batch for batch in batches if batch.conversation not in failures]
            relevant = {batch.conversation: candidates[batch.conversation] for batch in active}
            if day == today:
                relevant.update((key, candidate) for key, candidate in candidates.items() if not unread[key])
            result = update(
                lambda ledger, stamp, day=day, active=active, relevant=relevant: _read_slice(
                    settings,
                    lane,
                    route,
                    ledger,
                    day,
                    stamp,
                    rules,
                    active,
                    relevant,
                    unread,
                    reader_template=template,
                ),
                f"open: publish ledger for {day}",
            )
            stats = _sum_stats(stats, result.stats)
            failures.update(result.failed)
            advanced.update(result.advanced)
        return replace(stats, rewritten=len(advanced))


def add(
    settings: Settings,
    db: sqlite3.Connection,
    kind: str,
    statement: str,
    *,
    now: datetime,
    due: str | None = None,
    lapses: bool = False,
    people: Iterable[str] = (),
    words: str | None = None,
    sensitive: bool = False,
    lists: Iterable[str] = (),
) -> tuple[str, bool]:
    if not _statement(statement):
        raise ValueError("open add: --statement must be one nonempty line")
    if due is not None and not _day(due):
        raise ValueError("open add: --due must be YYYY-MM-DD")
    if lapses and due is None:
        raise ValueError("open add: --lapses requires --due")
    if words is not None and not words.strip():
        raise ValueError("open add: --words must not be blank")
    fields = _add_fields(
        dict(
            kind=kind,
            statement=statement,
            due=due or "",
            people=list(people),
            move="other" if kind == "waiting" else "owner",
            lapses=lapses,
            sensitive=sensitive,
        )
    )
    if fields is None:
        raise ValueError("open add: invalid item fields")

    config = _options(settings)
    today = now.astimezone(settings.timezone).date()
    at = queue.utc_iso(now)
    normalized = normalize_text(statement)
    quote = statement if words is None else words
    names = tuple(dict.fromkeys(map(_list_name, lists)))
    candidate = Item(id="", asked=at, state="open", evidence=(), opening_quote=quote, lists=names, **fields)
    if _view(candidate, today.isoformat(), today, config) is None:
        raise ValueError("open add: due date has passed")

    lane = "primary"
    with _lock(settings):
        ledger = _load(_ledger_path(settings, lane))
        if ledger.written_at > at:
            raise ValueError("open: --now precedes the stored ledger")
        if not ledger.written_at:
            ledger.items.update(_legacy_marks(settings, now))
        for item in _combined(ledger):
            if (
                _covered(item, config)
                and normalize_text(item.statement) == normalized
                and _view(item, _local_day(settings.timezone, _latest(item).sent), today, config) is not None
            ):
                if names:
                    filed = {name for member in ledger.groups()[item.id] for name in member.lists}
                    missing = tuple(name for name in names if name not in filed)
                    if missing:
                        ledger.items[item.id] = _file_on_lists(ledger.items[item.id], missing, today.isoformat())
                        ledgers = _ledgers(settings, now)
                        ledgers[lane] = ledger
                        _publish(settings, db, ledgers, now, lane, True, write_commit, "open: record owner's file")
                return item.id, False

        item_id = _key("owner", at, normalized)[:12]
        ordinal = 0
        while item_id in ledger.items:
            ordinal += 1
            item_id = _key("owner", at, normalized, str(ordinal))[:12]
        evidence = Evidence(_key(item_id, quote), item_id, OWNER_CONVERSATION, "", "", "", at, quote)
        ledger.items[item_id] = replace(candidate, id=item_id, evidence=(evidence,))
        event = Event(item_id, "add", "owner_added", "", at, quote, "owner", at, applied=True, reason="applied")
        ledgers = _ledgers(settings, now)
        ledgers[lane] = ledger
        _publish(settings, db, ledgers, now, lane, True, write_commit, "open: record owner's add", (event,))
        return item_id, True


@dataclass(frozen=True)
class ActionResult:
    item_id: str
    reason: str = "applied"
    look: Look | None = None

    def __bool__(self) -> bool:
        return self.reason == "applied"


def _settled_refusal(item: Item, reason: str = "settled_with_proof") -> ActionResult:
    return ActionResult(item.id, reason, _settling_look(item))


def _restates_proof(item: Item, record: Look) -> bool:
    proof = _settling_look(item)
    return proof is not None and normalize_quote(record.quote) == normalize_quote(proof.quote)


def _closed_look_refusal(item: Item, record: Look) -> ActionResult | None:
    if item.why != "looked_settled":
        allowed = ("settled", "moved") if _pending_contest(item) else ("could_not_look",)
        return None if record.outcome in allowed else ActionResult(item.id, "already_closed")
    if record.outcome not in ("moved", "settled"):
        return _settled_refusal(item)
    if _restates_proof(item, record):
        # A round that finds the proof standing clears the contest; otherwise a contested line stays due.
        return None if record.outcome == "settled" and _pending_contest(item) else _settled_refusal(item)
    words = normalize_quote(record.quote)
    if record.outcome == "settled" and record.at <= item.closed_at:
        return _settled_refusal(item, "newer_look_required")
    if record.outcome == "moved" and (contest := item.contest) and words:
        for contested in (normalize_quote(contest.quote), normalize_quote(contest.reopen_words)):
            if contested and (contested in words or words in contested):
                return _settled_refusal(item, "contested_quote")
    return None


def _check_look(settings: Settings, record: Look, today: str, *, reopening: bool, require_source: bool) -> str:
    outcome = record.outcome
    if outcome not in LOOK_OUTCOMES:
        return "invalid_outcome"
    if (outcome in ("settled", "moved", "brought", "could_not_look") or reopening) and not record.where.strip():
        return "where_required"
    if outcome in ("moved", "brought", "could_not_look") and not record.proves.strip():
        return "proves_required"
    if record.next_look and not _day(record.next_look):
        return "invalid_next_look"
    # A moved line with no next look waits for new words, its due date or the quiet window.
    dated = outcome == "brought" or (outcome == "moved" and record.next_look)
    if dated and record.next_look <= today:
        return "next_look_must_be_later"
    if outcome == "let_go" and not record.rule.strip():
        return "rule_required"
    if record.quote.strip() and _rundown_where(settings, record.where.strip()):
        return "report_not_citable"
    if outcome == "settled" or reopening:
        if not normalize_quote(record.quote):
            return "quote_required"
        return _check_source_quote(settings.root, record.where.strip(), record.quote, require_file=require_source)
    return ""


def _rundown_path(settings: Settings, path: str | Path) -> bool:
    return Path(path).is_relative_to(Path(settings.layout.sources) / RUNDOWNS)


def _rundown_where(settings: Settings, where: str) -> bool:
    if where.startswith("[[") and where.endswith("]]"):
        where = where[2:-2].strip()
    if where.startswith(f"{RUNDOWNS}:"):
        return True
    try:
        path = (settings.root / where).resolve()
        return path.is_relative_to(settings.root) and _rundown_path(settings, path.relative_to(settings.root))
    except (OSError, RuntimeError, ValueError):
        return False


def _check_source_quote(root: Path, where: str, quote: str, *, require_file: bool = False) -> str:
    linked = where.startswith("[[") and where.endswith("]]")
    if linked:
        where = where[2:-2].strip()
    if re.fullmatch(r"[\w-]+:\S+@[^@\s]+", where):
        return "source_not_found"
    path_required = (
        require_file
        or linked
        or ("/" in where and where.lower().endswith(".md"))
        or where.startswith(("sources/", "raw/", "records/", "documents/", "subjects/"))
    )
    try:
        path = (root / where).resolve()
        if not path.is_relative_to(root) or not path.is_file():
            return "source_not_found" if path_required else ""
        words = normalize_quote(quote)
        if not words or words not in normalize_quote(path.read_text(encoding="utf-8")):
            return "quote_not_in_source"
    except (FileNotFoundError, RuntimeError):
        return "source_not_found"
    except (OSError, ValueError):
        return "source_unreadable"
    return ""


def _apply_look(ledger: Ledger, item: Item, record: Look, today: str, *, reopening: bool) -> tuple[Event, ...]:
    operation, why = "", ""
    if reopening:
        _reopen(ledger, item, today, record.at)
        operation, why = "reopen", "moved"
    root = ledger.items[item.id]
    if record.outcome in ("settled", "let_go"):
        why = "looked_settled" if record.outcome == "settled" else "let_go"
        root = replace(
            root, state="closed", why=why, closed_on=today, closed_at=record.at, close_evidence="", contest=None
        )
        if item.state == "open":
            operation = "done"
    ledger.items[item.id] = replace(root, looks=(*root.looks, record))
    if operation:
        return (
            Event(item.id, operation, why, "", "", record.quote, "agent", record.at, applied=True, reason="applied"),
        )
    return ()


def look(
    settings: Settings,
    db: sqlite3.Connection,
    item_id: str,
    outcome: str,
    *,
    now: datetime,
    where: str,
    quote: str = "",
    proves: str = "",
    next_look: str | None = None,
    rule: str = "",
) -> ActionResult:
    today = now.astimezone(settings.timezone).date().isoformat()
    record = Look(queue.utc_iso(now), outcome, where, quote, proves, next_look or "", rule)
    config = _options(settings)
    with _lock(settings):
        ledgers = _ledgers(settings, now)
        for lane, ledger in ledgers.items():
            item = _shown_item(ledger, item_id)
            if item is None or not _covered(item, config):
                continue
            closed = item.state == "closed"
            settled = closed and item.why == "looked_settled"
            reopening = closed and outcome == "moved"
            refused = _closed_look_refusal(item, record) if closed else None
            if refused is None and (
                reason := _check_look(
                    settings,
                    record,
                    today,
                    reopening=reopening,
                    require_source=settled and not _restates_proof(item, record),
                )
            ):
                cited = settled and reason != "report_not_citable"
                refused = _settled_refusal(item, reason) if cited else ActionResult(item.id, reason)
            if refused is not None:
                if settled and refused.reason != "report_not_citable":
                    contest_quote = quote if quote.strip() else (rule if outcome == "let_go" else proves)
                    contest = Contest(where or outcome, today, contest_quote, record.at, "look")
                    if _record_contest(ledger, item.id, contest):
                        _publish(settings, db, ledgers, now, lane, True, write_commit, "open: contest a settled look")
                return refused
            events = _apply_look(ledger, item, record, today, reopening=reopening)
            _publish(settings, db, ledgers, now, lane, True, write_commit, "open: record a look", events)
            return ActionResult(item.id, look=record)
    return ActionResult(item_id, "unknown_item")


def mark(
    settings: Settings,
    db: sqlite3.Connection,
    item_id: str,
    action: str,
    *,
    now: datetime,
    on: date | None = None,
    note: str = "",
    targets: tuple[str, ...] = (),
    said: str = "",
) -> ActionResult:
    config = _options(settings)
    filing = action in ("file", "unfile")
    if filing:
        note = _list_name(note)
    today = now.astimezone(settings.timezone).date()
    on = on or today
    if on > today:
        raise ValueError("open: close date must not be in the future")
    at = queue.utc_iso(now)
    with _lock(settings):
        ledgers = _ledgers(settings, now)
        for lane, ledger in ledgers.items():
            events = []
            recorded_id = item_id
            reopened = None
            if action == "join":
                changed = _join(ledger, item_id, targets[0])
            elif action == "split":
                changed = _split(ledger, item_id, targets)
            elif filing:
                root = ledger.resolve(item_id)
                if root is None:
                    continue
                if action == "file":
                    original = ledger.items[item_id]
                    if note in original.lists:
                        return ActionResult(item_id)
                    ledger.items[item_id] = _file_on_lists(original, (note,), on.isoformat())
                else:
                    filed = [member for member in ledger.groups()[root.id] if note in member.lists]
                    if not filed:
                        return ActionResult(item_id, "not_on_list")
                    filing_mark = Mark(action, on.isoformat(), note)
                    for member in filed:
                        ledger.items[member.id] = replace(
                            member,
                            lists=tuple(name for name in member.lists if name != note),
                            marks=(*member.marks, filing_mark),
                        )
                changed = True
            else:
                item = _shown_item(ledger, item_id)
                if item is None or not _covered(item, config):
                    continue
                if action == "reopen" and item.why == "looked_settled":
                    words = re.findall(r"\w+", normalize_quote(said))
                    pending = re.findall(r"\w+", normalize_quote(item.contest.reopen_words)) if item.contest else []
                    if pending and (not words or words == pending):
                        return _settled_refusal(item, "reopen_answer_required")
                    if not words:
                        return _settled_refusal(item)
                    if not pending:
                        contest = Contest("person's own words", today.isoformat(), said, at, "said", said)
                        _record_contest(ledger, item.id, contest)
                        _publish(settings, db, ledgers, now, lane, True, write_commit, "open: contest a settled look")
                        return _settled_refusal(item, "reopen_contested")
                changed = _mark_item(
                    settings,
                    config,
                    ledger,
                    item_id,
                    item,
                    Mark(action, on.isoformat(), note),
                    today,
                    at,
                )
                if changed and action in ("close", "reopen"):
                    recorded_id = item.id
                    if action == "reopen" and said.strip():
                        root = ledger.items[item.id]
                        reopened = Look(at, "reopened", "person's own words", said)
                        ledger.items[root.id] = replace(root, looks=(*root.looks, reopened))
                    why = "owner_closed" if action == "close" else "owner_reopened"
                    events.append(
                        Event(
                            item.id,
                            "done" if action == "close" else action,
                            why,
                            "",
                            "",
                            "",
                            "owner",
                            at,
                            applied=True,
                            reason="applied",
                        )
                    )
            if changed:
                _publish(settings, db, ledgers, now, lane, True, write_commit, f"open: record owner's {action}", events)
                return ActionResult(recorded_id, look=reopened)
    return ActionResult(item_id, "unknown_item")


def _mark_item(
    settings: Settings,
    config: OpenList,
    ledger: Ledger,
    item_id: str,
    item: Item,
    mark: Mark,
    today: date,
    at: str,
) -> bool:
    if mark.action == "reopen":
        if item.state != "closed":
            return False
        _reopen(ledger, item, today.isoformat(), at)
    elif _view(item, _local_day(settings.timezone, _latest(item).sent), today, config) is None:
        return False
    original = ledger.items[item_id]
    fields = (
        dict(state="closed", closed_on=mark.on, why="owner_closed", closed_at=at, close_evidence="")
        if mark.action == "close"
        else {}
    )
    ledger.items[item_id] = replace(original, marks=(*original.marks, mark), **fields)
    return True
