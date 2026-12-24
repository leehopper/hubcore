from __future__ import annotations

import fcntl
import hashlib
import json
import sqlite3
from collections import defaultdict
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path, PurePosixPath

from hubcore import queue, versions
from hubcore.publish import git, repository_branch, write_commit
from hubcore.scope import Key, settle
from hubcore.settings import Settings
from hubcore.subject_map import map_entries, render_map
from hubhost.texts_people import DEFAULT_COUNTRY_CODE, handle_key
from hubhost.texts_pictures import TRIES, PictureOptions, describe, discover_pictures, picture_attachment

CHAT = "json_extract(m.payload, '$.chat_guid')"
MESSAGES = """SELECT m.guid, m.at, m.payload, u.edited_at, u.unsent_at, u.at, u.payload
FROM messages m LEFT JOIN updates u ON u.rowid = (
    SELECT rowid FROM updates WHERE guid = m.guid AND at <= ?
    ORDER BY (unsent_at <> '') DESC, at DESC, rowid DESC LIMIT 1
)"""
CONTEXT_LINES = 20
CONTEXT_CHARS = 1500
DAYS_PER_COMMIT = 100
# The writer reads the context above the day's own lines, so the marks say where the day begins.
EARLIER = "===== EARLIER TALK: recorded on its own day; never record or quote it ====="
EARLIER_END = "===== END EARLIER TALK ====="
NAMED_PEOPLE = 12


@dataclass(frozen=True)
class Message:
    guid: str
    at: float
    changed_at: float
    text: str
    attachments: tuple[str | dict, ...]
    chat_name: str
    is_group: bool
    participants: tuple[str, ...]
    sender: str
    sender_name: str
    is_from_me: bool
    reaction: str
    target: str
    edited: str
    unsent: str


@dataclass(frozen=True)
class Capture:
    source_id: str
    path: str
    handles: tuple[str, ...]
    content: bytes
    context: str
    fingerprint: str
    day: date
    conversation: str
    retry_pictures: bool
    pictures_exhausted: int


def attachment_label(attachment: str | dict) -> str:
    name = (
        attachment
        if isinstance(attachment, str)
        else (attachment.get("name") or attachment.get("filename") or attachment.get("original_path") or "")
    )
    return PurePosixPath(name).name or "unnamed"


def attachment_marker(attachment: str | dict) -> str:
    return f"[attachment: {single_line(attachment_label(attachment))}]"


def conversation_token(chat: str) -> str:
    return hashlib.sha256(chat.encode()).hexdigest()[:24]


def messages(db: sqlite3.Connection, sql: str, params: tuple, *, as_of: float = float("inf")) -> list[Message]:
    result: list[Message] = []
    for guid, at, raw, edited, unsent, changed_at, update in db.execute(f"{MESSAGES} {sql}", (as_of, *params)):
        original = json.loads(raw)
        payload = {**original, **json.loads(update)} if update is not None else original
        if update is None:
            edited, unsent = original.get("edited_at"), original.get("unsent_at")
            mutation = [datetime.fromisoformat(stamp) for stamp in (edited, unsent) if stamp]
            changed_at = max((stamp.replace(tzinfo=stamp.tzinfo or UTC).timestamp() for stamp in mutation), default=at)
        changed_at = max(at, changed_at or at)
        # A message first collected after a mutation has no earlier text to replay.
        if changed_at > as_of:
            continue
        result.append(
            Message(
                guid=guid,
                at=at,
                changed_at=changed_at,
                text=payload.get("text") or "",
                attachments=tuple(payload.get("attachments", [])),
                chat_name=payload.get("chat_name") or "",
                is_group=bool(payload.get("is_group")),
                participants=tuple(payload.get("participants") or ()),
                sender=payload.get("sender") or "",
                sender_name=payload.get("sender_name") or "",
                is_from_me=bool(payload.get("is_from_me")),
                reaction=str(payload.get("reaction_emoji") or payload.get("reaction_type") or "reaction")
                if payload.get("is_reaction")
                else "",
                target=payload.get("reacted_to_guid") or "",
                edited=edited or "",
                unsent=unsent or "",
            )
        )
    return result


