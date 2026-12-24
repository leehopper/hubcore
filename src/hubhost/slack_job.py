"""Offers captured chat threads to the hub's queue, each with its context lines and first-party keys.

No model. A thread is one file. Replies and edits make a new version of the same source,
and the hub reads the added lines.
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import math
import os
import re
import sys
from collections import Counter, defaultdict
from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta, tzinfo
from pathlib import Path

from hubcore.settings import Settings, SettingsError, load
from hubhost import slack_fetch
from hubhost.hub_git import dirty_paths, read_blobs, read_git
from hubhost.hub_thread import read_header
from hubhost.offers import offer
from hubhost.slack_settings import SlackSettings, read_slack_settings

CHAT_RAW_TREES = ("raw/slack/ch", "raw/slack/dm")
DAYS_BACK = 7
# A word that ends the channels of this many different names is a kind of channel, not part of a name.
KIND_WORD_NAMES = 10
PURPOSE_CHARS = 200
CHANNEL_ID = re.compile(r"[A-Z0-9]{6,}")
THREAD_FILE = re.compile(r"([a-z0-9]+)-(\d+\.\d+)\.md")
# A message is often a turn in a running conversation, so a thread is read with the few before it.
EARLIER_THREADS = 6
EARLIER_SECONDS = 24 * 3600
EARLIER_THREAD_CHARS = 700
EARLIER_CHARS = 3000
EARLIER_LEAD = (
    "what was said in this place shortly before this thread. It is not the source, and each of "
    "those messages is recorded on its own. Use it only to understand what this thread refers "
    "to. Write no record of it and quote nothing from it:"
)
EARLIER_END = "end of what was said before"
_EDIT_STAMP = r"(?: · edited \S+)?"
# The version key is the author id, send time and optional edit stamp.
MESSAGE_HEAD = re.compile(rf"(?m)^\*\*.*(\([A-Za-z0-9_.:-]+\) — \S+{_EDIT_STAMP})\*\*\s*$".encode())
# Consumers that need the original author and send time read those fields separately.
MESSAGE_LINE = re.compile(rf"\*\*.*\(([A-Za-z0-9_.:-]+)\) — (\S+){_EDIT_STAMP}\*\*\s*")
HEADER = re.compile(rb"\A---\r?\n.*?^---(?:\r?\n|\Z)", re.DOTALL | re.MULTILINE)


@dataclass(frozen=True)
class Channel:
    name: str
    purpose: str
    # "channel", "direct" or "group".
    kind: str
    # The outside party a channel is named for, or an empty string.
    party: str = ""


def party_names(channels: Iterable[str], prefix: str) -> dict[str, str]:
    """The party each prefixed channel is named for, read from the names alone.

    A party's channels are named `<prefix><party>-<kind>`, with other channels of the
    same party starting the same way. Kind words are found, not listed: a word that begins or ends
    the channels of many different names. A party that starts with a shorter party is that party,
    so a project's channel joins its party.
    """
    rest = {name: name[len(prefix) :].split("-") for name in channels if name.startswith(prefix)}
    ends: dict[str, set[str]] = defaultdict(set)
    for words in rest.values():
        if len(words) > 1:
            ends[words[-1]].add("-".join(words[:-1]))
    kinds = {word for word, names in ends.items() if len(names) >= KIND_WORD_NAMES}
    stems: dict[str, list[str]] = {}
    for name, words in rest.items():
        if len(words) > 1 and words[-1] in kinds:
            stems[name] = words[:-1]
        elif len(words) > 1 and words[0] in kinds:
            stems[name] = words[1:]
    known = {tuple(words) for words in stems.values()}

    def shortest(words: list[str]) -> str:
        found = next((words[:n] for n in range(1, len(words) + 1) if tuple(words[:n]) in known), words)
        return "-".join(found)

    return {name: shortest(stems.get(name, words)) for name, words in rest.items()}


def load_channels(directory: Path, prefix: str) -> dict[str, Channel]:
    """The chat service's channel directory by channel id.

    Fails when the directory cannot be read: without it no thread would carry its channel's key,
    and a project's threads would be left to judgment with nobody told.
    """
    try:
        rows = json.loads(directory.read_text(encoding="utf-8"))
    except ValueError as error:
        raise OSError(f"the channel directory is not readable: {error}") from error
    if not isinstance(rows, list) or not rows:
        raise OSError("the channel directory is empty")
    rows = [row for row in rows if isinstance(row, dict) and row.get("id") and row.get("name")]
    names = {str(row["id"]).upper(): str(row["name"]).lstrip("#") for row in rows}
    parties = party_names((n for n in names.values()), prefix)
    channels: dict[str, Channel] = {}
    for row in rows:
        cid = str(row["id"]).upper()
        kind = "direct" if row.get("im") else "group" if row.get("mpim") else "channel"
        about = " ".join(str(row.get("purpose") or row.get("topic") or "").split())[:PURPOSE_CHARS]
        channels[cid] = Channel(names[cid], about, kind, parties.get(names[cid], "") if kind == "channel" else "")
    return channels


def message_keys(text: bytes) -> list[bytes]:
    """A thread's messages, keyed by author id, send time and any Slack edit stamp.

    The keys follow messages added, removed or edited. Profile changes can rerender display
    names in message heads and mentions without changing the keys.
    """
    return MESSAGE_HEAD.findall(HEADER.sub(b"", text, count=1))


def changed_between(
    vault: Path,
    trees: Iterable[str],
    base: str,
    head: str = "HEAD",
    content: Callable[[bytes], object] = message_keys,
) -> list[str]:
    """Files that are new, or whose `content` differs, between two commits of the vault.

    Any other rewrite is left out: capture restamps headers and renders names anew in bulk, and
    each of those would send an old file to the hub as if something had been said. For a thread
    the content is its messages.
    """
    listing = read_git(vault, "diff", "--name-status", "--no-renames", "--diff-filter=AM", base, head, "--", *trees)
    changes = [line.split("\t", 1) for line in listing.decode().splitlines() if line.endswith(".md")]
    rewritten = [path for status, path in changes if status == "M"]
    before = read_blobs(vault, [f"{base}:{path}" for path in rewritten])
    after = read_blobs(vault, [f"{head}:{path}" for path in rewritten])
    same = {path for path, old, new in zip(rewritten, before, after, strict=True) if content(old) == content(new)}
    return sorted(path for _, path in changes if path not in same)


def changed_threads(
    vault: Path,
    trees: Iterable[str],
    since: date,
    content: Callable[[bytes], object] = message_keys,
    *,
    zone: tzinfo | None = None,
) -> list[str]:
    """Files that are new or changed in `content` since the day, from the vault's history."""
    midnight = datetime.combine(since, datetime.min.time(), zone).isoformat()
    base = read_git(vault, "rev-list", "-1", f"--before={midnight}", "HEAD").decode().strip()
    if not base:
        # The vault is younger than the window, so every thread is new.
        listing = read_git(vault, "ls-tree", "-r", "--name-only", "HEAD", "--", *trees).decode()
        return sorted(line for line in listing.splitlines() if line.endswith(".md"))
    return changed_between(vault, trees, base, content=content)


