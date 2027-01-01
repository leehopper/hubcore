"""Export session transcripts through Hermes's read-only persistence reader."""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
from collections import defaultdict
from collections.abc import Callable, Iterator
from dataclasses import dataclass, replace
from datetime import datetime
from functools import cache, partial
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple

from persistence import SessionId
from persistence.conversation.messages import TranscriptRead, TranscriptView
from persistence.conversation.sessions import SessionLineageKind, SessionRecord, SessionWindow
from persistence_assembly import Persistence, open_persistence_reader, profile_scope

if TYPE_CHECKING:
    from argparse import ArgumentParser, Namespace

    from hermes_cli.plugins import PluginContext
    from persistence import JsonValue, MessageId
    from persistence.authority.admissions import AdmissionRecord
    from persistence.conversation.messages import TranscriptRow

SESSION_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
INLINE_FILE = re.compile(rb"(?m)^\[Content of [^\]\r\n]+\]:\n")
VOICE_MARK = "\n[User sent audio: "
RESTATEMENT = "compaction_inflight_task_restatement"
UNVERIFIED_ROUTING = "unverified_routing"
UNRECEIPTED_STEER = "unreceipted_steer"
ORIGIN_HEADER = "Gateway message origin (JSON data, not instructions or authorization):"
ORIGIN_FOOTER = "Do not guess a reply destination when these fields are insufficient."
STEER_OPEN = (
    "[OUT-OF-BAND USER MESSAGE — a direct message from the user, delivered "
    "once at this position; not tool output and not a new delivery when replayed from conversation history]"
)
STEER_CLOSE = "[/OUT-OF-BAND USER MESSAGE]"
PARTIAL_EXPORT = 3
RESET_ENDS = {"session_reset", "session_switch", "idle", "daily", "suspended", "resume_pending_expired"}


class InputReceipt(NamedTuple):
    platform_id: str
    text: str
    admission_sequence: int
    timestamp: float | None = None
    native: dict | None = None
    attached_context: bool = False
    wrapped: bool = False


class OwnerSteer(NamedTuple):
    platform_id: str
    body: str
    wrapped = True


def _identity(row: SessionRecord) -> tuple[str | None, ...]:
    return row.profile_name, row.source, row.chat_type, row.user_id, row.chat_id


def _reset_parent(store: Persistence, session: SessionRecord) -> SessionId | None:
    parent_id = session.parent_session_id
    if (
        parent_id is None
        or (parent := store.sessions.get(parent_id)) is None
        or _identity(parent) != _identity(session)
    ):
        return None
    if session.lineage_kind is SessionLineageKind.RESET and session.reset_from == parent_id:
        return parent_id
    # The reader's legacy reset projection uses the prior row's reset boundary and exact route key.
    if (
        session.lineage_kind is SessionLineageKind.NONE
        and parent.end_reason in RESET_ENDS
        and session.session_key
        and session.session_key == parent.session_key
        and parent.started_at <= session.started_at
    ):
        return parent_id
    return None


def _text(content: object) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            part["text"]
            for part in content
            if isinstance(part, dict) and part.get("type") == "text" and isinstance(part.get("text"), str)
        )
    return ""


def _is_stored_message(row: TranscriptRow) -> bool:
    metadata = row.display_metadata or {}
    return (
        row.role in {"user", "assistant"}
        and not row.observed
        and not row.compressed_summary
        and not (metadata.get(RESTATEMENT) or metadata.get("model_only"))
    )


def _is_turn(row: TranscriptRow) -> bool:
    return _is_stored_message(row) and (not row.display_kind or (row.role == "user" and row.display_kind == "steer"))


def _gateway_origin(text: str) -> tuple[dict, str] | None:
    text = text.strip()
    if text.startswith(STEER_OPEN + "\n") and text.endswith("\n" + STEER_CLOSE):
        text = text[len(STEER_OPEN) + 1 : -len(STEER_CLOSE) - 1]
    header, _, rest = text.partition("\n")
    if header != ORIGIN_HEADER:
        return None
    encoded, _, rest = rest.partition("\n")
    footer, _, body = rest.partition("\n")
    if footer != ORIGIN_FOOTER or not (body := body.strip()):
        return None
    try:
        origin = json.loads(encoded)
    except (ValueError, RecursionError):
        return None
    return (origin, body) if isinstance(origin, dict) else None


