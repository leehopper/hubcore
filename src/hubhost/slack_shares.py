"""Document rows from captured Slack shares in the caller's time-sorted batch."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping
from datetime import UTC, datetime, tzinfo
from pathlib import Path
from typing import NamedTuple

from hubhost.cloud_urls import DRIVE_SURFACES, classify_url
from hubhost.hub_thread import read_header
from hubhost.slack_agent_dm import is_private_dm_cite
from hubhost.slack_artifact_common import RAW_PREFIX
from hubhost.slack_job import MESSAGE_LINE, Channel, channel_keys

IMAGE_TYPES = frozenset({"png", "jpg", "jpeg", "gif", "webp", "heic", "bmp", "svg"})
SKIPPED_EXTRACTORS = ("image-", "binary")
THREAD_START = "# Slack thread"
PERMALINK = re.compile(r"(https://\S+/archives/[^/\s]+)/p\d+")


def upstream_of(header: Mapping[str, object]) -> str | None:
    """The cloud id a linked file keeps, an empty string for an upload, or None when it is no document."""
    extractor = str(header.get("extractor") or "")
    filetype = str(header.get("filetype") or "").lower()
    mimetype = str(header.get("mimetype") or "").lower()
    if extractor.startswith(SKIPPED_EXTRACTORS) or filetype in IMAGE_TYPES or mimetype.startswith("image/"):
        return None
    if header.get("occ_kind") != "url":
        return ""
    surface, file_id = classify_url(str(header.get("source_id") or ""))
    return f"gdoc:{file_id}" if surface in DRIVE_SURFACES and file_id else None


class Message(NamedTuple):
    author: str
    # The time capture rendered in the message's head, to the second.
    sent: str
    words: str


class Thread(NamedTuple):
    # The thread's own message and its author, from the header capture validated.
    parent_ts: str
    author: str
    messages: tuple[Message, ...]
    # The thread's own permalink from its header; empty when capture recorded none.
    permalink: str = ""


def read_thread(path: Path) -> Thread:
    """A thread file's header author and its messages.

    Capture writes `# Slack thread`, then each message as a head line and its text, with a `---`
    line between messages. Only a head line in that place starts a message, so a message whose
    text holds a head-shaped line is not split there.
    """
    if not path.is_file():
        return Thread("", "unknown", ())
    header = read_header(path)
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    starts: list[tuple[int, re.Match[str]]] = []
    for at, line in enumerate(lines):
        before = lines[at - 2] if at >= 2 else ""
        opens = at >= 2 and lines[at - 1] == "" and before in (THREAD_START, "---")
        if opens and (head := MESSAGE_LINE.fullmatch(line)):
            starts.append((at, head))
    messages: list[Message] = []
    for index, (at, head) in enumerate(starts):
        stop = starts[index + 1][0] - 3 if index + 1 < len(starts) else len(lines)
        words = " ".join(" ".join(line for line in lines[at + 1 : stop] if line.strip() != "---").split())
        messages.append(Message(head[1], head[2], words))
    author = str(header.get("author") or "unknown")
    return Thread(
        str(header.get("slack_ts") or ""),
        author,
        tuple(messages),
        str(header.get("permalink") or ""),
    )


def message_link(thread: Thread, channel: str, msg_ts: str) -> str:
    """The permalink of the message that carried the file, built from the thread header's own.

    The thread's own message uses the header permalink as it is; a reply uses the same base. The
    workspace host is never assumed. Empty when the header has no permalink in the expected shape.
    """
    match = PERMALINK.fullmatch(thread.permalink)
    digits = msg_ts.replace(".", "")
    if not match or not digits.isdigit() or not channel:
        return ""
    if msg_ts == thread.parent_ts:
        return thread.permalink
    return f"{match[1]}/p{digits}?thread_ts={thread.parent_ts}&cid={channel}"


def _sharer(thread: Thread, msg_ts: str) -> tuple[str, str]:
    """The author id and words of the message that carried the file.

    Only the one message whose head time is the share's own, to the second, gives its words. With
    none or two, the share has the header's author when it is the thread's own message, else
    "unknown", and no words: never a neighbouring message's.
    """
    try:
        want = datetime.fromtimestamp(float(msg_ts), UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        want = ""
    found = [message for message in thread.messages if message.sent == want]
    parent = msg_ts == thread.parent_ts
    if len(found) != 1 or (parent and found[0].author != thread.author):
        return (thread.author if parent else "unknown"), ""
    return found[0].author, found[0].words


def _short(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:10]


def _first_part(header: Mapping[str, object]) -> bool:
    """A long extract is written in parts; the first part stands for the file."""
    try:
        return int(str(header.get("part") or 1)) <= 1
    except ValueError:
        return False


def file_shares(vault: Path, channels: Mapping[str, Channel], zone: tzinfo, agent_dms: frozenset[str]) -> list[dict]:
    """One `hub documents` row per authored file ever shared, in share order.

    Every run offers the whole history, so a share captured late or missed while the job was down
    is offered at the next run; the core answers a share it already holds as known and writes nothing.
    """
    threads: dict[str, Thread] = {}
    rows: list[tuple[float, str, dict]] = []
    for path in sorted((vault / RAW_PREFIX).rglob("*.extract.md")):
        header = read_header(path)
        upstream = upstream_of(header)
        if upstream is None or not _first_part(header):
            continue
        try:
            stamp = float(str(header.get("msg_ts") or ""))
        except ValueError:
            continue
        cid, sha = (
            str(header.get("slack_channel") or "").upper(),
            str(header.get("content_sha") or ""),
        )
        relative, place = path.relative_to(vault).as_posix(), str(header.get("thread_mirror") or "")
        if place not in threads:
            threads[place] = read_thread(vault / place)
        by, words = _sharer(threads[place], str(header.get("msg_ts")))
        address = _short(str(header.get("source_id") or ""))
        name = str(header.get("name") or "")
        row = {
            # One place, one message, one linked file, one set of bytes: a message captured in two
            # thread files is two occurrences, and a later fetch of the same link is a new one.
            "token": f"slack:{cid}-{header.get('msg_ts')}-{_short(place)}-{address}-{sha[:12]}",
            "sha": sha,
            "shared_at": datetime.fromtimestamp(stamp, UTC).astimezone(zone).isoformat(),
            "place": place,
            "by": by,
            "words": words,
            "title": name or path.name,
            "label": name,
            "original": str(header.get("object") or ""),
            "extract": relative,
            "upstream": upstream,
            "link": message_link(threads[place], cid, str(header.get("msg_ts"))),
            # The shared cloud address; an upload has none.
            "address": str(header.get("source_id") or "") if upstream else "",
            "keys": channel_keys(cid, channels),
            "sensitive": is_private_dm_cite(relative, agent_dms),
        }
        rows.append((stamp, sha, row))
    return [row for _, _, row in sorted(rows, key=lambda item: (item[0], item[1]))]
