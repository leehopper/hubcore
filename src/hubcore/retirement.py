"""Read retired pages from git and check their source citations against the queue."""

from __future__ import annotations

import json
import re
from collections import defaultdict
from collections.abc import Iterable, Mapping
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime
from functools import lru_cache
from pathlib import Path

from hubcore import queue
from hubcore.layout import header_list, source_folders
from hubcore.settings import Settings
from hubcore.versions import body, git_bytes

PAGE_SUFFIXES = (".md", ".txt")
_SUBJECT_TRAILER = "Hub-Subject-Archive"


@dataclass(frozen=True)
class ArchivedSubject:
    uid: str
    path: str
    kind: str
    retired: tuple[str, ...]
    parent: str


def subject_archive_message(uid: str, path: str, kind: str, retired: tuple[str, ...]) -> str:
    return f"subject: {uid} archived\n\n{_SUBJECT_TRAILER}: {json.dumps((uid, path, kind, retired))}"


def archived_subjects(settings: Settings, head: str = "HEAD") -> dict[str, ArchivedSubject]:
    """Read retirements carried by subject deletions in the hub's Git history."""
    log = git_bytes(
        settings.root,
        "log",
        "--first-parent",
        f"--grep=^{_SUBJECT_TRAILER}: ",
        f"--format=%P%x09%(trailers:key={_SUBJECT_TRAILER},valueonly)",
        head,
        "--",
        *settings.layout.subjects,
    )
    if log is None:
        raise ValueError("subject archive: cannot read Git history")
    archived: dict[str, ArchivedSubject] = {}
    for line in log.decode().splitlines():
        parents, _, trailer = line.partition("\t")
        if trailer:
            uid, path, kind, retired = json.loads(trailer)
            if not file_exists(settings, path):
                archived.setdefault(uid, ArchivedSubject(uid, path, kind, tuple(retired), parents.split()[0]))
    return archived


def relative_path(value: str) -> str:
    path = Path(value)
    if not path.parts or path.is_absolute() or ".." in path.parts or any(part.startswith(".") for part in path.parts):
        return ""
    return path.as_posix()


def tree_commit(settings: Settings) -> str:
    result = git_bytes(
        settings.root, "rev-parse", "--verify", "--end-of-options", f"{settings.reader.retired_tree}^{{commit}}"
    )
    if not result:
        raise ValueError("reader.retired_tree: commit is unavailable")
    return result.decode().strip()


@lru_cache(maxsize=4)
def _tree_pages(root: Path, commit: str) -> Mapping[str, bool]:
    """Page blobs in the pinned tree, with regular files marked for stem lookup."""
    entries = git_bytes(root, "ls-tree", "-r", "-z", "--full-tree", commit)
    if entries is None:
        raise ValueError("reader.retired_tree: cannot list pages")
    pages = {}
    for entry in entries.split(b"\0"):
        metadata, _, name = entry.partition(b"\t")
        path = name.decode("utf-8", errors="surrogateescape")
        if b" blob " in metadata and path.lower().endswith(PAGE_SUFFIXES) and relative_path(path):
            pages[path] = metadata.startswith(b"100")
    return pages


def tree_pages(root: Path, commit: str) -> Iterable[str]:
    return (path for path, regular in _tree_pages(root, commit).items() if regular)


@lru_cache(maxsize=4)
def tree_stems(root: Path, commit: str) -> Mapping[str, list[str]]:
    """The immutable tree's page paths by stem. Callers still check the current files."""
    stems: dict[str, list[str]] = defaultdict(list)
    for path in tree_pages(root, commit):
        stems[Path(path).stem.casefold()].append(path)
    return stems


def page_names(path: str) -> tuple[str, ...]:
    if Path(path).suffix.lower() in PAGE_SUFFIXES:
        return (path,)
    return (path + ".md", path + ".txt")


def retired_path(settings: Settings, commit: str, name: str) -> str:
    """An exact historical address whose current file is gone."""
    pages = _tree_pages(settings.root, commit)
    for path in page_names(name):
        if path in pages and not file_exists(settings, path):
            return path
    return ""


def old_page(settings: Settings, commit: str, path: str) -> str:
    blob = git_bytes(settings.root, "cat-file", "blob", f"{commit}:{path}")
    if blob is None:
        raise ValueError(f"reader.retired_tree: cannot read {path}")
    return blob.decode("utf-8-sig")


def retired_day(settings: Settings, commit: str, path: str) -> str:
    try:
        deleted = _retired_at(settings.root, commit, path)
    except LookupError:
        return ""
    return deleted.astimezone(settings.timezone).date().isoformat()