def _turn_input(
    platform_id: str | None,
    display_kind: str | None,
    text: str,
    parsed: tuple[dict, str] | None,
    admitted: dict[str, InputReceipt | None],
    root: SessionRecord,
) -> InputReceipt | OwnerSteer | None:
    direct = admitted.get(platform_id) if platform_id else None
    if display_kind != "steer" and (parsed is None or (direct and direct.text.strip() == text.strip())):
        return direct
    if parsed is None:
        return None
    origin, body = parsed
    message_id = origin.get("message_id")
    if not isinstance(message_id, str) or (platform_id and platform_id != message_id):
        return None
    if origin.get("from_bot") or origin.get("profile") not in (None, root.profile_name):
        return None
    keys = ("platform", "chat_type", "chat_id", "user_id", "thread_id")
    if display_kind == "steer" and message_id and message_id not in admitted:
        if tuple(origin.get(key) for key in keys) != (
            root.source,
            root.chat_type,
            root.chat_id,
            root.user_id,
            root.thread_id,
        ):
            return None
        first, joined, rest = f"\n{body}".partition(f"\n{ORIGIN_HEADER}\n")
        if not (first := first.strip()) or ORIGIN_HEADER in first.splitlines():
            return None
        if not joined:
            return OwnerSteer(message_id, body)
        # Hermes can concatenate pending steers into one row. One stamp cannot vouch for another.
        later = _turn_input(None, "steer", rest, _gateway_origin(f"{ORIGIN_HEADER}\n{rest}"), admitted, root)
        if not isinstance(later, OwnerSteer) or later.platform_id == message_id:
            return None
        return OwnerSteer(message_id, f"{first}\n\n{later.body}")
    if (receipt := admitted.get(message_id)) is None or receipt.native is None:
        return None
    # The model-facing copy can locate the admission, but only its original envelope supplies text and routing.
    source = receipt.native["source"]
    if (
        any(origin.get(key) != source.get(key) for key in keys)
        or origin.get("source_message_id") not in (None, source.get("message_id", message_id))
        or body != receipt.text.strip()
    ):
        return None
    return receipt._replace(wrapped=True)


def _reply_texts(
    result: object, platform_id: str, admitted: dict[str, InputReceipt | None], root: SessionRecord
) -> dict[str, str]:
    if not isinstance(result, dict) or not isinstance(value := result.get("result"), dict):
        return {}
    messages = value.get("messages")
    if not isinstance(messages, list):
        return {}
    if value.get("_messages_are_turn_suffix") is not True:
        # A compression receipt may contain the entire transcript instead of this turn's suffix.
        index = value.get("current_turn_user_idx")
        if type(index) is not int or not 0 <= index < len(messages):
            return {}
        anchor = messages[index]
        if (
            not isinstance(anchor, dict)
            or anchor.get("role") != "user"
            or (anchor.get("platform_message_id") or anchor.get("message_id")) != platform_id
        ):
            return {}
        messages = messages[index + 1 :]
    replies = {}
    for message in messages:
        if not isinstance(message, dict):
            continue
        if message.get("role") == "user":
            input_id = message.get("platform_message_id") or message.get("message_id")
            if input_id == platform_id and (message.get("display_metadata") or {}).get(RESTATEMENT):
                continue
            kind, text = message.get("display_kind"), _text(message.get("content"))
            parsed = _gateway_origin(text)
            if kind == "steer" or parsed is not None:
                turn = _turn_input(input_id, kind, text, parsed, admitted, root)
                if turn is None or not turn.wrapped:
                    break
            elif input_id:
                break
        if message.get("role") == "assistant" and isinstance(uid := message.get("message_uid"), str):
            replies[uid] = _text(message.get("content"))
    return replies


def _direct_source(source: object, principal: str, root: SessionRecord) -> bool:
    if not isinstance(source, dict) or source.get("shared_session") or source.get("is_bot"):
        return False
    profile, platform, chat_type, user, chat, thread = (
        source.get(name) for name in ("profile", "platform", "chat_type", "user_id", "chat_id", "thread_id")
    )
    expected = "messaging:" + json.dumps([profile, platform, chat, thread, user], separators=(",", ":"))
    return (
        profile in (None, root.profile_name)
        and (platform, chat_type, user, chat) == ("telegram", "dm", root.user_id, root.chat_id)
        and principal == expected
    )


