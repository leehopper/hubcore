"""Stage Claude reports and file daily Claude rundowns as scoped sources."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
from collections.abc import Callable, Sequence
from contextlib import ExitStack, closing
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime
from pathlib import Path
from stat import S_ISREG
from typing import Literal
from urllib.parse import quote

from hubcore import queue, versions
from hubcore.layout import header_fields, render_header, scopes
from hubcore.publish import git, repository_branch, write_failure_detail
from hubcore.rundown_report import FAMILY, PROVENANCE, REPORTS, Report, parse_report, render_report
from hubcore.rundown_report import ReportTurn as ReportTurn
from hubcore.secret_scan import GITLEAKS_CONFIG, secret_findings
from hubcore.settings import Settings, SettingsError, calendar_day, load, rundowns_root
from hubhost.capture_settings import read_capture_bin_dir
from hubhost.process import clean, one_line
from hubhost.vault_commit import REFUSED, commit_files, held, write_file

UNMAPPED = "rundowns.unmapped"
REFUSAL_MARKER = "rundowns.refused"
MAX_BYTES = 200_000
QUIET_SECONDS = 600
FAILURES = (OSError, ValueError, sqlite3.Error, subprocess.CalledProcessError)


@dataclass(frozen=True)
class Result:
    code: Literal[
        "unsafe_path",
        "too_large",
        "invalid_utf8",
        "invalid_report",
        "unmapped",
        "unknown_scope",
        "scope_changed",
        "fault",
        "would_file",
    ]
    path: Path | None = None
    detail: str = ""


@dataclass(frozen=True)
class StageResult:
    status: Literal["written", "unchanged", "refused"]
    code: str = ""
    path: Path | None = None
    scope: str | None = None


@dataclass(frozen=True)
class Capture:
    source: queue.Source
    content: bytes
    action: Literal["commit", "restore", "queue"]
    input_path: Path
    refusal_marker: str


@dataclass(frozen=True)
class Folder:
    name: str
    scope: str
    destination: Path


@dataclass(frozen=True)
class Plan:
    captures: list[Capture]
    problems: list[Result]
    unmapped: str | None


Writer = Callable[[Settings, sqlite3.Connection, Plan], list[Result]]


def _within(path: Path, boundary: Path) -> Path | None:
    try:
        resolved = path.resolve()
    except RuntimeError:
        return None
    return resolved if resolved != boundary and resolved.is_relative_to(boundary) else None


def _day(path: Path) -> date | None:
    if path.suffix == ".md":
        try:
            return calendar_day(path.stem, "rundown date")
        except SettingsError:
            pass
    return None


def _stable_bytes(root: Path, path: Path, cutoff: float) -> bytes | Result | None:
    # Open every component beneath the checked root without following links that appeared after resolution.
    with ExitStack() as stack:
        directory = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        stack.callback(os.close, directory)
        for part in path.relative_to(root).parts[:-1]:
            directory = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory)
            stack.callback(os.close, directory)
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        with os.fdopen(fd, "rb") as stream:
            before = os.fstat(fd)
            if not S_ISREG(before.st_mode) or before.st_mtime > cutoff:
                return None
            if before.st_size > MAX_BYTES:
                return Result("too_large")
            data = stream.read(MAX_BYTES + 1)
            after = os.stat(path.name, dir_fd=directory, follow_symlinks=False)
        if (before.st_ino, before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (
            after.st_ino,
            after.st_size,
            after.st_mtime_ns,
            after.st_ctime_ns,
        ):
            return None
        return Result("too_large") if len(data) > MAX_BYTES else data


def _project(text: str, folder: str) -> str:
    fields = header_fields(text.removeprefix("\ufeff"))
    return one_line(fields.get("project", "")) or one_line(folder)


def _legacy_capture(
    settings: Settings,
    db: sqlite3.Connection,
    mapped: Folder,
    input_path: Path,
    day: date,
    raw: bytes,
    now: datetime,
) -> Capture | None:
    project = _project(raw.decode("utf-8"), mapped.name)
    source_id = f"{FAMILY}:{quote(mapped.name, safe='')}:{day}"
    provenance = (
        f"Claude wrote this summary in the {project} Project on {day} from the owner's conversations there. "
        "Quotes from this source come from Claude's secondhand account."
    )
    fields = {"title": f"{project} rundown", "source_id": source_id, "scope": mapped.scope, "date": str(day)}
    content = f"{render_header(fields)}\n> {provenance}\n\n".encode() + raw
    relative = mapped.destination / f"{day}.md"
    source = queue.Source(
        source_id, queue.content_version(content), FAMILY, relative.as_posix(), mapped.scope, now, context=provenance
    )
    return _capture(settings, db, source, input_path, content, raw)


def _capture(
    settings: Settings, db: sqlite3.Connection, source: queue.Source, input_path: Path, content: bytes, raw: bytes
) -> Capture | None:
    path = queue.source_path(settings, source.path)
    if path != settings.root / source.path:
        raise ValueError("source path resolves outside its expected location")
    current = path.is_file() and queue.file_version(path) == source.version
    if current and queue.get(db, source.source_id, source.version) is not None:
        return None
    committed = versions.git_bytes(settings.root, "show", f"HEAD:{source.path}")
    action: Literal["commit", "restore", "queue"] = "commit"
    if committed == content:
        action = "queue" if current else "restore"
    refusal_marker = f"{REFUSAL_MARKER}:{input_path}:{hashlib.sha256(raw).hexdigest()}"
    return Capture(source, content, action, input_path, refusal_marker)


def _file(
    settings: Settings,
    db: sqlite3.Connection,
    root: Path,
    resolved: Path,
    candidate: Path,
    mapped: Folder,
    day: date,
    now: datetime,
) -> Capture | Result | None:
    try:
        raw = _stable_bytes(root, resolved, now.timestamp() - QUIET_SECONDS)
        if isinstance(raw, Result):
            return Result(raw.code, candidate)
        if raw is not None:
            input_path = root / mapped.name / FAMILY / candidate.name
            return _legacy_capture(settings, db, mapped, input_path, day, raw, now)
    except UnicodeDecodeError:
        return Result("invalid_utf8", candidate)
    except FileNotFoundError:
        return None
    except FAILURES as error:
        return Result("fault", candidate, write_failure_detail(error))
    return None


def _stored_text(settings: Settings, relative: Path) -> str | None:
    tracked = git(settings, "ls-tree", "-rz", "--name-only", "HEAD", "--", relative.as_posix())
    first = next((path for path in tracked.split("\0") if path.endswith(".md")), "")
    if not first:
        return None
    content = versions.git_bytes(settings.root, "show", f"HEAD:{first}")
    if content is None:
        raise ValueError("could not read the committed rundown")
    return content.decode("utf-8")


def _stored_scope(settings: Settings, relative: Path) -> str | None:
    text = _stored_text(settings, relative)
    return None if text is None else header_fields(text).get("scope", "")


def _report_path(key: str, day: date) -> Path:
    return Path(REPORTS) / key / f"{day.isoformat()}.md"


def _destination(settings: Settings, relative: Path) -> Path:
    return Path(settings.layout.sources) / FAMILY / relative


def stage_report(settings: Settings, report: Report) -> StageResult:
    """Merge a conversation's turns into its staging file under the hub's publish lock.

    Content the vault's secret scan flags is refused here, before it is staged: a staged turn is never
    dropped by a later call, so a flagged one would block the conversation's day.
    """
    if not report.title.strip():
        return StageResult("refused", "empty_title")
    if not report.summary.strip():
        return StageResult("refused", "empty_summary")
    try:
        if any(not turn.is_on(report.day, settings.timezone) for turn in report.turns):
            return StageResult("refused", "turn_outside_day")
        root = rundowns_root(settings)
        if settings.rundowns is not None and settings.rundowns.folders:
            return StageResult("refused", "invalid_settings")  # Mapped folders and reports never share a root.
        relative = _report_path(report.key, report.day)
        path = root / relative
        # An initialized hub supplies this lock. Opening it read-only leaves refusals write-free.
        with held(settings.state / "publish.lock", readonly=True):
            if report.scope not in scopes(settings):
                return StageResult("refused", "unknown_scope")
            if _within(path, root) != path:
                return StageResult("refused", "unsafe_path")
            try:
                raw = _stable_bytes(root, path, float("inf"))
            except FileNotFoundError:
                raw = None
            earlier = ()
            if isinstance(raw, Result):
                return StageResult("refused", raw.code)
            stored = _stored_text(settings, _destination(settings, relative))
            stored_scope = header_fields(stored).get("scope", "") if stored is not None else None
            if stored_scope is not None and stored_scope != report.scope:
                return StageResult("refused", "scope_changed", scope=stored_scope)
            previous_text = stored if raw is None else raw.decode()
            if previous_text is not None:
                previous = parse_report(previous_text, settings.timezone)
                if previous is None or previous.source_id != report.source_id:
                    return StageResult("refused", "invalid_report")
                if previous.scope != report.scope:
                    return StageResult("refused", "scope_changed", scope=previous.scope)
                earlier = previous.turns
            merged = {(turn.time.astimezone(UTC), turn.text): turn for turn in earlier}
            seen = {" ".join(turn.text.split()) for turn in earlier}
            # Prefer a supplied time for new words, regardless of turn order in the call.
            seen.update(" ".join(turn.text.split()) for turn in report.turns if not turn.receipt_time)
            for turn in report.turns:
                words = " ".join(turn.text.split())
                if turn.receipt_time and words in seen:
                    continue
                merged.setdefault((turn.time.astimezone(UTC), turn.text), turn)
                seen.add(words)
            turns = tuple(merged[key] for key in sorted(merged, key=lambda key: key[0]))
            content = render_report(replace(report, turns=turns)).encode()
            if len(content) > MAX_BYTES:
                return StageResult("refused", "too_large")
            if previous_text is not None and content == previous_text.encode():
                return StageResult("unchanged", path=path)
            scanned = (_destination(settings, relative).as_posix(), content)
            config, bin_dir = settings.root / GITLEAKS_CONFIG, read_capture_bin_dir(settings)
            if secret_findings([scanned], config, bin_dir=bin_dir):
                return StageResult("refused", "secret")
            write_file(path, content)
            return StageResult("written", path=path)
    except SettingsError:
        return StageResult("refused", "invalid_settings")
    except UnicodeError:
        return StageResult("refused", "invalid_utf8")
    except (*FAILURES, OverflowError, RuntimeError):
        return StageResult("refused", "fault")


def _report_capture(
    settings: Settings, db: sqlite3.Connection, root: Path, path: Path, day: date, valid_scopes: set[str], now: datetime
) -> Capture | Result | None:
    try:
        if _within(path, root) != path:
            return Result("unsafe_path", path)
        raw = _stable_bytes(root, path, now.timestamp() - QUIET_SECONDS)
        if isinstance(raw, Result):
            return Result(raw.code, path)
        if raw is None:
            return None
        report = parse_report(raw.decode(), settings.timezone)
        if report is None or report.day != day or report.key != path.parent.name:
            return Result("invalid_report", path)
        if report.scope not in valid_scopes:
            return Result("unknown_scope", path, report.scope)
        relative = _destination(settings, path.relative_to(root))
        source = queue.Source(
            report.source_id,
            queue.content_version(raw),
            FAMILY,
            relative.as_posix(),
            report.scope,
            now,
            context=PROVENANCE,
        )
        capture = _capture(settings, db, source, path, raw, raw)
        if capture is not None:
            stored = _stored_scope(settings, relative)
            if stored is not None and stored != report.scope:
                return Result("scope_changed", path, stored)
        return capture
    except UnicodeDecodeError:
        return Result("invalid_utf8", path)
    except FileNotFoundError:
        return None
    except FAILURES as error:
        return Result("fault", path, write_failure_detail(error))


def _reports(
    settings: Settings, db: sqlite3.Connection, root: Path, valid_scopes: set[str], now: datetime
) -> list[Capture | Result]:
    folder = root / REPORTS
    if _within(folder, root) != folder:
        return [Result("unsafe_path", folder)]
    results: list[Capture | Result] = []
    if folder.is_dir():
        for key in sorted(folder.iterdir()):
            if not re.fullmatch(r"[0-9a-f]{64}", key.name):
                continue
            if _within(key, root) != key:
                results.append(Result("unsafe_path", key))
            elif key.is_dir():
                for path in sorted(key.iterdir()):
                    if (day := _day(path)) is not None:
                        result = _report_capture(settings, db, root, path, day, valid_scopes, now)
                        if result is not None:
                            results.append(result)
    return results


def _folder_plan(
    settings: Settings,
    db: sqlite3.Connection,
    root: Path,
    mapped: Path,
    scope: str | None,
    now: datetime,
) -> tuple[list[Capture], list[Result], bool]:
    captures: list[Capture] = []
    problems: list[Result] = []
    if mapped.is_symlink() and (scope is not None or mapped.is_dir()):
        return [], [Result("unsafe_path", mapped)], False
    if not mapped.is_dir():
        return [], [], False
    rundowns = mapped / FAMILY
    folder = _within(rundowns, mapped)
    if folder is None:
        return [], [Result("unsafe_path", rundowns)], False
    if not folder.is_dir():
        return [], [], False
    dated = []
    for path in sorted(folder.iterdir()):
        if (day := _day(path)) is None:
            continue
        resolved = _within(path, folder)
        if resolved is None:
            problems.append(Result("unsafe_path", path))
        elif resolved.is_file():
            dated.append((path, resolved, day))
    if scope is None:
        return [], problems, bool(dated)
    if dated:
        token = hashlib.sha256(mapped.name.encode()).hexdigest()
        relative = Path(settings.layout.sources) / FAMILY / token
        target = Folder(mapped.name, scope, relative)
        for path, resolved, day in dated:
            result = _file(settings, db, root, resolved, path, target, day, now)
            if isinstance(result, Capture):
                captures.append(result)
            elif isinstance(result, Result):
                problems.append(result)
        if captures:
            previous = _stored_scope(settings, relative)
            if previous is not None and previous != scope:
                problems.append(Result("scope_changed", mapped, previous))
                return [], problems, False
    return captures, problems, False


def _plan(
    settings: Settings,
    db: sqlite3.Connection,
    root: Path,
    folders: dict[str, str],
    valid_scopes: set[str],
    now: datetime,
) -> Plan:
    before = set(json.loads(queue.get_marker(db, UNMAPPED) or "[]"))
    current: set[str] = set()
    captures: list[Capture] = []
    problems: list[Result] = []
    for mapped in sorted(root.iterdir()):
        try:
            filed, refused, unmapped = _folder_plan(settings, db, root, mapped, folders.get(mapped.name), now)
            captures.extend(filed)
            problems.extend(refused)
            if unmapped:
                current.add(mapped.name)
        except FAILURES as error:
            problems.append(Result("fault", mapped, write_failure_detail(error)))
            if mapped.name in before:
                current.add(mapped.name)
    problems.extend(Result("unmapped", root / name) for name in sorted(current - before))
    for result in _reports(settings, db, root, valid_scopes, now) if not folders else ():
        if isinstance(result, Capture):
            captures.append(result)
        else:
            problems.append(result)
    return Plan(captures, problems, json.dumps(sorted(current)) if current != before else None)


def _write(settings: Settings, db: sqlite3.Connection, plan: Plan) -> list[Result]:
    problems = []
    for capture in plan.captures:
        source = capture.source
        path = settings.root / source.path
        try:
            if capture.action == "commit":
                committed = commit_files(
                    settings.root,
                    [(source.path, capture.content)],
                    f"{FAMILY}: capture {source.source_id}",
                    settings.state / "publish.lock",
                    bin_dir=read_capture_bin_dir(settings),
                    lock_held=True,
                )
                if not committed.ok:
                    if committed.reason != REFUSED:
                        problems.append(Result("fault", path, committed.said))
                    elif queue.get_marker(db, capture.refusal_marker) is None:
                        problems.append(Result("fault", capture.input_path, committed.said))
                        queue.set_marker(db, capture.refusal_marker, "1")
                    continue
            elif capture.action == "restore":
                git(settings, "restore", "--source=HEAD", "--worktree", "--", source.path)
            queue.enqueue(db, source, supersede_unread=True)
        except FAILURES as error:
            problems.append(Result("fault", path, write_failure_detail(error)))
    if plan.unmapped is not None:
        try:
            queue.set_marker(db, UNMAPPED, plan.unmapped)
        except sqlite3.Error as error:
            problems.append(Result("fault", detail=write_failure_detail(error)))
    return problems


def _preview(_settings: Settings, db: sqlite3.Connection, plan: Plan) -> list[Result]:
    return [
        Result("would_file", detail=f"{item.source.source_id} under scope {item.source.scope}")
        for item in plan.captures
        if item.action != "commit" or queue.get_marker(db, item.refusal_marker) is None
    ]


def file_rundowns(settings: Settings, *, dry_run: bool = False, now: datetime | None = None) -> list[Result]:
    config = settings.rundowns
    if config is None:
        return []
    writer: Writer = _preview if dry_run else _write
    try:
        root = rundowns_root(settings)
        with ExitStack() as stack:
            try:
                stack.enter_context(held(settings.state / "publish.lock", readonly=dry_run))
            except FileNotFoundError:
                if not dry_run:
                    raise
            db = stack.enter_context(closing(queue.open_db(settings, readonly=dry_run)))
            if repository_branch(settings) != settings.branch:
                raise ValueError("hub.branch: repository is not ready")
            valid_scopes = set(scopes(settings))
            for folder, scope in config.folders.items():
                if scope == "shared" or scope not in valid_scopes:
                    raise SettingsError(f"rundowns.folders.{folder}: {scope!r} is not a known scope")
            if not root.is_dir():
                return []  # The first staged report creates the folder.
            plan = _plan(settings, db, root, config.folders, valid_scopes, now or datetime.now(UTC))
            return [*plan.problems, *writer(settings, db, plan)]
    except (*FAILURES, RuntimeError) as error:
        return [Result("fault", detail=write_failure_detail(error))]


def _message(result: Result) -> str:
    match result.code:
        case "unsafe_path":
            return f"{result.path}: path leaves its folder through a symlink or aliases another folder"
        case "too_large":
            return f"{result.path}: file exceeds 200 KB"
        case "invalid_utf8":
            return f"{result.path}: file is not valid UTF-8"
        case "invalid_report":
            return f"{result.path}: invalid Claude report"
        case "unknown_scope":
            return f"{result.path}: unknown report scope {result.detail!r}"
        case "unmapped":
            assert result.path is not None
            key = json.dumps(result.path.name, ensure_ascii=False)
            return f'{result.path.name}: add {key} = "<scope>" under [rundowns.folders]'
        case "scope_changed":
            return f"{result.path}: already filed under scope {result.detail!r}; restore its folder mapping or scope"
        case "would_file":
            return f"would file {result.detail}"
        case "fault":
            return f"{result.path}: {result.detail}" if result.path is not None else result.detail


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="hub-rundowns", description="File Claude Project rundowns and reports.")
    commands = parser.add_subparsers(dest="command", required=True)
    file = commands.add_parser("file")
    file.add_argument("--settings", type=Path, default=os.environ.get("HUB_SETTINGS") or None)
    file.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    try:
        if args.settings is None:
            raise SettingsError("no settings file; pass --settings or set HUB_SETTINGS")
        results = file_rundowns(load(args.settings), dry_run=args.dry_run)
    except SettingsError as error:
        results = [Result("fault", detail=str(error))]
    for result in results:
        print(f"hub-rundowns: {clean(_message(result), collapse_spaces=False)}")
    return int(any(result.code != "would_file" for result in results))


if __name__ == "__main__":
    sys.exit(main())