def earlier_said(vault: Path, relative: str, dirty: Collection[str] = ()) -> str:
    """The threads of the same place from the day before this one, oldest first, cut to fit.

    Capture files a thread under its day as `<place>-<time>.md`, so the neighbours are the files
    of the same place in this day's folder and the one before it.
    """
    path = Path(relative)
    name = THREAD_FILE.fullmatch(path.name)
    try:
        day = date(*(int(part) for part in path.parent.parts[-3:]))
    except (TypeError, ValueError):
        return ""
    if not name:
        return ""
    place, stamp = name[1], float(name[2])
    before = day - timedelta(days=1)
    folders = (
        path.parents[3] / f"{before.year:04}" / f"{before.month:02}" / f"{before.day:02}",
        path.parent,
    )
    found: list[tuple[float, Path]] = []
    for folder in folders:
        for other in (vault / folder).glob(f"{place}-*.md"):
            match = THREAD_FILE.fullmatch(other.name)
            if (
                match
                and stamp - EARLIER_SECONDS <= float(match[2]) < stamp
                and str(other.relative_to(vault)) not in dirty
            ):
                found.append((float(match[2]), other))
    texts = [_said_before(other.read_bytes(), stamp) for _, other in sorted(found)]
    return "\n".join(texts[-EARLIER_THREADS:])[-EARLIER_CHARS:]