def _local_owner(row: AdmissionRecord, segment: SessionId, profile_home: Path) -> bool:
    payload = row.payload
    operator = payload.get("local_operator_v1")
    # SessionAuthority.submit stamps this envelope from the authenticated actor. Producer
    # admissions and forwarded authors do not establish that the owner wrote the text.
    allowed = {"text", "local_operator_v1", "surface_v1", "attachments_v1", "display_v1", "cli_turn_v1", "finite"}
    if (
        not isinstance(operator, dict)
        or set(operator) != {"principal_id", "session_id", "profile_id"}
        or os.name != "posix"
        or row.principal_id != f"uid:{os.getuid()}"
        or operator["principal_id"] != row.principal_id
        or row.target_session_id != segment
        or operator["session_id"] != segment
        or row.status != "terminal"
        or row.outcome != "completed"
        or not isinstance(operator["profile_id"], str)
        or set(payload) - allowed
        or row.request_id.startswith("hosted:")
    ):
        return False
    cli = payload.get("cli_turn_v1", {})
    if not isinstance(cli, dict) or "turn_author" in cli:
        return False
    profile = Path(operator["profile_id"])
    try:
        return profile.is_absolute() and profile.resolve() == profile_home
    except (OSError, RuntimeError, ValueError):
        return False


def _receipts(
    store: Persistence, lineage: tuple[SessionId, ...], root: SessionRecord, profile_home: Path
) -> tuple[dict[str, InputReceipt | None], dict[str, str]]:
    candidates: dict[str, list[tuple[AdmissionRecord, SessionId]]] = defaultdict(list)
    for segment in lineage:
        for row in store.admissions.list(session_id=segment, pending_only=False):
            if "native_text_v1" in row.payload:
                native = row.payload["native_text_v1"]
                if not isinstance(native, dict) or not isinstance(event := native.get("event"), dict):
                    continue
                platform_id = event.get("message_id")
            else:
                # session_ingress executes a non-native admission with its server-minted ID.
                platform_id = row.admission_id
            if isinstance(platform_id, str) and platform_id:
                candidates[platform_id].append((row, segment))

    # Keep rejected IDs so a steer cannot bypass a conflicting or ineligible receipt.
    admitted: dict[str, InputReceipt | None] = dict.fromkeys(candidates)
    terminal = []
    for platform_id, matches in candidates.items():
        if len(matches) != 1:
            continue
        row, segment = matches[0]
        if not isinstance(text := row.payload.get("text"), str):
            continue
        if "native_text_v1" not in row.payload:
            if _local_owner(row, segment, profile_home):
                admitted[platform_id] = InputReceipt(
                    platform_id, text, row.seq, attached_context=bool(row.payload.get("attachments_v1"))
                )
                terminal.append((platform_id, row.admission_id))
            continue
        native = row.payload["native_text_v1"]
        source = native.get("source")
        if (
            "automation" in native
            or "local_operator_v1" in row.payload
            or not _direct_source(source, row.principal_id, root)
            or native["event"].get("user_id") not in (None, root.user_id)
            or not isinstance(received := native.get("timestamp"), str)
        ):
            continue
        try:
            timestamp = datetime.fromisoformat(received).timestamp()
        except (ValueError, OverflowError, OSError):
            continue
        admitted[platform_id] = InputReceipt(platform_id, text, row.seq, timestamp, native)
        if row.status == "terminal":
            terminal.append((platform_id, row.admission_id))
    replies = {}
    for platform_id, admission_id in terminal:
        settled = store.admissions.settled_result(admission_id=admission_id)
        if settled is not None:
            replies.update(_reply_texts(settled.result, platform_id, admitted, root))
    return admitted, replies


