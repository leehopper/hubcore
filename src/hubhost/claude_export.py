"""Read Claude's memory and account exports without unpacking archives."""

from __future__ import annotations

import json
import re
import unicodedata
import zlib
from collections import defaultdict
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Literal
from zipfile import BadZipFile, ZipFile, ZipInfo
from zoneinfo import ZoneInfo

from hubcore.layout import header_fields
from hubcore.settings import calendar_day
from hubcore.versions import CLAUDE_TURN_WITHHELD
from hubhost.process import clean

# Keep one excerpt well below the librarian's default 40,000-character part.
ATTACHMENT_CHARS = 8_000
MEMORY_DATE = re.compile(r"claude-memory-(\d{4}-\d{2}-\d{2})")
IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")
PART_ERRORS = (OSError, ValueError, RuntimeError, BadZipFile, EOFError, zlib.error)

Kind = Literal["memory", "conversations", "documents", "projects"]


@dataclass(frozen=True)
class Notice:
    message: str


def _escaped_path(name: str) -> str:
    # Git capture commands take pathspecs. Escape their special characters and the escape character.
    return re.sub(r"[%:*?\[\\]", lambda match: f"%{ord(match[0]):02X}", name)


def _canonical(name: str) -> str:
    return unicodedata.normalize("NFC", name).casefold()


@dataclass(frozen=True)
class Attachment:
    name: str
    text: str

    def render(self, *, for_scan: bool) -> str:
        heading = f"Attachment: {self.name or 'unnamed'}"
        if not self.text:
            return heading
        if for_scan:
            return f"{heading}\n\n{self.text}"
        text = self.text
        if len(text) > ATTACHMENT_CHARS:
            excerpt = text[:ATTACHMENT_CHARS]
            if not text[ATTACHMENT_CHARS].isspace():
                excerpt = re.sub(r"\S+$", "", excerpt)
            text = excerpt.rstrip() + "\n[Attachment excerpt truncated]"
        return f"{heading}\n\n" + "\n".join(f"> {line}" for line in text.splitlines())


@dataclass(frozen=True)
class DocumentReference:
    title: str
    key: str = ""

    def render(self, documents: Mapping[str, str]) -> str:
        path = documents.get(self.key)
        return f"Document: {self.title} ({path})" if path else f"Document: {self.title}"


@dataclass(frozen=True)
class Turn:
    heading: str
    body: tuple[str | DocumentReference, ...]
    attachments: tuple[Attachment, ...]

    def render(
        self, *, withheld: bool = False, for_scan: bool = False, documents: Mapping[str, str] | None = None
    ) -> str:
        if withheld:
            return f"{self.heading}\n\n{CLAUDE_TURN_WITHHELD}"
        sections = [self.heading]
        sections.extend(part if isinstance(part, str) else part.render(documents or {}) for part in self.body)
        sections.extend(attachment.render(for_scan=for_scan) for attachment in self.attachments)
        return "\n\n".join(sections)


@dataclass(frozen=True)
class ExportSource:
    kind: Kind
    key: str
    day: date
    title: str
    body: str
    project: str = ""
    turns: tuple[Turn, ...] = ()
    documents: tuple[ExportSource, ...] = ()
    destination: Path | None = None
    conversation: str = ""
    filename: str = ""
    created_at: str = ""

    @property
    def family(self) -> str:
        return {
            "memory": "claude-memory",
            "conversations": "claude-conversation",
            "documents": "claude-document",
            "projects": "claude-project",
        }[self.kind]

    @property
    def relative(self) -> Path:
        if self.destination is not None:
            return self.destination
        if self.kind == "memory":
            return Path("memory", _escaped_path(self.key))
        return Path("conversations", f"{self.day.year:04d}", f"{self.day.month:02d}", f"{self.key}.md")


def _member_parts(member: ZipInfo) -> list[str]:
    parts = member.filename.split("/")
    if member.is_dir() or any(part in {"", ".", "..", "__MACOSX"} or not part.isprintable() for part in parts):
        return []
    return parts


