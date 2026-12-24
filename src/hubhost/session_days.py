"""Select and render Telegram session days from the Hermes plugin's JSONL."""

from __future__ import annotations

import hashlib
import json
import re
from collections import defaultdict
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any
from zoneinfo import ZoneInfo

from hubcore.settings import Sessions
from hubcore.versions import WITHHELD_TURN_MARKER

TREE = "raw/session-days"
SESSION_ID = r"[A-Za-z0-9][A-Za-z0-9._-]*"
DAY_PATH = re.compile(rf"{TREE}/(\d{{4}})/(\d{{2}})/(\d{{2}})/hermes-({SESSION_ID})\.md")
TURN_ID = re.compile(r"(?m)^### (?P<clock>\d\d:\d\d) [\w ()]+: \[id (?P<identifier>[0-9a-f]{12})\]$")
# A quote can hold its own closing mark, so the last one ends it.
REPLY = re.compile(r'\A\[Replying to[^\n]*?: "(.*)"\](?=\n|$)', re.DOTALL)
THREAD = re.compile(r"\A\[Thread context[^\n]*\n(.*?)\n?\[End of thread context\]", re.DOTALL)
ATTACHED = re.compile(r"(?m)^--- (?:Attached Context|Context Warnings) ---$")
ATTACHMENT_MARKER = "[file attachment body omitted]"
CRON_REPLY_MARKER = "[the owner replied to a scheduled message]"
PASTE = re.compile(r'<pasted_content id="([\w-]+)">(.*?)</pasted_content id="\1">', re.DOTALL)
PASTE_MARK = re.compile(r"</?pasted_content\b")
NOTICE = re.compile(
    r"(?m)^\[(?:IMPORTANT:|If you need a closer look|Note: (?:model was just switched|the one-turn)|"
    r"System note|(?:The user|User) sent)"
)
INJECTED_BLOCK = re.compile(
    r"<(system-reminder|local-command-[\w-]+|task-notification|teammate-message|agent-message)\b[^>]*>"
    r".*?(?:</\1>|\Z)",
    re.DOTALL,
)
SKILL_SLASH = re.compile(r'^\[(?:IMPORTANT|SYSTEM): The user has invoked the "[^"\n]+" ')
SKILL_AUTO = re.compile(
    r'^\[IMPORTANT: The "[^"\n]+" skill is auto-loaded(?P<complete>\. Follow its instructions for this session\.\])?'
)
SKILL_FOOTER = "then run them with the terminal tool using the absolute path."
WITHHELD = f"the vault's secret scan refused this turn; {WITHHELD_TURN_MARKER}"
WITHHELD_BY_REQUEST = f"this turn was marked for withholding; {WITHHELD_TURN_MARKER}"
UNVERIFIED_ROUTING = "unverified_routing"
UNRECEIPTED_STEER = "unreceipted_steer"
# A reply of the agent with no receipt is held out like a turn of the owner's but is no sign of lost input.
UNVERIFIED_REPLY = "unverified_reply"
ROUTING_MARKERS = (UNVERIFIED_ROUTING, UNRECEIPTED_STEER)
UNVERIFIED_MARKER = "[the message's routing could not be verified]"


def turn_id(uid: str, part: int | str | None = 0) -> str:
    """Hash a source UID with its part suffix, or the UID alone for an undivided transcript entry."""
    identity = uid if part is None else f"{uid}#{part}"
    return hashlib.sha256(identity.encode()).hexdigest()[:12]


def render_turn(clock: str, speaker: str, text: str, identifier: str, *, thread: str = "") -> str:
    suffix = f" (thread {thread[-8:]})" if thread else ""
    quoted = "\n".join(f"> {line.rstrip()}" if line.strip() else "" for line in text.splitlines())
    return f"### {clock} {speaker}:{suffix} [id {identifier}]\n{quoted}\n\n"