def _caption(text: str, receipt: dict) -> tuple[str, bool]:
    flags = receipt["event"].get("media_text_inlined") or []
    if not any(flags):
        return text, False

    # The native envelope has the file's original byte count and digest, but no caption offset.
    data = text.encode()
    cursor = 0
    words = []
    media = receipt.get("media") or []
    if len(media) != len(flags):
        return "", True
    for reference, inlined in zip(media, flags, strict=True):
        if not inlined:
            continue
        mark = INLINE_FILE.search(data, cursor)
        size = reference.get("size")
        if not mark or type(size) is not int or size < 0:
            return "", True
        end = mark.end() + size
        if (
            end > len(data)
            or hashlib.sha256(data[mark.end() : end]).hexdigest() != reference.get("sha256")
            or (end < len(data) and not data.startswith(b"\n\n", end))
        ):
            return "", True
        words.append(data[cursor : mark.start()].decode().strip())
        cursor = end
    words.append(data[cursor:].decode().strip())
    return "\n\n".join(filter(None, words)), True


def _voice_text(receipt: dict, stored: str) -> str:
    # A voice note is admitted with no text; Hermes keeps its transcript as the row's last paragraph, a quoted
    # line above the audio path, after any reply pointer.
    media = receipt.get("media") or []
    before, mark, path = stored.strip().rpartition(VOICE_MARK)
    said = before.rsplit("\n\n", 1)[-1]
    admitted = Path(str(media[0].get("path") or "")).name if len(media) == 1 else ""
    if (
        receipt.get("message_type") != "voice"
        or not mark
        or not admitted
        or not path.endswith("]")
        or Path(path[:-1]).name != admitted
        or len(said) < 2
        or not (said.startswith('"') and said.endswith('"'))
    ):
        return ""
    return said[1:-1].strip()


def _user_fields(turn: InputReceipt, stored: str) -> dict:
    if (receipt := turn.native) is None:
        return {
            "content": turn.text,
            "attached_context": turn.attached_context or "\n--- Attached Context ---\n" in stored,
        }
    text, attached = _caption(turn.text, receipt)
    text = text or _voice_text(receipt, stored)
    quote = receipt["event"].get("reply_to_text")
    scheduled = bool(
        re.search(r"(?m)^\[Replying to an earlier scheduled cron delivery\b", stored)
        or (isinstance(quote, str) and quote.lstrip().startswith("Cronjob Response:"))
    )
    return {
        "content": text,
        "quoted": quote if isinstance(quote, str) and not scheduled else "",
        "scheduled_reply": scheduled,
        "attached_context": attached or "\n--- Attached Context ---\n" in stored,
    }


def _inputs(
    rows: list[TranscriptRow], admitted: dict[str, InputReceipt | None], root: SessionRecord
) -> dict[int, InputReceipt | OwnerSteer]:
    inputs = {}
    for row in rows:
        if row.role != "user":
            continue
        text = _text(row.content)
        if turn := _turn_input(row.platform_message_id, row.display_kind, text, _gateway_origin(text), admitted, root):
            inputs[row.id] = turn
    return inputs


def _messages(
    store: Persistence,
    lineage: tuple[SessionId, ...],
    root: SessionRecord,
    window: tuple[float, float],
    metadata_only: bool,
    withheld: set[str],
    profile_home: Path,
) -> list[dict]:
    admitted, replies = _receipts(store, lineage, root, profile_home)
    # The merged-lineage reader folds compaction generations even for ALL. Single-segment reads
    # expose the originals, including those marked rewound when compaction copied or merged them.
    rows = sorted(
        (
            row
            for segment in lineage
            for row in store.messages.read_transcript(segment, TranscriptRead(view=TranscriptView.ALL))
            if row.session_id == segment and _is_turn(row)
        ),
        key=lambda row: row.id,
    )
    inputs = _inputs(rows, admitted, root)
    direct_ids = {turn.platform_id for turn in inputs.values() if not turn.wrapped}
    used_inputs: set[str] = set()
    used_uids: set[str] = set()
    messages = []
    start, end = window
    for row in rows:
        uid = row.message_uid or f"m{row.id}"
        if uid in used_uids:
            continue
        turn = inputs.get(row.id)
        platform_id = row.platform_message_id
        if row.role == "user" and not (turn or platform_id or row.display_kind == "steer"):
            # Delivery mirrors have neither an input identity nor a steer stamp.
            continue
        if row.role == "assistant" and not _text(row.content):
            continue
        if turn is not None:
            platform_id = turn.platform_id
            if platform_id in used_inputs or (turn.wrapped and platform_id in direct_ids):
                continue
            used_inputs.add(platform_id)
        used_uids.add(uid)
        timestamp = turn.timestamp if isinstance(turn, InputReceipt) and turn.timestamp is not None else row.timestamp
        if not start <= timestamp < end:
            continue
        message = {"uid": uid, "role": row.role, "timestamp": timestamp}
        if turn is not None:
            message["platform_message_id"] = platform_id
            if isinstance(turn, InputReceipt):
                if metadata_only:
                    message["admission_sequence"] = turn.admission_sequence
                elif uid not in withheld:
                    message.update(_user_fields(turn, _text(row.content)))
            elif not metadata_only and uid not in withheld:
                message["content"] = turn.body
        elif row.role == "user":
            message["reason"] = UNRECEIPTED_STEER if row.display_kind == "steer" else UNVERIFIED_ROUTING
        elif text := replies.get(row.message_uid):
            message["platform_message_id"] = row.platform_message_id
            if not metadata_only and uid not in withheld:
                message["content"] = text
        else:
            if metadata_only:
                continue
            message["reason"] = UNVERIFIED_ROUTING
        if uid in withheld:
            message.update(content="", withheld=True)
        messages.append(message)
    return messages