def _memory_key(parts: list[str]) -> str | None:
    match parts:
        case ["profile.md" | "preferences.md" as filename]:
            return filename
        case ["people" | "areas" | "topics" as folder, filename] if filename.endswith(".md"):
            return f"{folder}/{filename}"
        case ["projects", project, *notes] if len(notes) in (1, 2) and notes[-1].endswith(".md"):
            return f"projects/{project}.md"
    return None


def read_memory(path: Path) -> Iterator[ExportSource | Notice | str]:
    """Yield grouped memory sources or a diagnostic for an unreadable group."""
    if not path.is_file():
        raise ValueError("expected a memory archive file")
    with ZipFile(path) as archive:
        groups: dict[str, list[tuple[str, ZipInfo]]] = defaultdict(list)
        date_names = [path.stem, path.parent.name]
        unmatched = 0
        for member in archive.infolist():
            parts = _member_parts(member)
            if parts and MEMORY_DATE.fullmatch(parts[0]):
                date_names.append(parts.pop(0))
            if key := _memory_key(parts):
                filename = "/".join(parts[2:]) if key.startswith("projects/") else parts[-1]
                groups[key].append((filename, member))
            elif parts and parts[-1].lower().endswith(".md"):
                unmatched += 1
        if unmatched:
            yield Notice(f"memory archive: {unmatched} Markdown members did not match a supported path")
        day = next(
            (
                calendar_day(match[1], "memory export date")
                for name in date_names
                if (match := MEMORY_DATE.fullmatch(name))
            ),
            None,
        )
        if day is None:
            raise ValueError("use a memory archive or enclosing folder named claude-memory-YYYY-MM-DD")
        if not groups:
            raise ValueError("no supported Markdown files in the memory archive")
        for key, members in sorted(groups.items()):
            label = f"claude/memory/{_escaped_path(key)}"
            filenames = [name for name, _ in members]
            if len(set(filenames)) != len(filenames):
                yield f"{label}: duplicate Markdown filenames"
                continue
            try:
                files = [
                    (filename, archive.read(member).decode("utf-8-sig").rstrip())
                    for filename, member in sorted(members, key=lambda entry: entry[0])
                ]
            except PART_ERRORS:
                yield f"{label}: could not read its Markdown"
                continue
            if key.startswith("projects/"):
                project = clean(Path(key).stem)
                body = "\n\n".join(f"## {clean(name)}\n\n{markdown}" for name, markdown in files)
                yield ExportSource("memory", key, day, project, body, project=project)
            else:
                ((filename, markdown),) = files
                title = clean(header_fields(markdown).get("name", "")) or clean(Path(filename).stem)
                yield ExportSource("memory", key, day, title, markdown)


def read_part(directory: Path, name: str, *, required: bool = True) -> object:
    """Read one JSON part, preferring an unpacked copy when both forms are present."""
    filename = f"{name}.json"
    stem = f"{name}-000"
    paths = [directory / filename, directory / stem / filename]
    if name == "projects":
        paths.extend([directory / name, directory / stem / name])
        if directory.name == name:
            paths.append(directory)
    paths.append(directory / f"{stem}.zip")
    for path in paths:
        if path.resolve() != path:
            raise ValueError(f"{name}: the export part must stay within the export folder")
        if not path.exists():
            continue
        if name == "projects" and path.is_dir() and path.name == name:
            rows = []
            for member_path in sorted(path.glob("*.json")):
                if member_path.resolve() != member_path or not member_path.is_file():
                    raise ValueError("projects: expected regular JSON files in the export folder")
                with member_path.open("rb") as stream:
                    rows.append(json.load(stream))
            if rows:
                return rows
            continue
        if not path.is_file():
            raise ValueError(f"{name}: expected a file")
        if path.suffix == ".json":
            with path.open("rb") as stream:
                return json.load(stream)
        with ZipFile(path) as archive:
            matches = [member for member in archive.infolist() if _member_parts(member)[-1:] == [filename]]
            if name == "projects" and not matches:
                rows = []
                for member in archive.infolist():
                    parts = _member_parts(member)
                    if len(parts) == 2 and parts[0] == name and parts[1].endswith(".json"):
                        with archive.open(member) as stream:
                            rows.append(json.load(stream))
                if rows:
                    return rows
            if len(matches) != 1:
                raise ValueError(f"{name}: expected one {filename} in {stem}.zip")
            with archive.open(matches[0]) as stream:
                return json.load(stream)
    if required:
        raise ValueError(f"{name}: export part is missing")
    return []


