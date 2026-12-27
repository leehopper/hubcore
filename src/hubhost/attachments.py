"""Capture Desktop and default-board attachments for a shared document batch."""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
from collections import Counter
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from itertools import chain
from pathlib import Path
from typing import Protocol

from hubcore.documents import confined
from hubcore.publish import repository_branch
from hubcore.settings import Settings, SettingsError
from hubhost import extractor as sax
from hubhost.artifact_state import record_capture_failures
from hubhost.capture_documents import ensure_ignored, extracted, render_extract
from hubhost.capture_settings import adapter_path, adapter_table, read_capture_bin_dir, read_extraction_tools
from hubhost.extract_parts import extract_parts
from hubhost.hub_thread import one_line, read_header
from hubhost.process import clean
from hubhost.session_withholds import read_marks
from hubhost.vault_commit import FAILED, REFUSED, commit_files

RAW = "raw/attachments"
ORIGINALS = "originals/attachments"
FAILURES = "native_attachments"
DESKTOP_SOURCES = ("local", "tui", "gui", "desktop")
ATTACHED = "\n--- Attached Context ---\n"
FORMATS = frozenset({"html", "text", "csv", "pdf", "docx", "xlsx", "pptx"})
REFERENCE = re.compile(r"@file:(?:`([^`\n]+)`|([^\s`]+))")
TASK_ID = re.compile(r"t_[a-z0-9]+")
SLACK_CITE = re.compile(r"https://[\w.-]+\.slack\.com/archives/([CG][A-Z0-9]+)/p\d+")
FENCE_TOKEN = re.compile(r"UNTRUSTED_(TRANSCRIPT|NOTE)", re.IGNORECASE)


class Channel(Protocol):
    @property
    def kind(self) -> str: ...

    @property
    def party(self) -> str: ...


@dataclass(frozen=True)
class AttachmentSettings:
    runtime_home: Path
    desktop_home: Path
    desktop_profile: str
    desktop_export: tuple[str, ...]
    desktop_ref_prefix: str
    owner_user_id: str
    binary: Path
    kanban_attachments_root: Path
    ledger: Path
    ledger_family: str
    bin_dir: str | None
    raw_tree: str = RAW
    originals_tree: str = ORIGINALS
    tools: sax.ExtractionTools = field(default_factory=sax.ExtractionTools)


def _tree(settings: Settings, field: str, value: object) -> str:
    if isinstance(value, str) and value.strip() and value.isprintable():
        tree = Path(value)
        if tree.parts and not tree.is_absolute() and not any(p.startswith(".") for p in tree.parts):
            try:
                return confined(settings, value, text=False).relative_to(settings.root).as_posix()
            except ValueError:
                pass
    raise SettingsError(f"[attachments] {field}: expected a relative folder under hub.root")


