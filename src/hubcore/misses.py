"""Count the promises and asks in the owner's sent messages that the open list never carried.

A second model family reads a week of sent texts, chat and mail without seeing the list, then matches what it
found to the list. The count changes nothing on the list.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
from collections import Counter
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

from hubcore import briefs, librarian, openlist
from hubcore.mail_keys import owner_frame
from hubcore.openlist import Conversation, Ledger, Message
from hubcore.publish import normalize_quote
from hubcore.settings import OpenReader, Settings, SettingsError

FAMILIES = ("texts", "chat", "mail")
STATE = "misses"
CONTEXT_LINES = 40
CONTEXT_DAYS = 3
READ_CHARS = 20000
LATER_CHARS = 200000
_HEADING = re.compile(r"^\*\*(?P<name>.+?)(?:\*\*)? — ")
# The address right before the time. A display name can hold another address, and a sender Gmail did
# not confirm has a mark after the address, so neither matches as the owner.
_MAIL_HEADING = re.compile(r"\*\*(?:.*<)?([^<>\s]+@[^<>\s]+)>?\*\* — \S+")
_CHAT_ID = re.compile(r" \([A-Z0-9]+\)$")


@dataclass(frozen=True)
class Found:
    """One promise or ask, and the list line that carries it. An empty line is a miss."""

    kind: str
    what: str
    quote: str
    sent: str
    conversation: str
    title: str
    path: str
    line: str = ""
    why: str = ""
    # Why it does not count: the later words that settled it that day, "due that day" or "nothing lost".
    left_out: str = ""


@dataclass(frozen=True)
class Read:
    found: tuple[Found, ...] = ()
    unusable: int = 0
    failed: str = ""


@dataclass(frozen=True)
class Count:
    week: str
    taken_at: str
    judge_family: str
    sent_messages: int
    conversations: int
    found: tuple[Found, ...] = ()
    left_out: tuple[Found, ...] = ()
    # What the judge listed without every field or a quote from the owner's own messages, and unreadable files.
    unusable: int = 0
    unread: int = 0

    @property
    def missed(self) -> tuple[Found, ...]:
        return tuple(row for row in self.found if not row.line)

    def line(self, agent: str) -> str:
        kinds = [row.kind for row in self.missed]
        unsure = [
            f"; {number} {what}"
            for number, what in ((self.unusable, "more could not be used"), (self.unread, "files could not be read"))
            if number
        ]
        return (
            f"{agent}, week of {self.week}: the open list missed {len(self.missed)} of {len(self.found)} "
            f"promises and asks in {self.sent_messages} sent messages "
            f"(promises {kinds.count('promise')}, asks {kinds.count('ask')})" + "".join(unsure)
        )


@dataclass(frozen=True)
class _Talk:
    conversation: Conversation
    older: str
    messages: tuple[Message, ...]
    sent: frozenset[str]
    unread: int = 0
    later: tuple[Message, ...] = ()

    @property
    def label(self) -> str:
        return "/".join(self.conversation)


def _from_owner(message: Message, family: str, owner: str, mail: frozenset[str]) -> bool:
    if not message.authored.strip():
        return False
    if family == "texts":
        clock = openlist.TEXT_TIME.match(message.text)
        return clock is not None and message.text[clock.end() :].partition(": ")[0] == owner
    if family == "mail":
        sender = _MAIL_HEADING.fullmatch(message.text.partition("\n")[0].rstrip("\r"))
        return sender is not None and sender[1].lower() in mail
    heading = _HEADING.match(message.text)
    if heading is None:
        return False
    return _CHAT_ID.sub("", heading["name"]) == owner


def _talks(settings: Settings, db: sqlite3.Connection, first: str, last: str, now: datetime) -> Iterator[_Talk]:
    """Each filed conversation the owner wrote in that week, or one with a file that could not be read."""
    mail = owner_frame(settings).own_mail
    for conversation, filings in sorted(openlist._latest_filings(settings, db, now).items()):
        family = conversation[0]
        if family not in FAMILIES:
            continue
        # A file captured before the week cannot hold a message sent in it. A dated file holds one day.
        current = [
            filing
            for filing in filings
            if (
                first <= filing.day <= last
                if filing.day
                else openlist._local_day(settings.timezone, filing.position[0]) >= first
            )
        ]
        files = [openlist._file_messages(settings, filing) for filing in current]
        messages = [m for file in files for m in file or ()]
        if not any(first <= m.day <= last and _from_owner(m, family, settings.owner.name, mail) for m in messages):
            if None in files:
                yield _Talk(conversation, "", (), frozenset(), files.count(None))
            continue
        before = sorted((filing for filing in filings if "" < filing.day < first), key=lambda filing: filing.day)
        messages.extend(m for filing in before[-CONTEXT_DAYS:] for m in openlist._file_messages(settings, filing) or ())
        after = [openlist._file_messages(settings, filing) for filing in filings if filing.day > last]
        messages.extend(m for file in after for m in file or ())
        messages.sort(key=lambda message: message.sent)
        week = tuple(message for message in messages if first <= message.day <= last)
        sent = frozenset(m.key for m in week if _from_owner(m, family, settings.owner.name, mail))
        older = [
            f"{message.day} {line}"
            for message in messages
            if message.day < first
            for line in message.text.splitlines()
            if line.strip()
        ]
        later = tuple(message for message in messages if message.day > last)
        yield _Talk(conversation, "\n".join(older[-CONTEXT_LINES:]), week, sent, [*files, *after].count(None), later)


def _split(talk: _Talk) -> Iterator[_Talk]:
    """A long conversation in parts of whole days, each opening with the end of the one before.

    A day stays together because the judge reads on to its end to see what was settled.
    """
    part: list[Message] = []
    older, size = talk.older, 0
    days = Counter[str]()
    for message in talk.messages:
        days[message.day] += len(message.text)
    for message in talk.messages:
        if part and message.day != part[-1].day and size + days[message.day] > READ_CHARS:
            yield replace(talk, older=older, messages=tuple(part))
            lines = [f"{m.day} {line}" for m in part for line in m.text.splitlines() if line.strip()]
            older, part, size = "\n".join(lines[-CONTEXT_LINES:]), [], 0
        part.append(message)
        size += len(message.text)
    yield replace(talk, older=older, messages=tuple(part))


def _packs(talks: Iterator[_Talk]) -> Iterator[tuple[_Talk, ...]]:
    pack: list[_Talk] = []
    size = 0
    for talk in (part for whole in talks for part in _split(whole)):
        if not any(message.key in talk.sent for message in talk.messages):
            continue
        chars = len(talk.older) + sum(len(message.text) for message in talk.messages)
        if pack and size + chars > READ_CHARS:
            yield tuple(pack)
            pack, size = [], 0
        pack.append(talk)
        size += chars
    if pack:
        yield tuple(pack)


def _blocks(settings: Settings, pack: tuple[_Talk, ...]) -> str:
    blocks = []
    for talk in pack:
        rows = "\n\n".join(
            f"[SENT BY {settings.owner.name}, sent {message.sent}, local day {message.day}]\n{message.text}"
            if message.key in talk.sent
            else f"[{message.day}]\n{message.text}"
            for message in talk.messages
        )
        blocks.append(
            f"Conversation: {talk.messages[-1].title}\nConversation ID: {json.dumps(talk.label)}\n"
            f"===== EARLIER LINES =====\n{talk.older}\n===== MESSAGES =====\n{rows}"
        )
    return "\n\n".join(blocks)


def _cited(settings: Settings, row: Any, pack: tuple[_Talk, ...]) -> Found | None:
    if not isinstance(row, dict) or row.get("kind") not in ("promise", "ask"):
        return None
    what, quote, cost = row.get("what"), row.get("quote"), row.get("if_forgotten")
    if not (isinstance(what, str) and what.strip() and isinstance(quote, str) and isinstance(cost, str)):
        return None
    words = normalize_quote(quote)
    owned = [
        (talk, message)
        for talk in pack
        for message in talk.messages
        if message.key in talk.sent and words and any(words in own for own in message.own_words)
    ]
    # A short quote can repeat, so the named conversation and time pick between places it appears.
    owned.sort(key=lambda pair: (pair[0].label != row.get("conversation"), pair[1].sent != row.get("sent")))
    if not owned:
        return None
    talk, message = owned[0]
    # The list is for what outlives the day, so what ended or was due that day is no miss.
    settled = " ".join(str(row.get("settled") or "").split())
    due_then = "due that day" if row.get("by") == openlist._local_day(settings.timezone, message.sent) else ""
    trivial = "" if cost.strip() else "nothing lost"
    return Found(
        row["kind"],
        " ".join(what.split()),
        quote,
        message.sent,
        talk.label,
        message.title,
        message.source.path,
        left_out=settled or due_then or trivial,
    )


def _ask(
    settings: Settings, judge: OpenReader, prompt: librarian.Prompt, usable: Callable[[dict], bool]
) -> tuple[dict | None, str]:
    """A usable reply, asked for twice at most: one lost reply would cost the whole week's count."""
    failed = ""
    for _ in range(2):
        reply = librarian.call(settings, judge.command, prompt)
        if reply.value is not None and usable(reply.value):
            return reply.value, ""
        failed = reply.failed or "bad_reply"
    return None, failed