def midnight(settings: Settings, day: date) -> float:
    return datetime.combine(day, time.min, settings.timezone).timestamp()


def discover(settings: Settings, db: sqlite3.Connection, since: date | None) -> None:
    previous = db.execute("SELECT message_row, update_row FROM filing_progress").fetchone()
    latest = db.execute("SELECT coalesce(max(rowid), 0) FROM messages").fetchone()[0]
    latest_update = db.execute("SELECT coalesce(max(rowid), 0) FROM updates").fetchone()[0]
    touched: set[tuple[str, str]] = set()
    if previous is not None:
        rows = db.execute(
            f"SELECT {CHAT}, m.at FROM messages m WHERE m.rowid > ? UNION ALL "
            f"SELECT {CHAT}, m.at FROM updates u JOIN messages m ON m.guid = u.guid WHERE u.rowid > ?",
            previous,
        )
        touched.update(
            (chat, datetime.fromtimestamp(at, settings.timezone).date().isoformat()) for chat, at in rows if chat
        )
    if since is not None:
        rows = db.execute(f"SELECT {CHAT}, m.at FROM messages m WHERE m.at >= ?", (midnight(settings, since),))
        touched.update(
            (chat, datetime.fromtimestamp(at, settings.timezone).date().isoformat()) for chat, at in rows if chat
        )
    # Keep the days due even when a quiet window or a failed commit outlasts this cursor.
    with db:
        db.executemany("INSERT OR IGNORE INTO filing_pending VALUES (?, ?)", touched)
        db.execute("INSERT OR REPLACE INTO filing_progress VALUES (1, ?, ?)", (latest, latest_update))


def single_line(text: str) -> str:
    return " ".join(text.splitlines()).strip()


def sender_name(settings: Settings, message: Message) -> str:
    return settings.owner.name if message.is_from_me else message.sender_name or message.sender or "Unknown sender"


def message_prefix(settings: Settings, message: Message) -> str:
    when = datetime.fromtimestamp(message.at, settings.timezone).strftime("%H:%M")
    return f"{when} {single_line(sender_name(settings, message))}"


def render_line(
    settings: Settings, message: Message, target: Message | None, descriptions: dict[int, str] | None = None
) -> str:
    prefix = message_prefix(settings, message)
    if message.unsent:
        return f"{prefix}: (unsent)"
    if message.reaction:
        preview = single_line(target.text[:60]) if target is not None and not target.unsent else ""
        return f'{prefix} reacted {single_line(message.reaction)} to "{preview}"'
    parts = [single_line(message.text)]
    for index, attachment in enumerate(message.attachments):
        parts.append(attachment_marker(attachment))
        if descriptions and index in descriptions:
            parts.append(f"[picture: {descriptions[index]}]")
    if message.edited:
        parts.append("(edited)")
    return f"{prefix}: {' '.join(part for part in parts if part)}"