def _text(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""


def _raw_text(value: object) -> str:
    return value if isinstance(value, str) else ""


def _list(value: object) -> list:
    return value if isinstance(value, list) else []


def _project_rows(rows: object) -> list:
    if isinstance(rows, dict) and "uuid" in rows:
        return [rows]
    if not isinstance(rows, list):
        raise ValueError("projects: expected a list of Projects")
    return rows


def project_names(rows: object) -> dict[str, str]:
    names = {}
    for row in _project_rows(rows):
        if (
            isinstance(row, dict)
            and isinstance(uid := row.get("uuid"), str)
            and (name := clean(_text(row.get("name"))))
        ):
            names[uid] = name
    return names


def conversation_project(row: object) -> str:
    if not isinstance(row, dict):
        return ""
    project = row.get("project")
    explicit_id = _text(row.get("project_uuid")) or _text(row.get("project_id"))
    return explicit_id or _text(project.get("uuid") if isinstance(project, dict) else project)


def _timestamp(value: object, timezone: ZoneInfo, field: str) -> datetime:
    try:
        at = datetime.fromisoformat(_text(value))
    except ValueError as error:
        raise ValueError(f"invalid {field} timestamp") from error
    return (at if at.tzinfo is not None else at.replace(tzinfo=UTC)).astimezone(timezone)


def _path_parts(name: str) -> list[str]:
    parts = name.split("/")
    if any(part.casefold() in {"", ".", "..", ".git"} or not part.isprintable() for part in parts):
        raise ValueError("unsafe file path")
    return [_escaped_path(part) for part in parts]


def project_folder(name: str) -> str:
    # A name is a label, even if it contains a slash. Keep it in one path component.
    if name.casefold() in {"", ".", "..", ".git"} or not name.isprintable():
        raise ValueError("unsafe or missing Project name")
    return _escaped_path(name).replace("/", "%2F")


# Knowledge exports may include extracted prose from uploaded PDFs and office files as well as Markdown.
DATA_CODE_SUFFIXES = {".csv", ".tsv", ".json", ".jsonl", ".py", ".js", ".ts", ".jsx", ".tsx", ".sql"}


def read_projects(
    rows: object, timezone: ZoneInfo, folders: dict[str, str] | None = None
) -> Iterator[ExportSource | Notice | str]:
    names = project_names(rows)
    folders = folders or {}
    occupied = {_canonical(folder) for folder in folders}
    seen: set[str] = set()
    skipped = 0
    for number, row in enumerate(_project_rows(rows), 1):
        label = f"Project {number}"
        try:
            if not isinstance(row, dict) or not isinstance(uid := row.get("uuid"), str):
                raise ValueError("missing Project uuid")
            if not IDENTIFIER.fullmatch(uid) or uid.casefold() in seen:
                raise ValueError("invalid or duplicate Project uuid")
            seen.add(uid.casefold())
            name = names.get(uid, "")
            folder = project_folder(name)
            label = f"claude/projects/{folder}"
            mapped = [existing for existing, owner in folders.items() if owner == uid]
            if len(mapped) > 1:
                raise ValueError("Project uuid is filed in multiple folders")
            if mapped:
                folder = mapped[0]
            elif _canonical(folder) in occupied:
                folder += f" ({uid})"
                label = f"claude/projects/{folder}"
                if _canonical(folder) in occupied:
                    raise ValueError("Project folder belongs to another source")
            occupied.add(_canonical(folder))
            base = Path("projects", folder)
            label = f"claude/{base}"
            files = row.get("docs", row.get("knowledge_files", row.get("files", [])))
            if not isinstance(files, list):
                raise ValueError("expected a list of knowledge files")
        except (ValueError, OverflowError) as error:
            yield f"{label}: {error}"
            continue
        if prompt := _raw_text(row.get("prompt_template")):
            try:
                created = _text(row.get("created_at")) or _text(row.get("updated_at"))
                if not created:
                    created = min(
                        (
                            _text(file.get("created_at"))
                            for file in files
                            if isinstance(file, dict) and file.get("created_at")
                        ),
                        default="",
                    )
                day = _timestamp(created, timezone, "Project created_at").date()
                yield ExportSource(
                    "projects",
                    f"{uid}/instructions",
                    day,
                    f"{name} instructions",
                    prompt,
                    project=name,
                    destination=base / "instructions.md",
                    filename="instructions.md",
                    created_at=created,
                )
            except (ValueError, OverflowError) as error:
                yield f"{label}/instructions.md: {error}"
        for file_number, file in enumerate(files, 1):
            file_label = f"{label}, knowledge file {file_number}"
            try:
                if not isinstance(file, dict):
                    raise ValueError("expected a knowledge file object")
                filename = _text(file.get("filename")) or _text(file.get("file_name")) or _text(file.get("name"))
                filename = _text(file.get("path")) or _text(file.get("file_path")) or filename
                if filename:
                    file_label = f"{label}/{filename}"
                if Path(filename).suffix.lower() in DATA_CODE_SUFFIXES:
                    skipped += 1
                    continue
                body = (
                    _raw_text(file.get("content"))
                    or _raw_text(file.get("text"))
                    or _raw_text(file.get("extracted_content"))
                )
                if not body.strip():
                    continue
                parts = _path_parts(filename)
                if not parts[-1].endswith(".md"):
                    parts[-1] += ".md"
                if len(parts) == 1 and _canonical(parts[0]) == "instructions.md":
                    parts[0] = "instructions-knowledge.md"
                destination = base.joinpath(*parts)
                file_label = f"claude/{destination}"
                created = _text(file.get("created_at"))
                day = _timestamp(created, timezone, "knowledge file created_at").date()
                yield ExportSource(
                    "projects",
                    f"{uid}/file/{filename}",
                    day,
                    f"{name}: {clean(filename)}",
                    body,
                    project=name,
                    destination=destination,
                    filename=filename,
                    created_at=created,
                )
            except (ValueError, OverflowError) as error:
                yield f"{file_label}: {error}"
    if skipped:
        yield Notice(f"projects: skipped {skipped} data or code knowledge files")


def _attachment(file: dict, *, extracted: bool) -> Attachment | None:
    name = clean(_text(file.get("file_name")) or _text(file.get("name")))
    text = _text(file.get("extracted_content")) if extracted else ""
    return Attachment(name, text) if name or text else None


def _value_text(value: object) -> str:
    return str(value) if isinstance(value, (str, int, float)) else ""


def _recipe(data: dict) -> str:
    sections = [f"### {_text(data.get('title')) or 'Recipe'}"]
    if description := _text(data.get("description")):
        sections.append(description)
    if servings := _value_text(data.get("base_servings")):
        sections.append(f"Servings: {servings}")
    ingredients = {}
    for ingredient in _list(data.get("ingredients")):
        if isinstance(ingredient, dict):
            name = _text(ingredient.get("name"))
            amount = _value_text(ingredient.get("amount"))
            unit = _text(ingredient.get("unit"))
            rendered = " ".join(part for part in (amount, unit, name) if part)
            ingredients[_value_text(ingredient.get("id"))] = rendered
    if ingredients:
        sections.append("Ingredients\n\n" + "\n".join(f"- {ingredient}" for ingredient in ingredients.values()))
    steps = []
    for step in _list(data.get("steps")):
        if not isinstance(step, dict) or not (text := _text(step.get("content"))):
            continue
        text = re.sub(r"\{([^{}]+)\}", lambda match: ingredients.get(match[1], match[0]), text)
        if title := _text(step.get("title")):
            text = f"{title}: {text}"
        timer = step.get("timer_seconds")
        if isinstance(timer, (int, float)) and timer > 0 and timer % 1 == 0:
            duration = f"{int(timer) // 60} min" if timer % 60 == 0 else f"{int(timer)} sec"
            text += f" [{duration}]"
        steps.append(text)
    if steps:
        sections.append("Steps\n\n" + "\n".join(f"{number}. {step}" for number, step in enumerate(steps, 1)))
    if text := _text(data.get("notes")):
        sections.append(f"Notes\n\n{text}")
    return "\n\n".join(sections)


def _drafted_message(data: dict) -> str:
    heading = f"Drafted message ({_text(data.get('kind'))})"
    if title := _text(data.get("summary_title")):
        heading += f": {title}"
    sections = [heading]
    for variant in _list(data.get("variants")):
        if not isinstance(variant, dict):
            continue
        if label := _text(variant.get("label")):
            sections.append(label)
        if subject := _text(variant.get("subject")):
            sections.append(f"Subject: {subject}")
        if body := _text(variant.get("body")):
            sections.append(body)
    return "\n\n".join(sections)


@dataclass
class Document:
    key: str
    title: str
    slug: str
    fileable: bool
    text: str | None = None
    failed_update: bool = False

    def update(self, old: object, new: object, *, replace_all: bool = False) -> None:
        if (
            self.text is not None
            and isinstance(old, str)
            and old
            and isinstance(new, str)
            and old in self.text
            and (replace_all or self.text.find(old) == self.text.rfind(old))
        ):
            self.text = self.text.replace(old, new, -1 if replace_all else 1)
        else:
            self.failed_update = True

    def source(self, uid: str, day: date, conversation: str, project: str) -> ExportSource | None:
        if not self.fileable or self.text is None:
            return None
        body = self.text
        if self.failed_update:
            body = "[An artifact update did not apply cleanly. The last good text is retained.]\n\n" + body
        return ExportSource(
            "documents",
            self.key,
            day,
            self.title,
            body,
            project=project,
            conversation=conversation,
            destination=Path("documents", f"{day.year:04d}", f"{day.month:02d}", uid, f"{self.slug}.md"),
        )


def _document(name: str, data: dict, uid: str, documents: dict[str, Document]) -> DocumentReference | None:
    if name in {"str_replace", "Edit"}:
        if name == "str_replace":
            identifier = _text(data.get("path"))
            old, new = data.get("old_str"), data.get("new_str")
        else:
            identifier = _text(data.get("file_path"))
            old, new = data.get("old_string"), data.get("new_string")
        if document := documents.get(f"{uid}/file:{identifier}"):
            document.update(old, new, replace_all=name == "Edit" and data.get("replace_all") is True)
        return None
    if name == "artifacts":
        command = data.get("command")
        if command not in ("create", "rewrite", "update") or not (identifier := _text(data.get("id"))):
            return None
        key = f"{uid}/artifact:{identifier}"
        title = clean(_text(data.get("title")))
        style = _text(data.get("type"))
        text = data.get("content")
        fileable = style in {"text/markdown", "text/plain"}
    else:
        command = "rewrite"
        identifier = _text(data.get("path")) or _text(data.get("file_path"))
        if not identifier:
            return None
        key = f"{uid}/file:{identifier}"
        title = clean(Path(identifier).name)
        style = Path(identifier).suffix.lower()
        fileable = style in {".md", ".txt"}
        text = data.get("file_text")
        if not isinstance(text, str):
            text = data.get("content")
    document = documents.get(key)
    if document is None:
        slug_title = (Path(title).stem if name != "artifacts" else title) or identifier
        slug = re.sub(r"[^a-z0-9]+", "-", slug_title.casefold()).strip("-")[:100].rstrip("-") or "document"
        used = {doc.slug for doc in documents.values()}
        candidate = slug
        number = 2
        while candidate in used:
            candidate = f"{slug}-{number}"
            number += 1
        document = documents[key] = Document(key, title or clean(identifier), candidate, fileable)
    if title:
        document.title = title
    if style:
        document.fileable = fileable
    if command == "update":
        document.update(data.get("old_str"), data.get("new_str"))
    elif isinstance(text, str):
        document.text = text
        document.failed_update = False
    return DocumentReference(document.title, key if document.fileable else "")


def _turn(message: object, timezone: ZoneInfo, uid: str, documents: dict[str, Document]) -> tuple[datetime, Turn]:
    if not isinstance(message, dict) or message.get("sender") not in ("human", "assistant"):
        raise ValueError("invalid message sender")
    at = _timestamp(message.get("created_at"), timezone, "message created_at")
    content: list[str | DocumentReference] = []
    has_text = False
    for block in _list(message.get("content")):
        if not isinstance(block, dict):
            continue
        if block.get("type") == "text" and (text := _text(block.get("text"))):
            content.append(text)
            has_text = True
        elif message["sender"] == "assistant" and block.get("type") == "tool_use":
            name, data = _text(block.get("name")), block.get("input")
            if not isinstance(data, dict):
                continue
            if name == "recipe_display_v0" or name.endswith("__recipe_display_v0"):
                content.append(_recipe(data))
            elif name == "SendUserMessage" and (text := _text(data.get("message"))):
                content.append(text)
                has_text = True
            elif name == "message_compose_v1":
                content.append(_drafted_message(data))
            elif name in {"artifacts", "create_file", "Write", "str_replace", "Edit"} and (
                reference := _document(name, data, uid, documents)
            ):
                content.append(reference)
    if not has_text and (text := _text(message.get("text"))):
        content.insert(0, text)
    attachments = tuple(
        attachment
        for field in ("attachments", "files")
        for file in _list(message.get(field))
        if isinstance(file, dict) and (attachment := _attachment(file, extracted=field == "attachments"))
    )
    speaker = "Owner" if message["sender"] == "human" else "Claude"
    return at, Turn(f"**{speaker}** · {at.isoformat(sep=' ')}", tuple(content), attachments)


def read_conversations(
    rows: object,
    projects: dict[str, str],
    timezone: ZoneInfo,
    *,
    since: date | None = None,
    until: date | None = None,
) -> Iterator[ExportSource | str]:
    """Render conversations in the selected window, or yield a diagnostic for a bad row."""
    if not isinstance(rows, list):
        raise ValueError("conversations: expected a list of conversations")
    seen: set[str] = set()
    for number, row in enumerate(rows, 1):
        try:
            if not isinstance(row, dict) or not isinstance(messages := row.get("chat_messages"), list):
                raise ValueError("expected a list of chat_messages")
            if not messages:
                continue
            message = messages[0]
            first = message.get("created_at") if isinstance(message, dict) else None
            day = _timestamp(first, timezone, "first message created_at").date()
            if (since is not None and day < since) or (until is not None and day > until):
                continue
            uid = row.get("uuid")
            if not isinstance(uid, str) or not IDENTIFIER.fullmatch(uid):
                raise ValueError("invalid conversation uuid")
            if uid.casefold() in seen:
                raise ValueError("duplicate conversation uuid")
            seen.add(uid.casefold())
            documents: dict[str, Document] = {}
            turns = tuple(_turn(message, timezone, uid, documents)[1] for message in messages)
            if not any(turn.body or turn.attachments for turn in turns):
                continue
            title = clean(_text(row.get("name"))) or "Untitled conversation"
            summary = _text(row.get("summary"))
            dates = [
                f"{label}: {_timestamp(row[key], timezone, key).isoformat(sep=' ')}"
                for label, key in (("Created", "created_at"), ("Updated", "updated_at"))
                if row.get(key) is not None
            ]
            project = projects.get(conversation_project(row), "")
            details = "\n".join(dates)
            body = "\n\n".join(part for part in (details, f"Exported summary:\n\n{summary}" if summary else "") if part)
            sources = tuple(
                source
                for document in documents.values()
                if (source := document.source(uid, day, title, project)) is not None
            )
            yield ExportSource("conversations", uid, day, title, body, project, turns, sources)
        except (ValueError, OverflowError) as error:
            yield f"conversation {number}: {error}"