@lru_cache(maxsize=4096)
def _retired_at(root: Path, commit: str, path: str) -> datetime:
    # The date of the cut is carried by the deletion, which follows the configured commit.
    history = git_bytes(
        root,
        "log",
        "--first-parent",
        "--reverse",
        "--no-renames",
        "--diff-filter=D",
        "--format=%cI",
        f"{commit}..HEAD",
        "--",
        path,
    )
    if not history:
        # The deletion might still be uncommitted, so leave the miss uncached.
        raise LookupError(path)
    return datetime.fromisoformat(history.decode().splitlines()[0])


def file_exists(settings: Settings, path: str) -> bool:
    try:
        return queue.source_path(settings, path).is_file()
    except (OSError, ValueError, RuntimeError):
        return False


@dataclass(frozen=True)
class Citation:
    path: str
    source: str


def _inline_paths(settings: Settings, text: str) -> list[str]:
    # Old prose cites source files inline, sometimes with spaces or parentheses in the filename.
    folders = source_folders(settings)
    prefixes = "|".join(re.escape(Path(path).as_posix()) for path in sorted(folders, key=len, reverse=True))
    path = rf"(?<![\w/:])(?:{prefixes})/(?:[^\s/,;<>]+/)*[^/\r\n;<>]+?\."
    suffix = r"(?:(?:md|txt)(?=[#\s,;)`\]|]|\.(?:\s|$)|$)|[A-Za-z0-9]+(?=[ \t]*[;)`\]|]|$))"
    return re.findall(path + suffix, body(text), re.MULTILINE | re.IGNORECASE)


def citations(settings: Settings, text: str, *, inline: bool = False) -> tuple[Citation, ...]:
    """Vault path citations and their queue addresses, after the first full-match rewrite."""
    values = header_list(text, "sources")
    if inline:
        values += tuple(_inline_paths(settings, text))
    found = {}
    for value in values:
        value = value.strip()
        if value.startswith("[[") and value.endswith("]]"):
            value = value[2:-2].split("|", 1)[0].strip()
        value = value.split("#", 1)[0]
        if re.match(r"^[\w+.-]+:", value) or ("/" not in value and not Path(value).suffix):
            continue  # external references and non-path markers
        path = relative_path(value)
        if not path:
            continue
        source = path
        for rule in settings.reader.citation_rewrites:
            if match := rule.pattern.fullmatch(path):
                source = relative_path(match.expand(rule.replacement))
                if not source:
                    raise ValueError(f"citation rewrite for {path} must produce a path inside the hub")
                break
        found[path] = Citation(path, source)
    return tuple(found[path] for path in sorted(found))


@dataclass(frozen=True)
class Issue:
    reason: str
    citation: str = ""
    source: str = ""
    detail: str = ""


def check(settings: Settings, selectors: list[str]) -> dict[str, list[Issue]]:
    """Check selected pages, from the retired commit if set, otherwise from the working tree."""
    commit = tree_commit(settings) if settings.reader.retired_tree else ""
    paths = {relative_path(selector) for selector in selectors}
    if "" in paths:
        raise ValueError("check-retirement: expected vault-relative pages or folders")
    if commit:
        pages = {path for path in tree_pages(settings.root, commit) if not paths.isdisjoint(_locations(path))}
    else:
        pages = set()
        for path in paths:
            target = queue.source_path(settings, path)
            files = target.rglob("*") if target.is_dir() else (target,)
            pages.update(
                file.relative_to(settings.root).as_posix()
                for file in files
                if relative_path(file.relative_to(settings.root).as_posix())
                and file.suffix.lower() in PAGE_SUFFIXES
                and file.is_file()
                and file.resolve().is_relative_to(settings.root)
            )

    covered = {location for page in pages for location in _locations(page)}
    failures = {path: [Issue("no_page")] for path in sorted(paths - covered)}
    with closing(queue.open_db(settings, readonly=True)) as db:
        outcomes: dict[str, tuple[str, str]] = {}
        for path, state, reason in db.execute("SELECT path, state, reason FROM source_versions ORDER BY seen_at DESC"):
            if path not in outcomes or (
                state in {"landed", "skipped"} and outcomes[path][0] not in {"landed", "skipped"}
            ):
                outcomes[path] = state, reason
    for path in sorted(pages):
        try:
            text = (
                old_page(settings, commit, path) if commit else (settings.root / path).read_text(encoding="utf-8-sig")
            )
            cited = citations(settings, text, inline=True)
        except (OSError, ValueError) as error:
            failures[path] = [Issue("unreadable_page", detail=str(error))]
            continue
        for citation in cited:
            state, reason = outcomes.get(citation.source, ("not_queued", ""))
            if state not in {"landed", "skipped"}:
                if state == "not_queued" and not file_exists(settings, citation.source):
                    reason = "source file is missing"
                failures.setdefault(path, []).append(Issue(state, citation.path, citation.source, reason))
    return failures


def _locations(path: str) -> Iterable[str]:
    yield path
    yield from (parent.as_posix() for parent in Path(path).parents)