def read_attachment_settings(settings: Settings) -> AttachmentSettings:
    """Resolve the Desktop exporter, default board and shared capture settings."""
    table = adapter_table(settings.extra, "attachments")
    runtime = adapter_path(table, "runtime_home", "attachments", required=True)
    home = adapter_path(table, "desktop_home", "attachments", required=True)
    ledger = adapter_path(adapter_table(settings.extra, "capture"), "ledger", "capture", required=True)
    assert runtime is not None and home is not None and ledger is not None
    profile = table.get("desktop_profile")
    if not isinstance(profile, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", profile):
        raise SettingsError("[attachments] desktop_profile: expected a Hermes profile name")
    export = table.get("desktop_export")
    if (
        not isinstance(export, list)
        or not export
        or any(not isinstance(word, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", word) for word in export)
    ):
        raise SettingsError("[attachments] desktop_export: expected Hermes CLI command words")
    prefix = table.get("desktop_ref_prefix", "")
    if not isinstance(prefix, str) or (
        prefix and (not prefix.isprintable() or prefix == ".." or Path(prefix).parts != (prefix,))
    ):
        raise SettingsError("[attachments] desktop_ref_prefix: expected one directory name")
    owner = table.get("owner_user_id", f"uid:{os.getuid()}")
    if not isinstance(owner, str) or not re.fullmatch(r"uid:[0-9]+", owner):
        raise SettingsError("[attachments] owner_user_id: expected uid:<numeric UID>")
    family = table.get("ledger_family", FAILURES)
    if not isinstance(family, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", family):
        raise SettingsError("[attachments] ledger_family: expected a name of letters, digits, _ or -")
    raw = _tree(settings, "raw_tree", table.get("raw_tree", RAW))
    originals = _tree(settings, "originals_tree", table.get("originals_tree", ORIGINALS))
    if Path(raw).is_relative_to(originals) or Path(originals).is_relative_to(raw):
        raise SettingsError("[attachments] raw_tree and originals_tree must be separate")
    return AttachmentSettings(
        runtime_home=runtime,
        desktop_home=home,
        desktop_profile=profile,
        desktop_export=tuple(export),
        desktop_ref_prefix=prefix,
        owner_user_id=owner,
        binary=adapter_path(table, "hermes_bin", "attachments") or Path("hermes"),
        kanban_attachments_root=adapter_path(table, "kanban_attachments_root", "attachments")
        or runtime / "kanban/attachments",
        ledger=ledger,
        ledger_family=family,
        bin_dir=read_capture_bin_dir(settings),
        raw_tree=raw,
        originals_tree=originals,
        tools=read_extraction_tools(settings),
    )


@dataclass(frozen=True)
class Attachment:
    route: str
    receipt: str
    path: Path
    name: str
    at: datetime
    by: str
    context: str
    scope: str = ""


@dataclass(frozen=True)
class AttachmentCapture:
    rows: list[dict]
    pending: Mapping[str, int]
    lines: list[str] = field(default_factory=list)

    def summary(self) -> str:
        return ", ".join(f"{count} {scope}" for scope, count in sorted(self.pending.items())) or "none"


@dataclass
class _Collected:
    pending: Counter[str] = field(default_factory=Counter)
    unavailable: int = 0
    outcomes: dict[str, str] = field(default_factory=dict)
    said: dict[str, str] = field(default_factory=dict)


class AttachmentCommitError(OSError):
    def __init__(self, reason: str, said: str) -> None:
        super().__init__(said or reason)
        self.reason = reason


def _allowed_file(path: Path, directory: Path) -> bool:
    return (
        not path.is_symlink()
        and not path.name.startswith(".")
        and path.name.casefold() != "_pending"
        and path.resolve().parent == directory.resolve()
        and path.is_file()
        and sax.classify_format(name=path.name) in FORMATS
    )


def _hermes_output(binary: Path, args: Sequence[str], env: dict[str, str], *, timeout: int) -> str:
    result = subprocess.run(
        [str(binary), *args],
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        encoding="utf-8",
        timeout=timeout,
        check=False,
    )
    if result.returncode:
        raise OSError("Hermes CLI failed")
    return result.stdout


def _desktop_history(config: AttachmentSettings, since: datetime) -> tuple[dict, ...]:
    args = ["-p", config.desktop_profile, *config.desktop_export, "--since", since.isoformat()]
    for source in DESKTOP_SOURCES:
        args += ["--source", source]
    try:
        output = _hermes_output(
            config.binary, args, {**os.environ, "HERMES_HOME": str(config.desktop_home)}, timeout=120
        )
        return tuple(json.loads(line) for line in output.split("\n") if line)
    except (ValueError, subprocess.SubprocessError):
        raise OSError("Hermes session export failed") from None


def _content_text(content: object) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            str(part.get("text") or "") for part in content if isinstance(part, dict) and part.get("type") == "text"
        )
    return ""


def _desktop(config: AttachmentSettings, withheld: set[tuple[str, str]]) -> Iterator[Attachment]:
    folders = ("attachments", "desktop-attachments", "composer-pastes")
    stores = {home / name for home in (config.runtime_home, config.desktop_home) for name in folders}
    files = {
        path.resolve()
        for store in stores
        if store.is_dir() and not store.is_symlink()
        for path in store.iterdir()
        if _allowed_file(path, store)
    }
    if not files:
        return
    # With no birth time, scan the full retained history so an edit cannot hide an older share.
    earliest = min(getattr(path.stat(), "st_birthtime", 0) for path in files)
    for session in _desktop_history(config, datetime.fromtimestamp(earliest, UTC)):
        if (
            session.get("parent_session_id")
            or session["source"] not in DESKTOP_SOURCES
            or session.get("user_id") != config.owner_user_id
        ):
            continue
        session_id, title = session["id"], session.get("title") or ""
        if any(session_id == marked for marked, _ in withheld):
            title = ""  # The title may repeat a withheld turn's words.
        for message in session["messages"]:
            if message["role"] != "user" or message.get("display_kind") or message.get("platform_message_id") is None:
                continue
            if (session_id, message["uid"]) in withheld:
                continue
            words = _content_text(message.get("content")).partition(ATTACHED)[0]
            context = f"Desktop conversation {session_id} ({title}). {REFERENCE.sub('', words)}"
            for path in _desktop_refs(words, files, config):
                yield Attachment(
                    "desktop",
                    f"{session_id}:{message['uid']}:{path.name}",
                    path,
                    path.name,
                    datetime.fromtimestamp(float(message["timestamp"]), UTC),
                    "owner",
                    context,
                )


def _desktop_refs(words: str, files: set[Path], config: AttachmentSettings) -> Iterator[Path]:
    found: set[Path] = set()
    for match in REFERENCE.finditer(words):
        ref = Path(match[1] or match[2])
        if ".." in ref.parts:
            continue
        if ref.parts[:1] == (config.desktop_ref_prefix,):
            ref = Path(*ref.parts[1:])
        candidates = {ref} if ref.is_absolute() else {config.desktop_home / ref, config.runtime_home / ref}
        resolved = {path.resolve() for path in candidates if not path.is_symlink()} & files
        if len(resolved) == 1:
            found.update(resolved)
        elif len(resolved) == 2 and ref.parts[0] == "composer-pastes":
            # Desktop can stage the same paste in both homes under its generated filename.
            named, shared = sorted(resolved)
            if named.read_bytes() == shared.read_bytes():
                found.add(named)
    yield from sorted(found)


def _scope_for_name(name: str, scopes: Sequence[str]) -> str:
    wanted = re.findall(r"[a-z0-9]+", name.casefold())
    best = ""
    for scope in scopes:
        tokens = re.findall(r"[a-z0-9]+", scope.casefold())
        if tokens and wanted[: len(tokens)] == tokens and len(scope) > len(best):
            best = scope
    return best


def _card_scope(project: str, body: str, scopes: Sequence[str], channels: Mapping[str, Channel]) -> str:
    if scope := _scope_for_name(project, scopes):
        return scope
    cited = {
        scope
        for cid in SLACK_CITE.findall(body)
        if (channel := channels.get(cid)) is not None
        and channel.kind == "channel"
        and (scope := _scope_for_name(channel.party, scopes))
    }
    return next(iter(cited)) if len(cited) == 1 else ""


def _kanban_json(config: AttachmentSettings, *args: str):
    env = {
        **os.environ,
        "HERMES_HOME": str(config.runtime_home),
        "HERMES_KANBAN_HOME": str(config.runtime_home),
        "HERMES_KANBAN_ATTACHMENTS_ROOT": str(config.kanban_attachments_root),
    }
    env.pop("HERMES_KANBAN_DB", None)
    try:
        return json.loads(
            _hermes_output(config.binary, ("kanban", "--board", "default", *args, "--json"), env, timeout=45)
        )
    except (OSError, ValueError, subprocess.SubprocessError):
        raise ValueError("Hermes Kanban read failed") from None


def _cards(
    config: AttachmentSettings, scopes: Sequence[str], channels: Mapping[str, Channel], problems: list[str]
) -> Iterator[Attachment]:
    root = config.kanban_attachments_root
    if not root.is_dir():
        return
    for directory in sorted(root.iterdir()):
        if not TASK_ID.fullmatch(directory.name) or not directory.is_dir() or directory.is_symlink():
            continue
        task_id = directory.name
        try:
            rows = _kanban_json(config, "attachments", task_id)
            if not rows:
                continue
            task = _kanban_json(config, "show", task_id)["task"]
        except ValueError as error:
            problems.append(f"Kanban card {task_id}: {error}")
            continue
        project = str(task.get("tenant") or "unassigned")
        body = str(task.get("body") or "")
        scope = _card_scope(project, body, scopes, channels)
        context = f"Kanban card {task_id} ({task['title']}, project {project}). {body}"
        for row in rows:
            path = Path(row["stored_path"])
            if not _allowed_file(path, directory):
                continue
            yield Attachment(
                "kanban",
                f"{task_id}:{row['id']}",
                path,
                str(row["filename"]),
                datetime.fromtimestamp(row["created_at"], UTC),
                str(row.get("uploaded_by") or "unknown"),
                context,
                scope,
            )


def _row(vault: Path, path: Path, header: Mapping[str, object]) -> dict:
    relative = path.relative_to(vault).as_posix()
    return {
        "token": header["token"],
        "sha": header["content_sha"],
        "shared_at": header["shared_at"],
        "place": relative,
        "by": header["by"],
        "words": header["context"],
        "title": header["name"],
        "label": header["name"],
        "original": header["object"],
        "extract": relative,
        "scope": header.get("scope") or "",
    }


def _rows(vault: Path, raw_tree: str) -> list[dict]:
    rows = []
    for path in sorted((vault / raw_tree).glob("*/*.extract.md")):
        if path.is_symlink() or path.parent.is_symlink() or not path.resolve().is_relative_to(vault.resolve()):
            continue
        header = read_header(path)
        if int(str(header.get("part") or 1)) == 1:
            rows.append(_row(vault, path, header))
    return rows


def _collect(
    vault: Path, lock: Path, config: AttachmentSettings, uploads: Iterable[Attachment], *, dry_run: bool
) -> _Collected:
    result = _Collected()
    for upload in uploads:
        receipt = hashlib.sha256(upload.receipt.encode()).hexdigest()[:20]
        key = f"{upload.route}:{receipt}"
        try:
            added, extractor = _land(vault, lock, config, upload, receipt, dry_run=dry_run)
        except AttachmentCommitError as error:
            result.outcomes[key], result.said[key] = error.reason, str(error)
            continue
        except (OSError, ValueError) as error:
            # Fail closed for this attachment while preserving the rest of the batch.
            result.outcomes[key], result.said[key] = FAILED, " ".join(str(error).split())[-200:]
            continue
        result.outcomes[key] = ""
        result.unavailable += extractor == "unavailable"
        if added and dry_run:
            result.pending[upload.scope or "without a scope"] += 1
    return result


def capture_attachments(
    settings: Settings,
    config: AttachmentSettings,
    channels: Mapping[str, Channel],
    *,
    dry_run: bool,
) -> AttachmentCapture:
    """Capture Desktop then Kanban, returning every held first-part row for a single offer and bind."""
    vault, lock = settings.root, settings.state / "publish.lock"
    if not dry_run and repository_branch(settings) != settings.branch:
        raise ValueError("hub.branch: repository is not ready")
    scopes = tuple(scope for scope in settings.scopes if scope != "shared")
    lines: list[str] = []
    withheld = {(mark.session_id, mark.uid) for mark in read_marks(settings.state, source="desktop")}
    uploads = chain(_desktop(config, withheld), _cards(config, scopes, channels, lines))
    try:
        collected = _collect(vault, lock, config, uploads, dry_run=dry_run)
    except (AttributeError, KeyError, OSError, OverflowError, TypeError, ValueError) as error:
        # Export and board errors can contain session or card text.
        return AttachmentCapture(
            _rows(vault, config.raw_tree),
            {},
            [*lines, f"Desktop or Kanban attachment capture failed ({type(error).__name__})"],
        )
    rows = _rows(vault, config.raw_tree)
    if collected.unavailable:
        lines.append(
            f"text extraction unavailable for {collected.unavailable} Desktop or board "
            "attachments; originals kept and extraction stays due"
        )
    failed = {key: reason for key, reason in collected.outcomes.items() if reason}
    if not dry_run:
        new = record_capture_failures(
            config.ledger, config.ledger_family, failed, collected.outcomes.keys() - failed.keys()
        )
        failed = {key: reason for key, reason in failed.items() if reason != REFUSED or key in new}
    for key, reason in failed.items():
        detail = one_line(collected.said.get(key, "")) or reason
        lines.append(f"attachment {key} stays due ({detail})")
    return AttachmentCapture(rows, collected.pending, lines)


def _land(
    vault: Path, lock: Path, config: AttachmentSettings, upload: Attachment, receipt: str, *, dry_run: bool
) -> tuple[bool, str]:
    with upload.path.open("rb") as stream:
        sha = hashlib.file_digest(stream, "sha256").hexdigest()
    stem = f"{upload.route}/{receipt}-{sha}"
    relative = f"{config.raw_tree}/{stem}.extract.md"
    original = f"{config.originals_tree}/{stem}{upload.path.suffix.lower()}"
    fields = {
        "token": f"{upload.route}:{receipt}-{sha[:16]}",
        "content_sha": sha,
        "shared_at": upload.at.isoformat(),
        "by": "".join(upload.by.split()) or "unknown",
        "name": clean(upload.name),
        "context": clean(upload.context)[:600],
        "scope": upload.scope,
        "object": original,
    }
    saved, kept = vault / relative, vault / original
    if any(path.is_symlink() or not path.resolve().is_relative_to(vault.resolve()) for path in (saved, kept)):
        raise OSError("capture needs confined regular files")
    if saved.is_file() and kept.is_file():
        header = read_header(saved)
        if (extractor := str(header.get("extractor") or "")) and extractor != "unavailable":
            if all(header.get(key) == value for key, value in fields.items()):
                return False, extractor
            if not dry_run:
                files = extract_parts(
                    relative,
                    {**fields, "extractor": extractor},
                    _saved_text(vault, saved),
                    render_extract,
                )
                _commit(vault, lock, upload, receipt, files, bin_dir=config.bin_dir)
            return True, extractor
    got = extracted(
        upload.path,
        upload.path.suffix.lstrip("."),
        sax.extract(upload.path, name=upload.name, tools=config.tools),
    )
    files = extract_parts(
        relative,
        {**fields, "extractor": got.extractor},
        FENCE_TOKEN.sub(lambda match: "UNTRUSTED\N{MULTIPLICATION SIGN}" + match[1], got.text),
        render_extract,
    )
    if dry_run:
        return True, got.extractor
    if problem := ensure_ignored(vault, lock, bin_dir=config.bin_dir, originals=config.originals_tree):
        raise OSError(problem)
    _commit(vault, lock, upload, receipt, files, originals=[(original, got.original)], bin_dir=config.bin_dir)
    return True, got.extractor


def _saved_text(vault: Path, first: Path) -> str:
    parts = []
    path = first
    while True:
        parts.append(path.read_text(encoding="utf-8").partition("\n---\n\n")[2])
        following = read_header(path).get("next_part")
        if not following:
            return "".join(parts)
        next_path = vault / following
        if (
            next_path.parent != first.parent
            or next_path.is_symlink()
            or not next_path.name.startswith(first.name.removesuffix(".extract.md") + ".part-")
            or next_path.name <= path.name
        ):
            raise ValueError("invalid attachment extract continuation")
        path = next_path


def _commit(
    vault: Path,
    lock: Path,
    upload: Attachment,
    receipt: str,
    files: list[tuple[str, bytes]],
    *,
    bin_dir: str | None,
    originals: Sequence[tuple[str, bytes | Path]] = (),
) -> None:
    result = commit_files(
        vault,
        files,
        f"attachment-raw: {upload.route}:{receipt}",
        lock,
        originals=originals,
        bin_dir=bin_dir,
    )
    if not result.ok:
        raise AttachmentCommitError(result.reason, result.said)