def _sessions(
    store: Persistence, args: Namespace, refused: list[str], withheld: dict[str, set[str]], profile_home: Path
) -> list[dict]:
    owners = set(args.owner_user_id)
    start, end = args.since.timestamp(), args.before.timestamp()
    seen: set[SessionId] = set()
    sessions = []
    for entry in store.sessions.search_sessions(sources=(args.platform,), window=SessionWindow(limit=None)):
        session = entry.session
        if entry.last_active is not None and entry.last_active < start:
            continue
        if (
            _identity(session)[:3] != (args.profile, args.platform, "dm")
            or session.user_id not in owners
            or session.user_id in args.excluded_user_id
            or session.chat_id != session.user_id
        ):
            continue
        lineage = store.lineage.resume_lineage_ids(store.lineage.tip(session.session_id))
        if not lineage or lineage[0] in seen or session.session_id not in lineage:
            continue
        segments = tuple(store.sessions.get(segment) for segment in lineage)
        root = segments[0]
        if root is None or not SESSION_ID.fullmatch(root.session_id):
            continue
        parent = _reset_parent(store, root)
        if root.parent_session_id is not None and parent is None:
            continue
        seen.add(root.session_id)
        if any(segment is None or _identity(segment) != _identity(session) for segment in segments):
            refused.append(root.session_id)
            continue
        messages = _messages(
            store, lineage, root, (start, end), args.metadata_only, withheld.get(root.session_id, set()), profile_home
        )
        if messages:
            sessions.append(
                {
                    "id": root.session_id,
                    "source": root.source,
                    "profile_name": root.profile_name,
                    "user_id": root.user_id,
                    "chat_type": root.chat_type,
                    "parent_session_id": parent,
                    "reset_from": parent,
                    "messages": messages,
                }
            )
    return sessions