def withhold_filed_turns(body: str, uids: set[str]) -> tuple[str, set[str]]:
    headings = list(TURN_ID.finditer(body))
    identifiers = {heading["identifier"] for heading in headings}
    first_parts = {turn_id(uid) for uid in uids}
    other_parts = set()
    # Filed headings derive their IDs from the source UID and consecutive part numbers.
    for uid in uids:
        part = 1
        while (identifier := turn_id(uid, part)) in identifiers:
            other_parts.add(identifier)
            part += 1
    blocks = [body[: headings[0].start()]] if headings else [body]
    rewritten = set()
    for index, heading in enumerate(headings):
        end = headings[index + 1].start() if index + 1 < len(headings) else len(body)
        block = body[heading.start() : end]
        identifier = heading["identifier"]
        if identifier in other_parts:
            continue
        if identifier in first_parts:
            marker = render_turn(heading["clock"], "withheld", WITHHELD_BY_REQUEST, identifier)
            if marker != block:
                rewritten.add(identifier)
            block = marker
        blocks.append(block)
    return "".join(blocks), rewritten


def resolved_routing_markers(body: str, identifiers: set[str]) -> dict[str, str]:
    markers = {}
    for heading in TURN_ID.finditer(body):
        if heading["identifier"] not in identifiers:
            continue
        marker = render_turn(heading["clock"], "unattributed", UNVERIFIED_MARKER, heading["identifier"])
        if body.startswith(marker, heading.start()):
            markers[heading["identifier"]] = marker
    return markers


def _notice_end(text: str, start: int) -> int:
    depth = 0
    for offset, char in enumerate(text[start:], start):
        depth += (char == "[") - (char == "]")
        if depth == 0:
            return offset + 1
    return len(text)


def _remove_notices(text: str) -> str:
    text = INJECTED_BLOCK.sub("", text)
    while match := NOTICE.search(text):
        text = text[: match.start()] + text[_notice_end(text, match.start()) :].lstrip("\n")
    return text.strip()


def skill_request(text: str, *, display_export: bool = False) -> tuple[bool, str | None]:
    """Recognize a skill wrapper and recover its request, with None for an unreadable wrapper."""
    header, _, body = text.partition("\n")
    if auto := SKILL_AUTO.match(header):
        # Display capture has always required the full auto-load banner. Telegram accepts the prefix.
        if display_export and not auto["complete"]:
            return True, None
        _, footer, tail = text.rpartition(SKILL_FOOTER)
        if not footer:
            return True, None
        tail = tail.lstrip()
        for start, end in (
            ("[Skill config (", "\n]"),
            ("[Skill setup note: ", "]\n\n"),
            ("[This skill has supporting files", "/scripts/foo.js`)."),
        ):
            if tail.startswith(start):
                tail = tail.partition(end)[2].lstrip()
        return True, tail
    if not SKILL_SLASH.match(header):
        # Display capture marks truncated or malformed banners before treating text as owner wording.
        malformed = header.startswith(
            ("[IMPORTANT: The user has invoked the ", "[SYSTEM: The user has invoked the ")
        ) or (header.startswith('[IMPORTANT: The "') and " skill is auto-loaded" in header)
        return display_export and malformed, None
    if header.endswith("The full skill content is loaded below.]"):
        marker = "\nThe user has provided the following instruction alongside the skill invocation: "
        _, footer, tail = body.rpartition(SKILL_FOOTER)
        instruction = (tail.partition(marker) if footer else body.rpartition(marker))[2]
        return True, instruction.split("\n\n[Runtime note:", 1)[0]
    if " skill bundle," in header and "\nSkills loaded: " in text:
        return True, body.split("\n\n[Loaded as part of the ", 1)[0].partition("\nUser instruction: ")[2]
    return True, None


def _excerpt(text: str) -> str:
    return text if len(text) <= 2000 else f"{text[:2000]}\n[cut: the quote ran to {len(text):,} characters]"


