"""Collect messages, attachments and contacts through a read-only guest gate."""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import sqlite3
import subprocess
import tempfile
import unicodedata
from collections.abc import Callable, Iterator, Sequence
from contextlib import closing, contextmanager
from datetime import UTC, date, datetime, timedelta
from pathlib import Path, PurePosixPath
from typing import BinaryIO, TypeGuard

from hubcore.settings import Settings, SettingsError, calendar_day, load
from hubhost.texts_file import file_days
from hubhost.texts_people import Contact, PeopleFailure, people_options, sync_people
from hubhost.texts_pictures import SCHEMA as PICTURES_SCHEMA
from hubhost.texts_pictures import picture_options

DATABASE = "texts.sqlite"
SSH_TIMEOUT = 60
ATTACHMENT_TIMEOUT = 600
ATTACHMENT_NAME_BYTES = 200
OUTAGE_SECONDS = 600
SWEEP_SECONDS = 3600
CONTACTS_SECONDS = 86400
SCHEMA = """
CREATE TABLE IF NOT EXISTS progress (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
    cursor INTEGER NOT NULL DEFAULT 0,
    swept_at REAL,
    sweep_error TEXT,
    failed_since REAL,
    reported INTEGER NOT NULL DEFAULT 0
);
INSERT OR IGNORE INTO progress (singleton) VALUES (1);
CREATE TABLE IF NOT EXISTS messages (
    guid TEXT PRIMARY KEY,
    chat_id INTEGER NOT NULL,
    at REAL NOT NULL,
    payload TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS messages_at ON messages (at);
CREATE TABLE IF NOT EXISTS updates (
    guid TEXT NOT NULL,
    edited_at TEXT NOT NULL,
    unsent_at TEXT NOT NULL,
    at REAL NOT NULL,
    payload TEXT NOT NULL,
    PRIMARY KEY (guid, edited_at, unsent_at)
);
CREATE INDEX IF NOT EXISTS updates_at ON updates (at);
CREATE TABLE IF NOT EXISTS attachments (
    guid TEXT NOT NULL,
    guest_path TEXT NOT NULL,
    name TEXT NOT NULL,
    at REAL NOT NULL,
    missing INTEGER NOT NULL,
    fetched INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (guid, guest_path)
);
CREATE INDEX IF NOT EXISTS pending_attachments ON attachments (at) WHERE fetched = 0;
CREATE TABLE IF NOT EXISTS contacts (
    uid TEXT NOT NULL,
    first_name TEXT NOT NULL,
    last_name TEXT NOT NULL,
    nickname TEXT NOT NULL,
    organization TEXT NOT NULL,
    phones TEXT NOT NULL,
    emails TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS contact_refresh (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
    attempted_at REAL NOT NULL,
    problem TEXT NOT NULL DEFAULT '',
    failed_since REAL,
    reported INTEGER NOT NULL DEFAULT 0
);
"""
FILING_SCHEMA = """
CREATE INDEX IF NOT EXISTS messages_chat_at ON messages (json_extract(payload, '$.chat_guid'), at);
CREATE TABLE IF NOT EXISTS filing_progress (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
    message_row INTEGER NOT NULL,
    update_row INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS filing_pending (
    chat_guid TEXT NOT NULL,
    day TEXT NOT NULL,
    PRIMARY KEY (chat_guid, day)
);
"""


class GuestError(Exception):
    """SSH or imsg failed to serve a request."""


class FileRefused(GuestError):
    """The guest gate did not serve this attachment."""


class MalformedResponse(GuestError):
    """The guest replied outside the documented protocol."""


def one_line(error: object) -> str:
    return " ".join(str(error).split())[:300]


def ssh(guest: str, request: str, *, output: BinaryIO | None = None) -> bytes:
    """Send one forced command, optionally streaming its stdout into a file."""
    attachment = request.startswith("file ")
    timeout = ATTACHMENT_TIMEOUT if attachment else SSH_TIMEOUT
    command = [
        "ssh", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "-o", "IdentitiesOnly=yes",
        "-o", "ControlMaster=no", "-o", "ControlPath=none", guest, request,
    ]  # fmt: skip
    try:
        result = subprocess.run(
            command, stdin=subprocess.DEVNULL, stdout=output if output is not None else subprocess.PIPE,
            stderr=subprocess.PIPE, timeout=timeout, check=False,
        )  # fmt: skip
    except subprocess.TimeoutExpired as error:
        raise GuestError(f"SSH timed out after {timeout} seconds") from error
    except OSError as error:
        raise GuestError(f"SSH failed: {one_line(error)}") from error
    if result.returncode:
        if attachment and result.returncode == 2:
            raise FileRefused("guest refused attachment")
        why = one_line(result.stderr.decode(errors="replace"))
        raise GuestError(f"SSH exit {result.returncode}" + (f": {why}" if why else ""))
    return result.stdout or b""