def picture_descriptions(
    settings: Settings,
    db: sqlite3.Connection,
    options: PictureOptions,
    title: str,
    kind: str,
    people: list[tuple[str, str]],
    keys: tuple[str, ...],
    country_code: str,
    current: list[Message],
    lines: list[str],
    *,
    allow_picture_calls: bool,
) -> tuple[dict[str, dict[int, str]], bool, int]:
    descriptions: dict[str, dict[int, str]] = {}
    people_context = None
    retry = False
    exhausted = 0
    for index, message in enumerate(current):
        if message.unsent or message.reaction or not message.attachments:
            continue
        positions: dict[str, list[int]] = defaultdict(list)
        for attachment_index, attachment in enumerate(message.attachments):
            if guest_path := picture_attachment(attachment):
                positions[guest_path].append(attachment_index)
        if not positions:
            continue
        downloaded: list[tuple[str, str, str | None, int]] = db.execute(
            """
            SELECT a.guest_path, a.name, p.description, coalesce(p.attempts, 0)
            FROM attachments a LEFT JOIN picture_descriptions p ON p.guid = a.guid AND p.name = a.name
            WHERE a.guid = ? AND a.fetched = 1
            """,
            (message.guid,),
        ).fetchall()
        for guest_path, name, description, attempts in downloaded:
            indices = positions.get(guest_path)
            if not indices:
                continue
            if description:
                descriptions.setdefault(message.guid, {}).update(dict.fromkeys(indices, description))
            if description is not None or attempts >= TRIES:
                continue
            path = settings.state / "texts" / "attachments" / message.guid / name
            if not path.is_file():
                continue
            if not allow_picture_calls:
                retry = True
                continue
            if people_context is None:
                scope = settle(settings, [Key(key) for key in keys]).scope
                entries = map_entries(settings, scope, people_only=True)
                offered = render_map(entries, tuple(key for _, key in people if key))
                titles = {key: entry.title for entry in entries for key in entry.person_keys or ()}
                participants = ", ".join(
                    dict.fromkeys(
                        titles.get(key, person) if key and handle_key(person, country_code) == key else person
                        for person, key in people
                    )
                )
                people_context = f"Conversation: {title} ({kind})\nParticipants: {participants}\n\nPeople\n{offered}"
            nearby = "\n".join(lines[max(0, index - 4) : index + 3])
            label = single_line(attachment_label(message.attachments[indices[0]]))
            prompt = (
                f"{people_context}\n\nPicture: {label}\n"
                f"Sender: {single_line(sender_name(settings, message))}\n\nConversation lines\n{nearby}"
            )
            description = describe(path, options, prompt)
            attempts += 1
            with db:
                db.execute(
                    "INSERT INTO picture_descriptions (guid, name, attempts, description) VALUES (?, ?, ?, ?)"
                    " ON CONFLICT (guid, name) DO UPDATE SET attempts = excluded.attempts,"
                    " description = excluded.description",
                    (message.guid, name, attempts, description),
                )
            if description:
                descriptions.setdefault(message.guid, {}).update(dict.fromkeys(indices, description))
            if description is None:
                allow_picture_calls = False
                retry |= attempts < TRIES
                exhausted += attempts == TRIES
    return descriptions, retry, exhausted


def writer_context(day: date, about: str, lines: list[str]) -> str:
    header = f"date: {day}\nconversation: {about}"
    if not lines:
        return header
    room = CONTEXT_CHARS
    included: list[str] = []
    for line in reversed(lines):
        if len(line) + 1 > room:
            if not included:
                included.append(line[: room - 2] + "…")
            break
        included.append(line)
        room -= len(line) + 1
    return "\n".join((header, EARLIER, *reversed(included), EARLIER_END))