def _owner_parts(text: str) -> Iterator[tuple[str, str]]:
    text = text.lstrip()
    while text:
        if quote := REPLY.match(text) or THREAD.match(text):
            said = _remove_notices(quote[1])
            if text.startswith("[Replying to an earlier scheduled cron delivery") or said.startswith(
                "Cronjob Response:"
            ):
                said = CRON_REPLY_MARKER
            if said:
                yield "quoted", _excerpt(said)
            text = text[quote.end() :].lstrip()
        elif (skill := skill_request(text))[0]:
            _, request = skill
            if request is None:
                yield "unattributed", "[unrecognized skill scaffold]"
                return
            text = request.lstrip()
        elif text.startswith(("[Replying to", "[Thread context", "[CONTEXT COMPACTION")):
            return
        elif text.startswith("[Content of"):
            yield "unattributed", "[the message contains an inlined attachment with no reliable caption boundary]"
            return
        elif text.startswith(("[ASYNC DELEGATION", "Another Claude session sent a message:")):
            boundary = re.search(r"(?m)^\[New message\]$", text)
            text = text[boundary.end() :].lstrip() if boundary else ""
        elif NOTICE.match(text):
            text = text[_notice_end(text, 0) :].lstrip()
        elif block := INJECTED_BLOCK.match(text):
            text = text[block.end() :].lstrip()
        elif text.startswith("[New message]"):
            text = text.removeprefix("[New message]").lstrip()
        else:
            text = _remove_notices(text)
            break
    attachment = ATTACHED.search(text)
    if attachment:
        text = text[: attachment.start()].rstrip()
    if PASTE_MARK.search(PASTE.sub("", text)):
        yield "unattributed", "[the message contains an unresolved paste]"
        return
    cursor = 0
    for paste in PASTE.finditer(text):
        if words := text[cursor : paste.start()].strip():
            yield "owner", words
        if material := paste[2].strip():
            yield "pasted", material
        cursor = paste.end()
    if words := text[cursor:].strip():
        yield "owner", words
    if attachment:
        yield "attached context", ATTACHMENT_MARKER


@dataclass(frozen=True)
class Turn:
    at: datetime
    speaker: str
    text: str
    uid: str
    part: int = 0
    reason: str = ""

    @property
    def identifier(self) -> str:
        return turn_id(self.uid, self.part)

    def render(self, *, withheld: bool = False) -> str:
        speaker, text = ("withheld", WITHHELD) if withheld else (self.speaker, self.text)
        return render_turn(f"{self.at:%H:%M}", speaker, text, self.identifier)


@dataclass
class Day:
    session_id: str
    date: date
    user_id: str
    turns: list[Turn]

    @property
    def path(self) -> str:
        return f"{TREE}/{self.date.isoformat().replace('-', '/')}/hermes-{self.session_id}.md"

    @property
    def source_id(self) -> str:
        return f"session:hermes:{self.session_id}:{self.date.isoformat()}"

    @property
    def unverified_count(self) -> int:
        return sum(turn.reason == UNVERIFIED_ROUTING for turn in self.turns)

    def header(self, config: Sessions) -> str:
        fields = {
            "type": "session-day",
            "source_id": self.source_id,
            "session": self.session_id,
            "day": self.date.isoformat(),
            "place": "direct message",
            "profile": config.profile,
            "platform": config.platform,
            "owner_id_sha256": hashlib.sha256(self.user_id.encode()).hexdigest(),
        }
        return "---\n" + "".join(f"{key}: {json.dumps(value)}\n" for key, value in fields.items()) + "---\n\n"