def timestamp(value: str) -> float:
    when = datetime.fromisoformat(value)
    return (when if when.tzinfo is not None else when.replace(tzinfo=UTC)).timestamp()


def rowid(value: object) -> TypeGuard[int]:
    return type(value) is int and -(2**63) <= value < 2**63


def path_component(value: object) -> TypeGuard[str]:
    return (
        isinstance(value, str) and bool(value) and value not in {".", ".."} and "/" not in value and "\0" not in value
    )


def has_control_character(path: str) -> bool:
    return any(unicodedata.category(char) == "Cc" for char in path)


def attachment_name(stem: str, extension: str, collision_suffix: str = "") -> str:
    room = ATTACHMENT_NAME_BYTES - len(collision_suffix)
    # Reserve room for a stem even if the extension alone would exceed the limit.
    extension_bytes = extension.encode("utf-8")[: room - 1]
    kept_extension = extension_bytes.decode("utf-8", errors="ignore")
    stem_room = room - len(kept_extension.encode("utf-8"))
    kept_stem = stem.encode("utf-8")[:stem_room].decode("utf-8", errors="ignore")
    return f"{kept_stem or '_'}{collision_suffix}{kept_extension}"


def read_page(guest: str, request: str) -> dict:
    verb = request.split(" ", 1)[0]
    raw = ssh(guest, request)
    try:
        if len(raw.splitlines()) != 1:
            raise ValueError
        response = json.loads(raw.decode("utf-8"))
        if response["jsonrpc"] != "2.0" or type(response["id"]) is not int or response["id"] != 1:
            raise ValueError
        if "error" in response:
            error = response["error"]
            if "result" in response or type(error["code"]) is not int or not isinstance(error["message"], str):
                raise ValueError
            raise GuestError(f"{verb}: imsg error {error['code']}: {one_line(error['message'])}")
        result = response["result"]
        if not isinstance(result["messages"], list):
            raise ValueError
        for message in result["messages"]:
            if not isinstance(message, dict):
                raise ValueError
            if verb == "after" and "type" in message:
                continue
            if not rowid(message["id"]) or not rowid(message["chat_id"]) or not path_component(message["guid"]):
                raise ValueError
            message["guid"].encode("utf-8")
            timestamp(message["created_at"])
            for field in ("edited_at", "unsent_at"):
                if field in message:
                    timestamp(message[field])
            if not isinstance(message["attachments"], list):
                raise ValueError
            for attachment in message["attachments"]:
                if not isinstance(attachment, dict):
                    raise ValueError
                for field in ("filename", "original_path"):
                    if field in attachment:
                        if not isinstance(attachment[field], str):
                            raise ValueError
                        attachment[field].encode("utf-8")
        return result
    except (TypeError, KeyError, ValueError, OverflowError) as error:
        raise MalformedResponse(f"malformed {verb} response") from error


def read_contacts(guest: str) -> list[Contact]:
    try:
        raw = ssh(guest, "contacts")
    except GuestError as error:
        raise GuestError(f"contacts: {error}") from error
    try:
        if len(raw.splitlines()) != 1:
            raise ValueError
        rows = json.loads(raw.decode("utf-8"))
        if not isinstance(rows, list):
            raise ValueError
        cards: list[Contact] = []
        for row in rows:
            if not isinstance(row, dict):
                raise ValueError
            uid = row["uid"]
            if not isinstance(uid, str) or not uid.isprintable() or any(char.isspace() for char in uid):
                raise ValueError
            names: list[str] = []
            for field in ("first", "last", "nickname", "organization"):
                name = row[field]
                if name is not None and not isinstance(name, str):
                    raise ValueError
                names.append(name or "")
            phones, emails = row["phones"], row["emails"]
            for handles in (phones, emails):
                if not isinstance(handles, list) or any(not isinstance(handle, str) for handle in handles):
                    raise ValueError
            for value in (*names, *phones, *emails):
                value.encode("utf-8")
            first, last, nickname, organization = names
            cards.append(Contact(uid, first, last, nickname, organization, tuple(phones), tuple(emails)))
        return cards
    except (KeyError, ValueError) as error:
        raise MalformedResponse("malformed contacts response") from error