def capture_day(
    settings: Settings,
    db: sqlite3.Connection,
    chat: str,
    day: date,
    now: datetime,
    quiet: int,
    *,
    as_of: float = float("inf"),
    country_code: str = DEFAULT_COUNTRY_CODE,
    pictures: PictureOptions | None = None,
    allow_picture_calls: bool = True,
) -> Capture | None:
    start, end = midnight(settings, day), midnight(settings, day + timedelta(days=1))
    today = now.astimezone(settings.timezone).date()
    if day > today:
        return None
    current = messages(
        db,
        f"WHERE {CHAT} = ? AND m.at >= ? AND m.at < ? AND m.at <= ? ORDER BY m.at, m.rowid",
        (chat, start, end, as_of),
        as_of=as_of,
    )
    if not current or (day == today and quiet and max(m.changed_at for m in current) > now.timestamp() - quiet * 60):
        return None
    earlier = messages(
        db,
        f"WHERE {CHAT} = ? AND m.at < ? ORDER BY m.at DESC, m.rowid DESC LIMIT ?",
        (chat, start, CONTEXT_LINES),
        as_of=as_of,
    )
    earlier.reverse()
    related = {m.guid: m for m in (*earlier, *current)}
    for target in {m.target for m in related.values() if m.target and not m.unsent} - related.keys():
        matching = messages(db, "WHERE m.guid = ?", (target,), as_of=as_of)
        if matching:
            related[target] = matching[0]

    names = {
        handle_key(m.sender, country_code) or m.sender: m.sender_name
        for m in (*earlier, *current)
        if m.sender and m.sender_name and not m.is_from_me
    }
    own = {m.sender for m in (*earlier, *current) if m.sender and m.is_from_me}
    own_keys = {handle_key(handle, country_code) for handle in own} - {""}
    handles: dict[str, tuple[str, str]] = {}
    for message in current:
        for handle in (*message.participants, message.sender):
            key = handle_key(handle, country_code)
            if handle and handle not in own and key not in own_keys:
                identity = key or handle
                handles.setdefault(identity, (names.get(identity, handle), key))
    group = current[-1].is_group
    title = next((m.chat_name for m in reversed(current) if m.chat_name), "")
    if not title:
        title = "Group conversation" if group else next((name for name, _ in handles.values()), "Direct conversation")
    people = [(settings.owner.name, key) for key in sorted(own_keys) or [""]]
    people.extend(handles.values())
    keys = tuple(handle for _, handle in handles.values() if handle)
    kind = "group" if group else "direct"
    header = [
        "---",
        f"title: {json.dumps(title, ensure_ascii=False)}",
        f"kind: {kind}",
        f"date: {day}",
        "participants:",
    ]
    header.extend(f"  - {json.dumps({'name': name, 'handle': handle}, ensure_ascii=False)}" for name, handle in people)
    lines = [render_line(settings, m, related.get(m.target)) for m in current]
    retry_pictures, pictures_exhausted = False, 0
    if pictures is not None and day >= pictures.since:
        descriptions, retry_pictures, pictures_exhausted = picture_descriptions(
            settings,
            db,
            pictures,
            title,
            kind,
            people,
            keys,
            country_code,
            current,
            lines,
            allow_picture_calls=allow_picture_calls,
        )
        for index, message in enumerate(current):
            if message.guid in descriptions:
                lines[index] = render_line(settings, message, related.get(message.target), descriptions[message.guid])
    others = [single_line(name) for name, _ in handles.values()]
    about = f"{json.dumps(title, ensure_ascii=False)} ({kind})"
    if others:
        about += ", with " + ", ".join(others[:NAMED_PEOPLE]) + (" and others" if len(others) > NAMED_PEOPLE else "")
    context = writer_context(
        day,
        about,
        [
            f"{datetime.fromtimestamp(m.at, settings.timezone):%m-%d} {render_line(settings, m, related.get(m.target))}"
            for m in earlier
        ],
    )
    token = conversation_token(chat)
    path = str(Path(settings.layout.sources) / "texts" / f"{day.year:04d}" / f"{day:%m-%d}" / f"{token}.md")
    stamps = sorted((m.guid, m.edited, m.unsent) for m in current)
    fingerprint = hashlib.sha256(json.dumps(stamps).encode()).hexdigest()
    content = "\n".join((*header, "---", *lines, "")).encode()
    return Capture(
        f"texts:{token}:{day}",
        path,
        keys,
        content,
        context,
        fingerprint,
        day,
        token,
        retry_pictures,
        pictures_exhausted,
    )