def turn_metadata(row: dict[str, Any], timezone: ZoneInfo) -> tuple[str, str, datetime] | None:
    role = row.get("role")
    if (
        row.get("compressed_summary")
        or row.get("display_kind")
        or role not in ("user", "assistant")
        or (row.get("display_metadata") or {}).get("compaction_inflight_task_restatement")
    ):
        return None
    uid, timestamp = row.get("uid"), row.get("timestamp")
    if not isinstance(uid, str) or not uid:
        raise ValueError("invalid turn")
    if not isinstance(timestamp, (int, float)) or isinstance(timestamp, bool):
        raise ValueError("invalid turn")
    if (
        role == "user"
        and row.get("reason") not in ROUTING_MARKERS
        and not (isinstance(row.get("platform_message_id"), str) and row["platform_message_id"])
    ):
        return None
    return uid, role, datetime.fromtimestamp(timestamp, timezone)


def _turns(row: dict[str, Any], timezone: ZoneInfo, withheld: set[str]) -> Iterator[Turn]:
    metadata = turn_metadata(row, timezone)
    if metadata is None:
        return
    uid, role, at = metadata
    reason = row.get("reason")
    reason = reason if reason in ROUTING_MARKERS else ""
    if reason == UNVERIFIED_ROUTING and role != "user":
        reason = UNVERIFIED_REPLY
    if uid in withheld or row.get("withheld") is True:
        yield Turn(at, "withheld", WITHHELD_BY_REQUEST if uid in withheld else WITHHELD, uid, reason=reason)
        return
    if reason:
        yield Turn(at, "unattributed", UNVERIFIED_MARKER, uid, reason=reason)
        return
    text = row.get("content")
    if not isinstance(text, str):
        raise ValueError("invalid turn content")
    if role == "user":
        parts = list(_owner_parts(text))
        if row.get("attached_context") is True and not any(speaker == "attached context" for speaker, _ in parts):
            parts.append(("attached context", ATTACHMENT_MARKER))
        if row.get("scheduled_reply") is True:
            parts.insert(0, ("quoted", CRON_REPLY_MARKER))
        elif isinstance(quote := row.get("quoted"), str) and (quote := _remove_notices(quote)):
            parts.insert(0, ("quoted", _excerpt(quote)))
    else:
        parts = [("agent", _remove_notices(text))]
    for index, (speaker, words) in enumerate(parts):
        if words:
            yield Turn(at, speaker, words, uid, index)


def session_messages(export: str, config: Sessions) -> Iterator[tuple[str, str, list[dict]]]:
    owners: dict[str, str] = {}
    for line in export.split("\n"):
        if not line:
            continue
        row = json.loads(line)
        if not isinstance(row, dict):
            raise ValueError("invalid session")
        user = row.get("user_id")
        parent = row.get("parent_session_id")
        if (
            "parent_session_id" not in row
            or (parent is not None and (not isinstance(parent, str) or row.get("reset_from") != parent))
            or row.get("profile_name") != config.profile
            or row.get("source") != config.platform
            or row.get("chat_type") != "dm"
            or not isinstance(user, str)
            or user not in config.owner_user_ids
            or user in config.excluded_user_ids
        ):
            continue
        session, messages = row.get("id"), row.get("messages")
        if not isinstance(session, str) or not re.fullmatch(SESSION_ID, session) or not isinstance(messages, list):
            raise ValueError("invalid session identity or transcript")
        if owners.setdefault(session, user) != user:
            raise ValueError("conflicting session identity")
        if any(not isinstance(message, dict) for message in messages):
            raise ValueError("invalid turn")
        yield session, user, messages


def session_days(
    export: str,
    config: Sessions,
    timezone: ZoneInfo,
    since: date,
    until: date,
    withheld: dict[str, set[str]] | None = None,
) -> list[Day]:
    groups: dict[tuple[str, date], Day] = {}
    withheld = withheld or {}
    for session, user, messages in session_messages(export, config):
        marks = withheld.get(session, set())
        days: dict[date, list[Turn]] = defaultdict(list)
        for message in messages:
            for turn in _turns(message, timezone, marks):
                if since <= (day := turn.at.date()) <= until:
                    days[day].append(turn)
        for day, turns in days.items():
            groups.setdefault((session, day), Day(session, day, user, [])).turns.extend(turns)
    return sorted(groups.values(), key=lambda day: day.path)
