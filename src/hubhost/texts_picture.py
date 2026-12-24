"""List the pictures visible in a filed conversation day and export their JPEGs."""

from __future__ import annotations

import re
import sqlite3
import subprocess
import sys
import tempfile
from collections import Counter
from contextlib import closing
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path

from hubcore import versions
from hubcore.settings import Settings
from hubhost.reader import Refused, confined_path, refused_parts
from hubhost.texts import DATABASE, path_component
from hubhost.texts_file import (
    CHAT,
    Message,
    attachment_label,
    attachment_marker,
    conversation_token,
    message_prefix,
    messages,
    midnight,
    single_line,
)
from hubhost.texts_pictures import convert_picture, picture_attachment

FILED_DAY = re.compile(r"(\d{4})/(\d{2}-\d{2})/([0-9a-f]{24})\.md")
LABEL_CONTROLS = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]")


class PictureUnavailable(Exception):
    """The filed text could not be read for a picture listing."""


@dataclass(frozen=True)
class Picture:
    time: str
    label: str
    guid: str
    stored_name: str | None


def _local_path(root: Path, relative: Path, refused: tuple[str, ...]) -> Path:
    result = confined_path(root, relative.as_posix(), refused)
    if result != root / relative:
        raise Refused("path redirects to another file")
    return result


def _filed_text(settings: Settings, text_file: Path, refused: tuple[str, ...]) -> tuple[Path, date, str]:
    if text_file.is_absolute():
        if not text_file.is_relative_to(settings.root):
            raise Refused("text is outside the hub")
        text_file = text_file.relative_to(settings.root)
    source = _local_path(settings.root, text_file, refused)
    tree = Path(settings.layout.sources) / "texts"
    match = FILED_DAY.fullmatch(text_file.relative_to(tree).as_posix()) if text_file.is_relative_to(tree) else None
    if match is None:
        raise PictureUnavailable("expected a filed text conversation day")
    if not source.is_file():
        raise PictureUnavailable("filed text is missing")
    return source, date.fromisoformat(f"{match[1]}-{match[2]}"), match[3]


def _day_messages(settings: Settings, db: sqlite3.Connection, day: date, token: str) -> list[Message]:
    start, end = midnight(settings, day), midnight(settings, day + timedelta(days=1))
    chats = db.execute(f"SELECT DISTINCT {CHAT} FROM messages m WHERE m.at >= ? AND m.at < ?", (start, end))
    matching = [chat for (chat,) in chats if chat and conversation_token(chat) == token]
    if len(matching) != 1:
        raise PictureUnavailable("filed text has no unique conversation in the texts store")
    return messages(db, f"WHERE {CHAT} = ? AND m.at >= ? AND m.at < ? ORDER BY m.at, m.rowid", (*matching, start, end))


def _filed_line(settings: Settings, message: Message) -> str:
    # A description may be absent or may have been added after the attachment was filed.
    line = re.escape(f"{message_prefix(settings, message)}: {single_line(message.text)}".rstrip())
    for attachment in message.attachments:
        line += re.escape(f" {attachment_marker(attachment)}") + r"(?: \[picture: .*?\])?"
    return line + (r" \(edited\)" if message.edited else "")


def _visible_messages(settings: Settings, current: list[Message], lines: list[str]) -> list[Message]:
    candidates = [
        (_filed_line(settings, message), message)
        for message in current
        if message.attachments and not (message.unsent or message.reaction)
    ]
    # When identical messages cannot all be accounted for, their occurrences are ambiguous.
    counts = Counter(pattern for pattern, _ in candidates)
    visible = {
        pattern for pattern, count in counts.items() if sum(bool(re.fullmatch(pattern, s)) for s in lines) >= count
    }
    return [message for pattern, message in candidates if pattern in visible]


def _pictures(settings: Settings, db: sqlite3.Connection, visible: list[Message]) -> list[Picture]:
    pictures: list[Picture] = []
    for message in visible:
        fetched = dict(
            db.execute("SELECT guest_path, name FROM attachments WHERE guid = ? AND fetched = 1", (message.guid,))
        )
        time = message_prefix(settings, message).split(" ", 1)[0]
        for attachment in message.attachments:
            if guest_path := picture_attachment(attachment):
                label = LABEL_CONTROLS.sub(" ", attachment_label(attachment))
                pictures.append(Picture(time, label, message.guid, fetched.get(guest_path)))
    return pictures


def _export_picture(state: Path, picture: Picture, refused: tuple[str, ...], source: Path, text: str) -> str:
    name = picture.stored_name
    if name is None:
        return "not fetched"
    if not path_component(picture.guid) or not path_component(name):
        return "path denied"
    try:
        original = _local_path(state, Path("texts/attachments") / picture.guid / name, refused)
        if not original.is_file():
            return "file missing"
        image = _local_path(state, Path("texts/pictures") / picture.guid / f"{name}.jpg", refused)
        if len(str(image).splitlines()) != 1:
            return "path denied"
        image.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="picture-", dir=image.parent) as folder:
            converted = Path(folder) / "picture.jpg"
            convert_picture(original, converted)
            if source.read_text(encoding="utf-8") != text:
                raise PictureUnavailable("filed text changed while opening its pictures")
            converted.replace(image)
    except Refused:
        return "path denied"
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        return "conversion failed"
    return str(image)


def _list_pictures(settings: Settings, text_file: Path) -> list[str]:
    refused = refused_parts(settings)
    source, day, token = _filed_text(settings, text_file, refused)
    text = source.read_text(encoding="utf-8")
    if versions.withholding_marked(text):
        raise PictureUnavailable("filed text is withheld or redacted")
    lines = [line for line in versions.body(text).splitlines() if "[attachment: " in line]
    if not lines:
        return []
    database = _local_path(settings.state, Path("texts") / DATABASE, refused)
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("BEGIN")
        current = _day_messages(settings, db, day, token)
        visible = _visible_messages(settings, current, lines)
        pictures = _pictures(settings, db, visible)
    rows = []
    for picture in pictures:
        result = _export_picture(settings.state, picture, refused, source, text)
        rows.append(f"{picture.time}\t{picture.label}\t{result}")
    if pictures and source.read_text(encoding="utf-8") != text:
        raise PictureUnavailable("filed text changed while opening its pictures")
    return rows


def print_pictures(settings: Settings, text_file: Path) -> int:
    try:
        rows = _list_pictures(settings, text_file)
    except PictureUnavailable as error:
        reason = str(error)
    except Refused:
        reason = "path denied"
    except sqlite3.Error:
        reason = "could not read the texts store"
    except (OSError, ValueError, RuntimeError):
        reason = "could not read the filed text"
    else:
        for row in rows:
            print(row)
        return 0
    print(reason, file=sys.stderr)
    return 1