def refresh_contacts(db: sqlite3.Connection, guest: str, now: datetime) -> str:
    previous = db.execute("SELECT attempted_at, failed_since, reported FROM contact_refresh").fetchone()
    attempted, failed_since, reported = previous or (None, None, False)
    at = now.timestamp()
    if failed_since is None and attempted is not None and at < attempted + CONTACTS_SECONDS:
        return ""
    try:
        cards = read_contacts(guest)
        with db:
            db.execute("DELETE FROM contacts")
            db.executemany(
                "INSERT INTO contacts VALUES (?, ?, ?, ?, ?, ?, ?)",
                [
                    (
                        card.uid,
                        card.first,
                        card.last,
                        card.nickname,
                        card.organization,
                        json.dumps(card.phones),
                        json.dumps(card.emails),
                    )
                    for card in cards
                ],
            )
            db.execute(
                "INSERT OR REPLACE INTO contact_refresh (singleton, attempted_at) VALUES (1, ?)",
                (at,),
            )
    except (GuestError, OSError, sqlite3.Error) as error:
        failed_since = at if failed_since is None else failed_since
        alert = not reported and (isinstance(error, MalformedResponse) or at - failed_since >= OUTAGE_SECONDS)
        with db:
            db.execute(
                "INSERT OR REPLACE INTO contact_refresh (singleton, attempted_at, problem, failed_since, reported) "
                "VALUES (1, ?, ?, ?, ?)",
                (at, str(error), failed_since, reported or alert),
            )
        return str(error) if alert else ""
    return ""


def stored_contacts(db: sqlite3.Connection) -> Iterator[Contact]:
    for uid, first, last, nickname, organization, phones, emails in db.execute("SELECT * FROM contacts"):
        yield Contact(uid, first, last, nickname, organization, tuple(json.loads(phones)), tuple(json.loads(emails)))


def queue_attachments(db: sqlite3.Connection, message: dict, at: float) -> None:
    if not message["attachments"]:
        return
    guid = message["guid"]
    known = dict(db.execute("SELECT guest_path, name FROM attachments WHERE guid = ?", (guid,)))
    used = {unicodedata.normalize("NFD", name.casefold()) for name in known.values()}
    for attachment in message["attachments"]:
        filename = attachment.get("filename") or ""
        guest_path = attachment.get("original_path") or filename
        remote = PurePosixPath(guest_path)
        original = PurePosixPath(filename or guest_path)
        if (
            (not remote.is_absolute() and remote.parts[:1] != ("~",))
            or has_control_character(guest_path)
            or not path_component(original.name)
        ):
            continue
        if guest_path in known:
            continue
        stem, extension = original.stem, original.suffix
        name = attachment_name(stem, extension)
        number = 2
        while unicodedata.normalize("NFD", name.casefold()) in used:
            name = attachment_name(stem, extension, f" ({number})")
            number += 1
        db.execute(
            "INSERT INTO attachments (guid, guest_path, name, at, missing) VALUES (?, ?, ?, ?, ?)",
            (guid, guest_path, name, at, attachment.get("missing") is True),
        )
        known[guest_path] = name
        used.add(unicodedata.normalize("NFD", name.casefold()))


def collect_pages(db: sqlite3.Connection, guest: str) -> None:
    (cursor,) = db.execute("SELECT cursor FROM progress").fetchone()
    while True:
        page = read_page(guest, f"after {cursor}")
        next_rowid, more = page.get("next_rowid"), page.get("has_more")
        messages = [row for row in page["messages"] if "type" not in row]
        if (
            not rowid(next_rowid)
            or next_rowid < cursor
            or type(more) is not bool
            or (more and next_rowid == cursor)
            or any(row["id"] > next_rowid for row in messages)
        ):
            raise MalformedResponse("malformed after response: invalid page cursor")
        with db:
            for message in messages:
                at = timestamp(message["created_at"])
                db.execute(
                    "INSERT INTO messages VALUES (?, ?, ?, ?) ON CONFLICT (guid) DO NOTHING",
                    (message["guid"], message["chat_id"], at, json.dumps(message)),
                )
                queue_attachments(db, message, at)
            # imsg may consume suppressed rows even when it returned no visible messages.
            db.execute("UPDATE progress SET cursor = ?", (next_rowid,))
        if not more:
            return
        cursor = next_rowid