def _said_before(text: bytes, stamp: float) -> str:
    """A thread's messages sent before the time, cut to fit. A reply sent later is not earlier talk."""
    kept: list[str] = []
    before = False
    body = HEADER.sub(b"", text, count=1).decode("utf-8", errors="replace")
    for line in body.splitlines():
        head = MESSAGE_LINE.fullmatch(line)
        if head:
            try:
                sent = datetime.fromisoformat(head[2]).timestamp()
            except ValueError:
                sent = stamp
            before = sent < stamp
        if before and line.strip() and line.strip() != "---":
            kept.append(line)
    return "\n".join(kept)[:EARLIER_THREAD_CHARS]


def channel_keys(cid: str, channels: Mapping[str, Channel]) -> list[str]:
    """Only a channel gives a key: its id, so a root may list it, with the party's name when the
    channel is named for one. A direct message names no party, whoever it is with."""
    channel = channels.get(cid)
    if channel is None or channel.kind != "channel":
        return []
    return [f"slack:{cid}={channel.party}" if channel.party else f"slack:{cid}"]


def chat_rows(
    vault: Path,
    threads: Iterable[str],
    channels: Mapping[str, Channel],
    zone: tzinfo | None = None,
    *,
    agent_dms: frozenset[str] = frozenset(),
    dirty: Collection[str] = (),
) -> list[dict]:
    """One queue row per thread file, with its channel's key.

    The owner's direct messages with the agent give none: the sessions family reads that talk whole.
    """
    rows: list[dict] = []
    for relative in threads:
        if relative in dirty:
            continue
        header = read_header(vault / relative)
        cid, stamp = (
            str(header.get("slack_channel") or "").upper(),
            str(header.get("slack_ts") or ""),
        )
        if not CHANNEL_ID.fullmatch(cid) or not re.fullmatch(r"\d+\.\d+", stamp) or cid in agent_dms:
            continue
        channel = channels.get(cid)
        day = datetime.fromtimestamp(float(stamp), UTC).astimezone(zone).date()
        if channel is None:
            place = "a direct message" if "/dm/" in relative else "a channel"
        elif channel.kind == "channel":
            place = f"channel #{channel.name}"
        else:
            place = f"a direct message ({channel.name})" if channel.kind == "direct" else "a group direct message"
        context = ["kind: chat thread", f"date: {day.isoformat()}", f"place: {place}"]
        if channel and channel.purpose:
            context.append(f"about the place: {channel.purpose}")
        earlier = earlier_said(vault, relative, dirty)
        if earlier:
            context.append(f"{EARLIER_LEAD}\n{earlier}\n{EARLIER_END}")
        keys = [] if relative.startswith("raw/slack/dm/") else channel_keys(cid, channels)
        said = b"\n".join(message_keys((vault / relative).read_bytes()))
        rows.append(
            {
                "family": "chat",
                "source_id": f"slack:{cid}-{stamp}",
                "path": relative,
                "context": "\n".join(context),
                "keys": keys,
                **({"automated_notice": True} if header.get("automated_notice") is True else {}),
                # A rewrite that only renders names anew holds the same messages.
                "fingerprint": hashlib.sha256(said).hexdigest()[:16],
            }
        )
    return rows


def offer_chat(settings: Settings, config: SlackSettings, settings_path: Path, *, now: datetime) -> str:
    """Offer recent committed thread changes, including work committed before an interruption."""
    since = now.astimezone(settings.timezone).date() - timedelta(days=DAYS_BACK)
    channels = load_channels(config.channels_cache, config.party_prefix)
    threads = changed_threads(settings.root, CHAT_RAW_TREES, since, zone=settings.timezone)
    dirty = dirty_paths(settings.root, *CHAT_RAW_TREES)
    rows = chat_rows(settings.root, threads, channels, settings.timezone, agent_dms=config.agent_dm_ids, dirty=dirty)
    return offer(Path(sys.executable).with_name("hub"), settings_path, rows)