def _find(settings: Settings, judge: OpenReader, pack: tuple[_Talk, ...], first: str, last: str) -> Read:
    prompt = librarian.render(
        briefs.prompt(settings.brief, "misses-find"),
        owner=settings.owner.name,
        first=first,
        last=last,
        conversations=_blocks(settings, pack),
    )
    reply, failed = _ask(settings, judge, prompt, lambda value: isinstance(value.get("found"), list))
    if reply is None:
        return Read(failed=failed)
    found = [_cited(settings, row, pack) for row in reply["found"]]
    return Read(tuple(row for row in found if row is not None), found.count(None))


def _ledger_rows(settings: Settings, ledger: Ledger, first: str) -> list[dict[str, Any]]:
    """Every line that could carry the week: open now, or closed since the week began."""
    return [
        {
            "id": item.id,
            "kind": item.kind,
            "statement": item.statement,
            "people": item.people,
            "due": item.due,
            "state": f"closed {item.closed_on}, {item.why}" if item.state != "open" else "open",
            "conversations": sorted({"/".join(e.conversation) for e in item.evidence}),
        }
        for item in openlist._combined(ledger)
        if item.state == "open" or item.closed_on >= first
    ]


def _came_later(talks: list[_Talk], found: list[Found]) -> str:
    """Each found row's conversation from its first promise or ask on, so a part since delivered is seen."""
    start: dict[str, str] = {}
    for row in found:
        start[row.conversation] = min(row.sent, start.get(row.conversation, row.sent))
    blocks = []
    # A long conversation keeps its end, which every one of its rows came before.
    room = min(READ_CHARS, LATER_CHARS // len(start))
    for talk in talks:
        if talk.label not in start:
            continue
        since = [message for message in (*talk.messages, *talk.later) if message.sent >= start[talk.label]]
        text = "\n\n".join(f"[sent {message.sent}]\n{message.text}" for message in since)
        cut = "[earlier messages are not shown]\n" if len(text) > room else ""
        blocks.append(f"Conversation ID: {json.dumps(talk.label)}\n{cut}{text[-room:]}")
    return "\n\n".join(blocks)


def _match(
    settings: Settings,
    judge: OpenReader,
    found: list[Found],
    rows: list[dict[str, Any]],
    talks: list[_Talk],
    first: str,
    last: str,
) -> list[Found]:
    listed = []
    for number, row in enumerate(found, 1):
        near = [
            {"id": line["id"], "statement": line["statement"]}
            for line in rows
            if row.conversation in line["conversations"]
        ]
        listed.append(
            {
                "n": number,
                "kind": row.kind,
                "what": row.what,
                "quote": row.quote,
                "sent": row.sent,
                "conversation": row.title,
                "conversation ID": row.conversation,
                "same conversation": near,
            }
        )
    prompt = librarian.render(
        briefs.prompt(settings.brief, "misses-match"),
        owner=settings.owner.name,
        agent=settings.owner.agent,
        first=first,
        last=last,
        found="\n".join(json.dumps(row, ensure_ascii=False) for row in listed),
        later=_came_later(talks, found),
        ledger="\n".join(
            json.dumps({k: v for k, v in row.items() if k != "conversations"}, ensure_ascii=False) for row in rows
        ),
    )
    known = {"", *(row["id"] for row in rows)}

    def lines(value: dict) -> dict[Any, dict]:
        matches = value.get("matches")
        return {
            row["n"]: row
            for row in (matches if isinstance(matches, list) else ())
            if isinstance(row, dict) and isinstance(row.get("n"), int) and isinstance(row.get("line"), str)
        }

    # An unanswered row or an unknown ID would read as a miss that nobody judged.
    reply, failed = _ask(
        settings,
        judge,
        prompt,
        lambda value: all(lines(value).get(number, {}).get("line") in known for number in range(1, len(found) + 1)),
    )
    if reply is None:
        raise ValueError(f"open misses: the list could not be matched ({failed}); no count was saved")
    matched = lines(reply)
    return [
        replace(row, line=matched[number]["line"], why=str(matched[number].get("why") or ""))
        for number, row in enumerate(found, 1)
    ]


def last_week(settings: Settings, now: datetime) -> date:
    """The Monday of the last whole week in the hub's timezone."""
    today = now.astimezone(settings.timezone).date()
    return today - timedelta(days=today.weekday() + 7)


def take(settings: Settings, db: sqlite3.Connection, week: date, *, now: datetime) -> Count:
    """Count one Monday-to-Sunday week. Raises when any read or match failed, so a number is never partial."""
    judge = settings.open.misses if settings.open else None
    if judge is None:
        raise SettingsError("open misses: configure [open.misses]")
    if week.weekday() or week > last_week(settings, now):
        raise ValueError("open misses: --week must be the Monday of a week that has ended")
    first, last = week.isoformat(), (week + timedelta(days=6)).isoformat()
    # The scheduled reader can publish at any time, so the list is read once, under the lock, before the first call.
    with openlist._lock(settings, shared=True):
        ledger = openlist._load(openlist._ledger_path(settings, "primary"))
    rows = _ledger_rows(settings, ledger, first)
    if not rows:
        raise ValueError("open misses: the open list is empty")
    talks = list(_talks(settings, db, first, last, now))
    packs = list(_packs(iter(talks)))
    with ThreadPoolExecutor(max_workers=settings.librarian.workers) as pool:
        reads = list(pool.map(lambda pack: _find(settings, judge, pack, first, last), packs))
    if failed := [part.failed for part in reads if part.failed]:
        raise ValueError(f"open misses: {len(failed)} of {len(reads)} reads failed ({failed[0]}); no count was saved")
    read = sorted((row for part in reads for row in part.found), key=lambda row: row.sent)
    found = [row for row in read if not row.left_out]
    return Count(
        first,
        now.astimezone(UTC).isoformat(timespec="seconds"),
        judge.model_family,
        sum(len(talk.sent) for talk in talks),
        sum(1 for talk in talks if talk.sent),
        tuple(_match(settings, judge, found, rows, talks, first, last) if found else ()),
        tuple(row for row in read if row.left_out),
        sum(part.unusable for part in reads),
        sum(talk.unread for talk in talks),
    )


def dump(settings: Settings, count: Count) -> str:
    summary = {"line": count.line(settings.owner.agent), "missed": len(count.missed)}
    return json.dumps({**summary, **asdict(count)}, ensure_ascii=False, indent=1) + "\n"


def save(settings: Settings, count: Count) -> Path:
    """Write the week's count to the hub's state folder, over an earlier count of the same week."""
    path = settings.state / STATE / f"{count.week}.json"
    path.parent.mkdir(mode=0o700, exist_ok=True)
    draft = path.with_suffix(".tmp")
    draft.write_text(dump(settings, count), encoding="utf-8")
    os.replace(draft, path)
    return path