def sync_directory(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def fetch_attachment(guest: str, guest_path: str, target: Path) -> None:
    # Pending rows from older versions may have been queued before validation.
    if has_control_character(guest_path):
        raise FileRefused("attachment path contains a control character")
    root = target.parent.parent
    root.mkdir(mode=0o700, exist_ok=True)
    fd, path = tempfile.mkstemp(dir=root, prefix=".download-")
    temporary = Path(path)
    try:
        with os.fdopen(fd, "wb") as stream:
            ssh(guest, f"file {guest_path}", output=stream)
            stream.flush()
            os.fsync(stream.fileno())
        target.parent.mkdir(mode=0o700, exist_ok=True)
        temporary.replace(target)
        sync_directory(target.parent)
        sync_directory(root)
        sync_directory(root.parent)
    finally:
        temporary.unlink(missing_ok=True)


def fetch_attachments(db: sqlite3.Connection, folder: Path, guest: str, now: datetime) -> None:
    cutoff = (now - timedelta(days=7)).timestamp()
    pending = db.execute(
        "SELECT guid, guest_path, name FROM attachments WHERE fetched = 0 AND (missing = 0 OR at > ?)",
        (cutoff,),
    ).fetchall()
    for guid, guest_path, name in pending:
        try:
            fetch_attachment(guest, guest_path, folder / guid / name)
        except (GuestError, OSError):
            with db:
                db.execute("UPDATE attachments SET missing = 1 WHERE guid = ? AND guest_path = ?", (guid, guest_path))
            continue
        with db:
            db.execute("UPDATE attachments SET fetched = 1 WHERE guid = ? AND guest_path = ?", (guid, guest_path))


def sweep_edits(db: sqlite3.Connection, guest: str, now: datetime) -> None:
    start = now - timedelta(hours=48)
    since = start.isoformat().replace("+00:00", "Z")
    # A message Messages has not attached to a chat reports chat 0, which the guest's history call rejects.
    chats = db.execute(
        "SELECT DISTINCT chat_id FROM messages WHERE at >= ? AND chat_id > 0 ORDER BY chat_id", (start.timestamp(),)
    )
    for (chat_id,) in chats.fetchall():
        page = read_page(guest, f"history {chat_id} {since}")
        with db:
            for message in page["messages"]:
                edited, unsent = message.get("edited_at", ""), message.get("unsent_at", "")
                if edited or unsent:
                    at = max(timestamp(value) for value in (edited, unsent) if value)
                    db.execute(
                        "INSERT INTO updates VALUES (?, ?, ?, ?, ?) "
                        "ON CONFLICT (guid, edited_at, unsent_at) DO NOTHING",
                        (message["guid"], edited, unsent, at, json.dumps(message)),
                    )
                queue_attachments(db, message, timestamp(message["created_at"]))


def pull_pass(db: sqlite3.Connection, folder: Path, guest: str, clock: Callable[[], datetime]) -> str:
    fetch_attachments(db, folder / "attachments", guest, clock())
    now = clock()
    swept_at, sweep_error = db.execute("SELECT swept_at, sweep_error FROM progress").fetchone()
    if swept_at is not None and now.timestamp() < swept_at + SWEEP_SECONDS:
        return sweep_error or ""
    with db:
        db.execute("UPDATE progress SET swept_at = ?", (now.timestamp(),))
    try:
        sweep_edits(db, guest, now)
    except (GuestError, OSError, sqlite3.Error) as error:
        with db:
            db.execute("UPDATE progress SET sweep_error = ?", (str(error),))
        raise
    with db:
        db.execute("UPDATE progress SET sweep_error = NULL")
    return ""


@contextmanager
def locked_store(state: Path) -> Iterator[tuple[Path, sqlite3.Connection] | None]:
    folder = state / "texts"
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield None
            return
        with closing(sqlite3.connect(folder / DATABASE)) as db:
            db.executescript(SCHEMA)
            yield folder, db
    finally:
        os.close(fd)


def pull(state: Path, guest: str, *, now: datetime | None = None) -> str:
    """Collect one pass and return any scheduler alerts."""

    def clock() -> datetime:
        return datetime.now(UTC) if now is None else now.astimezone(UTC)

    with locked_store(state) as store:
        if store is None:
            return ""
        folder, db = store
        malformed = False
        pages_read = False
        try:
            collect_pages(db, guest)
            pages_read = True
            problem = pull_pass(db, folder, guest, clock)
        except (GuestError, OSError, sqlite3.Error) as error:
            problem = str(error)
            malformed = isinstance(error, MalformedResponse)
        failed_since, reported = db.execute("SELECT failed_since, reported FROM progress").fetchone()
        alerts: list[str] = []
        with db:
            if not problem:
                db.execute("UPDATE progress SET failed_since = NULL, reported = 0")
            else:
                failed_at = clock().timestamp()
                first = failed_at if failed_since is None else failed_since
                alert = not reported and (malformed or failed_at - first >= OUTAGE_SECONDS)
                db.execute("UPDATE progress SET failed_since = ?, reported = ?", (first, reported or alert))
                if alert:
                    alerts.append(problem)
        contact_alert = refresh_contacts(db, guest, clock()) if pages_read else ""
        if contact_alert:
            alerts.append(contact_alert)
        return "\n".join(f"hub-texts: {guest}: {one_line(alert)}" for alert in alerts)


def file(settings: Settings, since: date | None, now: datetime | None = None) -> list[PeopleFailure]:
    table = settings.extra.get("texts")
    quiet = table.get("quiet_minutes", 15) if isinstance(table, dict) else 15
    if type(quiet) is not int or quiet < 0:
        raise SettingsError("[texts] quiet_minutes: expected a nonnegative integer")
    options = people_options(settings)
    pictures = picture_options(settings)
    history_before = (
        calendar_day(table["history_before"], "texts.history_before")
        if isinstance(table, dict) and "history_before" in table
        else None
    )
    with locked_store(settings.state) as store:
        if store is not None:
            _, db = store
            db.executescript(FILING_SCHEMA)
            as_of = now.timestamp() if now is not None else float("inf")
            failures = []
            if pictures is not None:
                db.executescript(PICTURES_SCHEMA)
                # Make newly identified people available for the first picture prompt in their chat.
                failures = sync_people(settings, db, stored_contacts(db), options, as_of=as_of)
            file_days(
                settings,
                db,
                since,
                now or datetime.now(UTC),
                quiet,
                history_before,
                replay=now is not None,
                country_code=options.country_code,
                pictures=pictures,
            )
            if pictures is not None:
                return failures
            return sync_people(settings, db, stored_contacts(db), options, as_of=as_of)
    return []


def show(state: Path, since: float) -> Iterator[str]:
    """Read stored messages by creation time and updates by mutation time."""
    path = state / "texts" / DATABASE
    if not path.exists():
        return
    with closing(sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True)) as db:
        rows = db.execute(
            """SELECT at, rowid AS sequence, payload, NULL AS kind FROM messages WHERE at >= ?
            UNION ALL
            SELECT at, rowid, payload, CASE WHEN unsent_at <> '' THEN 'unsent' ELSE 'edited' END
            FROM updates WHERE at >= ?
            ORDER BY at, kind, sequence""",
            (since, since),
        )
        for _, _, payload, kind in rows:
            if kind is not None:
                payload = json.dumps({**json.loads(payload), "type": kind})
            yield payload


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="hub-texts", description="Read texts from the Messages guest.")
    parser.add_argument("step", choices=("pull", "file", "show"))
    parser.add_argument("--settings", type=Path, default=os.environ.get("HUB_SETTINGS") or None)
    parser.add_argument("--since", help="YYYY-MM-DD for file, ISO date or datetime for show (UTC if no offset)")
    parser.add_argument("--now", help="ISO datetime for file replays (UTC if no offset)")
    args = parser.parse_args(argv)
    since_arg: str | None = args.since
    if (args.step == "show" and since_arg is None) or (args.step == "pull" and since_arg is not None):
        parser.error("show requires --since; pull takes no --since")
    if args.now is not None and args.step != "file":
        parser.error("--now is only for file")
    try:
        if args.settings is None:
            raise SettingsError("no settings file; pass --settings or set HUB_SETTINGS")
        settings = load(args.settings)
        if args.step == "show" and since_arg is not None:
            for line in show(settings.state, timestamp(since_arg)):
                print(line)
            return 0
        if args.step == "file":
            since = calendar_day(since_arg, "file --since") if since_arg is not None else None
            now = datetime.fromtimestamp(timestamp(args.now), UTC) if args.now is not None else None
            failures = file(settings, since, now)
            for failure in failures:
                print(f"hub-texts: contact {failure.card}: {one_line(failure.error)}")
            return int(bool(failures))
        table = settings.extra.get("texts")
        guest = table.get("guest") if isinstance(table, dict) else None
        if (
            not isinstance(guest, str)
            or not guest
            or guest.startswith("-")
            or any(char.isspace() or not char.isprintable() for char in guest)
        ):
            raise SettingsError("[texts] guest: expected an SSH destination")
        problem = pull(settings.state, guest)
    except ValueError as error:
        print(f"hub-texts: {one_line(error)}")
        return 2
    except subprocess.CalledProcessError as error:
        problem = f"hub-texts: git: {one_line(error.stderr or error.stdout or error)}"
    except (OSError, sqlite3.Error) as error:
        problem = f"hub-texts: local state: {one_line(error)}"
    if problem:
        print(problem)
    return int(bool(problem))