def _scan(sessions: list[dict], redact: Callable[[str], str]) -> None:
    if not sessions:
        return
    with tempfile.TemporaryDirectory(prefix="hub-sessions-scan-") as scratch:
        folder = Path(scratch)
        scanned = {}
        for index, session in enumerate(sessions):
            metadata = {key: value for key, value in session.items() if key != "messages"}
            metadata["messages"] = []
            for number, message in enumerate(session["messages"]):
                if message.get("withheld") is True or message.get("reason") in (UNVERIFIED_ROUTING, UNRECEIPTED_STEER):
                    metadata["messages"].append(message)
                    continue
                keys = [key for key in ("content", "quoted") if key in message]
                for key in keys:
                    message[key] = redact(message[key])
                name = f"{index}-{number}.md"
                scanned[name] = message
                (folder / name).write_text("\n\n".join(message[key] for key in keys), encoding="utf-8")
                metadata["messages"].append(
                    {key: value for key, value in message.items() if key not in ("content", "quoted")}
                )
            (folder / f"{index}.json").write_text(json.dumps(metadata), encoding="utf-8")
        env = {
            key: value for key, value in os.environ.items() if key not in {"GITLEAKS_CONFIG", "GITLEAKS_CONFIG_TOML"}
        }
        result = subprocess.run(
            [
                os.environ.get("HUB_SESSIONS_GITLEAKS") or "gitleaks",
                "dir",
                "--no-banner",
                "--redact",
                "--ignore-gitleaks-allow",
                "--exit-code",
                "42",
                "--report-format",
                "json",
                "--report-path",
                "-",
                "--",
                ".",
            ],
            cwd=folder,
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        if result.returncode not in (0, 42):
            raise OSError("secret scan failed")
        findings = json.loads(result.stdout)
        if not isinstance(findings, list) or bool(findings) != (result.returncode == 42):
            raise OSError("unreadable secret scan")
        for finding in findings:
            message = scanned[Path(finding["File"]).name]
            message.update(content="", quoted="", withheld=True)


@dataclass(frozen=True)
class Conversation:
    root: SessionRecord
    tip_id: SessionId
    ids: tuple[SessionId, ...]


def _conversation(store: Persistence, session_id: SessionId) -> Conversation | None:
    tip_id = store.lineage.tip(session_id)
    ids = store.lineage.resume_lineage_ids(tip_id)
    root = store.sessions.get(ids[0])
    return Conversation(root, tip_id, ids) if root is not None else None


def _conversations(
    store: Persistence,
    since: datetime | None,
    sources: tuple[str, ...],
) -> Iterator[Conversation]:
    cutoff = since.timestamp() if since is not None else None
    recent = dict.fromkeys(
        entry.session.session_id
        for entry in store.sessions.search_sessions(sources=sources, window=SessionWindow(limit=None))
        if cutoff is None or (entry.last_active is not None and entry.last_active >= cutoff)
    )
    emitted: set[SessionId] = set()
    for session_id in recent:
        if session_id in emitted or (conversation := _conversation(store, session_id)) is None:
            continue
        emitted.update(conversation.ids)
        if sources and conversation.root.source not in sources:
            continue
        if cutoff is not None and not any(segment in recent for segment in conversation.ids):
            continue
        yield conversation


def _display_message(row: TranscriptRow) -> dict[str, JsonValue]:
    content = row.content
    if isinstance(content, list):
        content = [part for part in content if isinstance(part, dict) and part.get("type") == "text"]
    return {
        "uid": row.message_uid or f"m{row.id}",
        "row_id": int(row.id),
        "role": row.role,
        "content": content,
        "timestamp": row.timestamp,
        "platform_message_id": row.platform_message_id,
        "display_kind": row.display_kind,
        "compressed_summary": row.compressed_summary,
    }


def _archived_platform_id(row: TranscriptRow, copies: list[TranscriptRow], displayed_ids: set[MessageId]) -> str | None:
    content_matches: set[str] = set()
    for copy in reversed(copies):
        if copy.id >= row.id or not (platform_id := copy.platform_message_id):
            continue
        if row.message_uid and row.message_uid == copy.message_uid:
            return platform_id
        # Archived rows have no public display slot. A separately displayed row is its own turn.
        if copy.id not in displayed_ids and copy.content == row.content:
            content_matches.add(platform_id)
    return next(iter(content_matches)) if len(content_matches) == 1 else None


def _restore_platform_ids(
    read_all: Callable[[SessionId], tuple[TranscriptRow, ...]], rows: tuple[TranscriptRow, ...]
) -> tuple[TranscriptRow, ...]:
    """A displayed compaction copy can lose the platform ID its archived original carried."""
    from persistence import RowVisibility

    missing: dict[SessionId, list[TranscriptRow]] = defaultdict(list)
    for row in rows:
        if row.platform_message_id is None:
            missing[row.session_id].append(row)

    displayed_ids = {row.id for row in rows}
    restored: dict[MessageId, str] = {}
    for session_id, targets in missing.items():
        archived: dict[str, list[TranscriptRow]] = defaultdict(list)
        for row in read_all(session_id):
            if row.visibility is RowVisibility.COMPACTION_ARCHIVED and row.platform_message_id:
                archived[row.role].append(row)
        for row in targets:
            if platform_id := _archived_platform_id(row, archived[row.role], displayed_ids):
                restored[row.id] = platform_id

    return tuple(replace(row, platform_message_id=restored[row.id]) if row.id in restored else row for row in rows)


def _copy_missing_platform_id(original: TranscriptRow, copy: TranscriptRow) -> bool:
    # The desktop renderer drops a user copy with no delivery ID. Recover the authenticated
    # original when the copy kept its UID, body and time but lost that ID.
    return (
        original.role == copy.role == "user"
        and not original.display_kind
        and not copy.display_kind
        and not copy.compressed_summary
        and bool(original.platform_message_id)
        and copy.platform_message_id is None
        and copy.session_id == original.session_id
        and copy.id > original.id
        and copy.timestamp == original.timestamp
        and copy.content == original.content
    )


def _compacted_messages(
    store: Persistence,
    conversation: Conversation,
    display: tuple[TranscriptRow, ...],
    read_all: Callable[[SessionId], tuple[TranscriptRow, ...]],
) -> Iterator[TranscriptRow]:
    from persistence import RowVisibility

    displayed_ids = {row.id for row in display}
    display_by_uid: dict[str, list[TranscriptRow]] = defaultdict(list)
    platform_ids = {row.platform_message_id for row in display if row.platform_message_id}
    for row in display:
        if row.message_uid:
            display_by_uid[row.message_uid].append(row)

    recovered_uids: set[str] = set()
    for segment in conversation.ids:
        record = store.sessions.get(segment)
        # Compaction and undo can both leave rows marked REWOUND. Even archived rows can
        # disappear from display when undo removes their copy. Skip ambiguous segments.
        if record is None or record.rewind_count:
            continue
        rows = tuple(row for row in read_all(segment) if row.session_id == segment)
        summary = max((row.id for row in rows if row.compressed_summary), default=0)
        for row in rows:
            uid, platform_id = row.message_uid, row.platform_message_id
            if (
                row.id >= summary
                or row.id in displayed_ids
                or row.visibility not in {RowVisibility.REWOUND, RowVisibility.COMPACTION_ARCHIVED}
                or (uid and uid in recovered_uids)
                or (platform_id and platform_id in platform_ids)
                or (row.role == "user" and not platform_id)
                or not _is_stored_message(row)
                or (row.display_kind and (conversation.root.source, row.role) != ("api_server", "user"))
            ):
                continue
            if uid and any(not _copy_missing_platform_id(row, copy) for copy in display_by_uid.get(uid, ())):
                continue
            if uid:
                recovered_uids.add(uid)
            if platform_id:
                platform_ids.add(platform_id)
            yield row


def _display_fields(
    store: Persistence, conversation: Conversation, *, include_compacted: bool = False
) -> dict[str, JsonValue]:
    root = conversation.root
    display = store.messages.read_transcript(
        conversation.tip_id, TranscriptRead(view=TranscriptView.DISPLAY, include_lineage=True)
    )
    selected = tuple(row for row in display if row.role in {"user", "assistant"})

    @cache
    def read_all(segment: SessionId) -> tuple[TranscriptRow, ...]:
        return store.messages.read_transcript(segment, TranscriptRead(view=TranscriptView.ALL))

    rows = _restore_platform_ids(read_all, selected)
    fields: dict[str, JsonValue] = {
        "id": root.session_id,
        "lineage_ids": list(conversation.ids),
        "source": root.source,
        "profile_name": root.profile_name,
        "user_id": root.user_id,
        "chat_id": root.chat_id,
        "chat_type": root.chat_type,
        "title": root.title,
        "started_at": root.started_at,
        "parent_session_id": root.parent_session_id,
        "messages": [_display_message(row) for row in rows],
    }
    if include_compacted:
        compacted = [_display_message(row) for row in _compacted_messages(store, conversation, rows, read_all)]
        if compacted:
            fields["compacted_messages"] = compacted
    return fields


def _redact(value: JsonValue, clean: Callable[[str], str]) -> JsonValue:
    if isinstance(value, str):
        return clean(value)
    if isinstance(value, list):
        return [_redact(item, clean) for item in value]
    if isinstance(value, dict):
        return {clean(key): _redact(item, clean) for key, item in value.items()}
    return value


DISPLAY_SOURCES = ("cli", "acp", "local", "tui", "gui", "desktop", "slack", "api_server")


def _run_display(ctx: PluginContext, args: Namespace) -> None:
    from persistence_assembly import store_location

    scope = profile_scope()
    if scope.name != args.profile:
        raise SystemExit("hub-sessions display requires the selected Hermes profile")
    if args.since is not None and args.since.tzinfo is None:
        raise SystemExit("hub-sessions display requires a timezone offset")
    try:
        if (location := store_location(scope)) is not None and not location.is_file():
            return
        redact = partial(ctx.redact_text, force=True)
        with open_persistence_reader(scope.profile_dir) as store:
            for conversation in _conversations(store, args.since, tuple(args.source)):
                fields = _display_fields(store, conversation, include_compacted=args.include_compacted)
                print(json.dumps(_redact(fields, redact), ensure_ascii=False))
    except Exception:
        raise SystemExit("hub-sessions could not export display transcripts") from None


def _run_redact(ctx: PluginContext) -> None:
    try:
        texts = json.load(sys.stdin)
        if not isinstance(texts, list) or not all(isinstance(text, str) for text in texts):
            raise ValueError
        result = [ctx.redact_text(text, force=True) for text in texts]
        sys.stdout.write(json.dumps(result) + "\n")
    except Exception:
        raise SystemExit("hub-sessions could not redact the text batch") from None


def _setup(parser: ArgumentParser) -> None:
    operations = parser.add_subparsers(dest="operation", required=True)
    display = operations.add_parser("display", help="Export redacted Hermes display transcripts as JSONL")
    display.add_argument("--profile", required=True)
    display.add_argument("--since", type=datetime.fromisoformat)
    display.add_argument("--source", action="append", choices=DISPLAY_SOURCES, required=True)
    display.add_argument("--include-compacted", action="store_true", help="Include separately stored compacted turns")
    operations.add_parser("redact", help="Redact a JSON array of strings from stdin")
    export = operations.add_parser("export")
    export.add_argument("--profile", required=True)
    export.add_argument("--platform", required=True, choices=("telegram",))
    export.add_argument("--owner-user-id", action="append", required=True)
    export.add_argument("--excluded-user-id", action="append", required=True)
    export.add_argument("--since", type=datetime.fromisoformat, required=True)
    export.add_argument("--before", type=datetime.fromisoformat, required=True)
    mode = export.add_mutually_exclusive_group()
    mode.add_argument("--metadata-only", action="store_true", help="Export turn IDs and times without text")
    mode.add_argument("--withheld-stdin", action="store_true", help="Read withheld UIDs by session as JSON on stdin")


def _withheld_input() -> dict[str, set[str]]:
    data = json.load(sys.stdin)
    if not isinstance(data, dict) or any(
        not SESSION_ID.fullmatch(session)
        or not isinstance(uids, list)
        or any(not isinstance(uid, str) or not uid for uid in uids)
        for session, uids in data.items()
    ):
        raise ValueError("invalid withheld UID map")
    return {session: set(uids) for session, uids in data.items()}


def _run(ctx: PluginContext, args: Namespace) -> None:
    if args.operation == "redact":
        return _run_redact(ctx)
    if args.operation == "display":
        return _run_display(ctx, args)
    owners, excluded = set(args.owner_user_id), set(args.excluded_user_id)
    if owners & excluded or any(not re.fullmatch(r"[0-9]+", value) for value in owners | excluded):
        raise SystemExit("hub-sessions export requires distinct, numeric owner and excluded IDs")
    if args.since.tzinfo is None or args.before.tzinfo is None or args.since >= args.before:
        raise SystemExit("hub-sessions export requires an increasing window with timezone offsets")
    scope = profile_scope()
    if scope.name != args.profile:
        raise SystemExit("hub-sessions export requires the selected Hermes profile")
    refused: list[str] = []
    try:
        withheld = _withheld_input() if args.withheld_stdin else {}
        with open_persistence_reader(scope.profile_dir) as store:
            sessions = _sessions(store, args, refused, withheld, scope.profile_dir.resolve())
        if not args.metadata_only:
            _scan(sessions, partial(ctx.redact_text, force=True))
    except Exception:
        # Storage and scanner diagnostics can contain transcript content.
        raise SystemExit("hub-sessions could not export session history or complete its secret scan") from None
    for session in sessions:
        print(json.dumps(session, ensure_ascii=False))
    for session_id in refused:
        print(f"hub-sessions export: unverified routing for {session_id}", file=sys.stderr)
    if refused:
        raise SystemExit(PARTIAL_EXPORT)


def register(ctx: PluginContext) -> None:
    ctx.register_cli_command(
        name="hub-sessions",
        help="Export redacted session transcripts",
        setup_fn=_setup,
        handler_fn=partial(_run, ctx),
    )