def offer(settings: Settings, captures: list[Capture], now: datetime, history_before: date | None) -> None:
    with (settings.state / "publish.lock").open("a+b") as lock, closing(queue.open_db(settings)) as db:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if repository_branch(settings) != settings.branch:
            raise ValueError("hub.branch: repository is not ready")
        changed: dict[Path, bytes] = {}
        offers: list[tuple[Capture, Path]] = []
        for capture in captures:
            path = queue.source_path(settings, capture.path)
            if path != settings.root / capture.path:
                raise ValueError("texts source path resolves outside its expected location")
            existing = path.read_bytes() if path.is_file() else None
            if existing is not None and existing != capture.content:
                current = queue.get(db, capture.source_id, queue.file_version(path))
                if (
                    current
                    and current.fingerprint == capture.fingerprint
                    and current.state in {"due", "retrying", "attention"}
                ):
                    # Keep the queued bytes available until the librarian reads them.
                    continue
            committed = versions.git_bytes(settings.root, "show", f"HEAD:{capture.path}")
            if committed != capture.content:
                changed[path] = capture.content
            elif existing != committed:
                git(settings, "restore", "--source=HEAD", "--worktree", "--", capture.path)
            offers.append((capture, path))
        if changed:
            write_commit(settings, changed, "texts: capture conversation days")
        for capture, path in offers:
            scope = settle(settings, [Key(handle) for handle in capture.handles]).scope
            history = history_before is not None and capture.day < history_before
            queue.enqueue(
                db,
                queue.Source(
                    capture.source_id,
                    queue.file_version(path),
                    "texts",
                    capture.path,
                    scope,
                    now,
                    context=capture.context,
                    fingerprint=capture.fingerprint,
                    history_day=capture.day if history else None,
                    history_group=capture.conversation if history else "",
                    keys=capture.handles,
                ),
                supersede_unread=True,
            )


def file_days(
    settings: Settings,
    db: sqlite3.Connection,
    since: date | None,
    now: datetime,
    quiet: int,
    history_before: date | None = None,
    *,
    replay: bool = False,
    country_code: str = DEFAULT_COUNTRY_CODE,
    pictures: PictureOptions | None = None,
) -> None:
    discover(settings, db, since)
    # The guest's timestamps can be ahead of the host's clock.
    as_of = now.timestamp() if replay else float("inf")
    if pictures is not None:
        discover_pictures(settings, db, midnight(settings, pictures.since), as_of)
    pending = db.execute("SELECT chat_guid, day FROM filing_pending ORDER BY day, chat_guid").fetchall()
    exhausted = 0
    allow_picture_calls = True
    try:
        for offset in range(0, len(pending), DAYS_PER_COMMIT):
            ready: list[Capture] = []
            completed: list[tuple[str, str]] = []
            for chat, day in pending[offset : offset + DAYS_PER_COMMIT]:
                day_date = date.fromisoformat(day)
                capture = capture_day(
                    settings,
                    db,
                    chat,
                    day_date,
                    now,
                    quiet,
                    as_of=as_of,
                    country_code=country_code,
                    pictures=pictures,
                    allow_picture_calls=allow_picture_calls,
                )
                if capture is None:
                    continue
                ready.append(capture)
                exhausted += capture.pictures_exhausted
                if capture.retry_pictures or capture.pictures_exhausted:
                    allow_picture_calls = False
                if capture.retry_pictures:
                    continue
                if replay:
                    future = db.execute(
                        f"SELECT 1 FROM messages m WHERE {CHAT} = ? AND m.at >= ? AND m.at < ? AND ("
                        "m.at > ? OR EXISTS (SELECT 1 FROM updates u WHERE u.guid = m.guid AND u.at > ?) "
                        "OR julianday(json_extract(m.payload, '$.edited_at')) > julianday(?) "
                        "OR julianday(json_extract(m.payload, '$.unsent_at')) > julianday(?)) LIMIT 1",
                        (
                            chat,
                            midnight(settings, day_date),
                            midnight(settings, day_date + timedelta(days=1)),
                            as_of,
                            as_of,
                            now.isoformat(),
                            now.isoformat(),
                        ),
                    ).fetchone()
                    if future:
                        continue
                completed.append((chat, day))
            if not ready:
                continue
            offer(settings, ready, now, history_before)
            with db:
                db.executemany("DELETE FROM filing_pending WHERE chat_guid = ? AND day = ?", completed)
    finally:
        if exhausted:
            print(f"hub-texts: {exhausted} picture(s) could not be described after {TRIES} tries")