def _capture(settings: Settings, config: SlackSettings, settings_path: Path, args: argparse.Namespace) -> int:
    if args.queue_edit:
        return slack_fetch.queue_edit(config, *args.queue_edit, dry_run=args.dry_run)
    budget = config.budget_seconds if args.budget_seconds is None else args.budget_seconds
    config.fetch_lock.parent.mkdir(parents=True, exist_ok=True)
    with config.fetch_lock.open("a") as lock, slack_fetch.fetch_context(config, budget):
        cron = args.cron or not (args.sync or args.refetch_edit or args.map_authors or args.backfill_inventory)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX if args.refetch_edit else fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            slack_fetch.log("[slack] previous run still active, skipping")
            return 0 if cron else 1

        if args.map_authors:
            return slack_fetch.map_authors(
                settings.root, config, dry_run=args.dry_run, downgrade=args.downgrade_authors
            )
        slack_fetch.load_author_names(config)
        if args.refetch_edit:
            return slack_fetch.refresh_edit(settings.root, config, *args.refetch_edit, dry_run=args.dry_run)
        if args.backfill_inventory:
            since = datetime.combine(args.since, datetime.min.time(), UTC).timestamp()
            return slack_fetch.run_backfill(
                settings.root, config, args.dry_run, since, set(args.channel or ()), args.max_mirrors
            )

        now = datetime.now(UTC)
        withheld: Counter[str] = Counter()
        fetched = 1
        try:
            edits = slack_fetch.retry_edits(settings.root, config, dry_run=args.dry_run, newly_withheld=withheld)
            fetched = slack_fetch.run(settings.root, config, args.dry_run, now, edit_withholdings=withheld) or edits
        except Exception as error:
            slack_fetch.log(f"[slack] unexpected failure: {type(error).__name__}: {slack_fetch._sanitize_msg(error)}")

        if args.dry_run:
            return fetched
        try:
            problem = offer_chat(settings, config, settings_path, now=now)
        except (OSError, ValueError, KeyError) as error:
            problem = " ".join(str(error).split())[-200:]
        if problem:
            print(f"hub-chat: chat threads were not queued for the hub: {problem}")
        return int(bool(problem or fetched))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="hub-chat", description=__doc__)
    parser.add_argument("--settings", type=Path, default=os.environ.get("HUB_SETTINGS") or None)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--cron", action="store_true", help="scheduled tick (default)")
    mode.add_argument("--sync", action="store_true", help="one-shot sync")
    mode.add_argument("--queue-edit", nargs=2, metavar=("CHANNEL", "PARENT"))
    mode.add_argument("--refetch-edit", nargs=2, metavar=("CHANNEL", "PARENT"))
    mode.add_argument("--map-authors", action="store_true", help="refresh the display-name cache")
    mode.add_argument("--backfill-inventory", action="store_true", help="backfill mirror inventories")
    parser.add_argument("--since", type=date.fromisoformat, help="UTC floor for --backfill-inventory")
    parser.add_argument("--channel", action="append", metavar="CID", help="restrict inventory backfill")
    parser.add_argument("--max-mirrors", type=int, default=slack_fetch.BACKFILL_MAX_MIRRORS)
    parser.add_argument("--downgrade-authors", action="store_true", help="downgrade legacy author mappings")
    parser.add_argument("--budget-seconds", type=float, help="override the capture budget; zero disables it")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    if args.settings is None:
        parser.error("pass --settings or set HUB_SETTINGS")
    if args.backfill_inventory and args.since is None:
        parser.error("--backfill-inventory requires --since YYYY-MM-DD")
    if (args.channel or args.since) and not args.backfill_inventory:
        parser.error("--channel and --since are for --backfill-inventory")
    if args.downgrade_authors and not args.map_authors:
        parser.error("--downgrade-authors requires --map-authors")
    if args.budget_seconds is not None and (not math.isfinite(args.budget_seconds) or args.budget_seconds < 0):
        parser.error("--budget-seconds must be finite and nonnegative")
    try:
        settings_path = args.settings.resolve()
        settings = load(settings_path)
        config = read_slack_settings(settings)
    except (OSError, ValueError, SettingsError) as error:
        print(f"hub-chat: {error}")
        return 2
    try:
        return _capture(settings, config, settings_path, args)
    except (OSError, ValueError, RuntimeError) as error:
        print(f"hub-chat: {slack_fetch._sanitize_msg(error)}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
