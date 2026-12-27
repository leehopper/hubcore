from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass, replace
from datetime import date
from os import pathsep
from pathlib import Path
from string import Formatter
from typing import TypeVar
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from hubcore import briefs, cron
from hubcore.briefs import Brief

T = TypeVar("T")


class SettingsError(ValueError):
    pass


@dataclass(frozen=True)
class Layout:
    sources: str
    records: str
    subjects: tuple[str, ...]
    # One generated page per shared file, its versions and the places it was shared.
    documents: str = "documents"


@dataclass(frozen=True)
class Queue:
    max_attempts: int


@dataclass(frozen=True)
class Health:
    due_hours: int
    # Per source family, the longest normal wait in hours between new source versions. Health
    # reports a family quiet for longer; a family with no gap is not checked.
    gaps: tuple[tuple[str, int], ...] = ()


@dataclass(frozen=True)
class SearchFolder:
    path: str
    kind: str


@dataclass(frozen=True)
class Vectors:
    endpoint: str
    model: str
    query_prompt: str
    document_prompt: str
    chunks_per_file: int = 60


@dataclass(frozen=True)
class Ranking:
    """How fused candidates are raised by their day; off by default."""

    # Days for a file's recency boost to halve; zero leaves recency out.
    recency_half_life: int = 0
    recency_weight: float = 0.0
    # How many fused candidates each tier gives before reordering.
    candidates: int = 50


@dataclass(frozen=True)
class Search:
    same_document: tuple[str, ...]
    folders: tuple[SearchFolder, ...]
    vectors: Vectors | None = None
    ranking: Ranking = Ranking()


@dataclass(frozen=True)
class Writer:
    prefixes: tuple[str, ...]
    command: tuple[str, ...]
    workers: int
    model_family: str = ""
    name: str = ""
    fallback: str = ""


@dataclass(frozen=True)
class OpenReader:
    command: tuple[str, ...]
    model_family: str


@dataclass(frozen=True)
class OpenList:
    reader: OpenReader
    fallback: OpenReader | None
    second: OpenReader | None
    families: tuple[str, ...]
    first_days: int
    ask_after_days: int
    page: str
    waiting_alert_hours: int
    rules_prompt: Path | None = None
    read_chars: int = 40000
    workers: int = 1
    check: OpenReader | None = None
    reader_prompt: Path | None = None
    # For a reader that files idle wishes under `wants`: an undated one leaves the active views after its first days.
    wishes_apart: bool = False
    # Reads the week's sent messages without the list and counts what the list missed.
    misses: OpenReader | None = None


@dataclass(frozen=True)
class Librarian:
    command: tuple[str, ...] = ()
    workers: int = 5
    timeout: int = 900
    part_chars: int = 40000
    writer_prompt: Path | None = None
    nightly_prompt: Path | None = None
    writers: tuple[Writer, ...] = ()
    model_family: str = ""
    people_in_map: str = "all"
    fallback: str = ""
    settle_by_code: tuple[str, ...] = ()
    read_documents_from: date | None = None

    @property
    def default_writer(self) -> Writer:
        return Writer((), self.command, self.workers, self.model_family, "default", self.fallback)


@dataclass(frozen=True)
class History:
    command: tuple[str, ...] = ()
    workers: int = 5
    timeout: int = 900
    part_chars: int = 40000
    writer_prompt: Path | None = None
    model_family: str = ""
    since: date | None = None
    until: date | None = None


@dataclass(frozen=True)
class Judge:
    model_family: str
    command: tuple[str, ...]
    prefixes: tuple[str, ...] = ()


@dataclass(frozen=True)
class Sample:
    """Judge commands in preference order, and the bars health reports over."""

    command: tuple[str, ...] = ()
    judges: tuple[Judge, ...] = ()
    size: int = 30
    unsupported: int = 2
    overstated: int = 3
    wrong_scope: int = 1
    # How often the sample runs; health says when the last one is older than this and two days.
    every_days: int = 7
    model_family: str = ""
    prompt: Path | None = None
    skip_prompt: Path | None = None


@dataclass(frozen=True)
class CitationRewrite:
    pattern: re.Pattern[str]
    replacement: str


@dataclass(frozen=True)
class Reader:
    # How many matching records a search returns beside its documents; none when zero.
    records: int = 0
    # How many of its newest records a subject's page opens with; none when zero.
    latest: int = 0
    # How many of its documents, newest first, a subject's page opens with; none when zero.
    documents: int = 0
    mentions: int = 10
    retired_tree: str = ""
    citation_rewrites: tuple[CitationRewrite, ...] = ()
    archive_pattern: re.Pattern[str] | None = None


@dataclass(frozen=True)
class Owner:
    name: str
    agent: str


@dataclass(frozen=True)
class Rundowns:
    root: Path
    folders: dict[str, str]


@dataclass(frozen=True)
class Meetings:
    wispr_profile: str
    raw_tree: str
    cursor: str
    quarantine: Path
    offer_trees: tuple[str, ...]
    calendar_tree: str | None
    timezone: ZoneInfo
    legacy_slugs: bool = False


@dataclass(frozen=True)
class HermesSessions:
    inputs: tuple[str, ...]
    slack_owner_ids: tuple[str, ...]
    desktop_uid: int | None


@dataclass(frozen=True)
class OtherAgent:
    """Another Hermes profile whose desktop chats with the owner file in this hub."""

    profile: str
    agent: str
    profile_home: Path | None
    display: HermesSessions


@dataclass(frozen=True)
class ClaudeSessions:
    projects: tuple[Path, ...]
    history: Path | None
    project_scopes: tuple[tuple[str, str], ...]
    from_day: date | None
    owner_paste_prefix: str


@dataclass(frozen=True)
class Sessions:
    profile: str
    platform: str
    owner_user_ids: tuple[str, ...]
    excluded_user_ids: tuple[str, ...]
    launcher: Path | None = None
    profile_home: Path | None = None
    display: HermesSessions | None = None
    claude: ClaudeSessions | None = None
    other_agents: tuple[OtherAgent, ...] = ()


@dataclass(frozen=True)
class ScheduledJob:
    name: str
    cron: cron.Cron
    command: tuple[str, ...]
    timeout: int
    credentials: bool


@dataclass(frozen=True)
class Schedule:
    label_prefix: str
    profile: str
    profile_home: Path
    search_path: tuple[Path, ...]
    jobs: tuple[ScheduledJob, ...]


@dataclass(frozen=True)
class Settings:
    name: str
    root: Path
    state: Path
    branch: str
    timezone: ZoneInfo
    owner: Owner
    scopes: tuple[str, ...]
    # The title of each scope's root subject. A scope with no title given uses its own name.
    roots: dict[str, str]
    brief: Brief
    layout: Layout
    queue: Queue
    health: Health
    search: Search
    extra: dict[str, object]
    librarian: Librarian = Librarian()
    reader: Reader = Reader()
    sample: Sample = Sample()
    history: History = History()
    open: OpenList | None = None
    rundowns: Rundowns | None = None
    meetings: Meetings | None = None
    sessions: Sessions | None = None
    capture_make_people: bool = False
    schedule: Schedule | None = None


def _value(table: dict, key: str, expected: type[T], prefix: str, default: T | None = None) -> T:
    value = table.get(key, default)
    if type(value) is not expected or (isinstance(value, str) and not value.strip()):
        raise SettingsError(f"{prefix}.{key}: expected {expected.__name__}")
    return value


def _table(data: dict, key: str, *, optional: bool = False) -> dict:
    return _value(data, key, dict, "settings", {} if optional else None)


def _absolute(table: dict, key: str) -> Path:
    # `~` lets one settings file serve the same layout under any account.
    path = Path(_value(table, key, str, "hub")).expanduser()
    if not path.is_absolute():
        raise SettingsError(f"hub.{key}: must be absolute")
    return path.resolve()


def _folder(value: object, key: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise SettingsError(f"{key}: expected a relative folder")
    path = Path(value)
    if path.is_absolute() or ".." in path.parts or not path.parts or path.parts[0] == ".git":
        raise SettingsError(f"{key}: expected a relative folder")
    return value


def _strings(table: dict, key: str, prefix: str, default: list[str] | None = None) -> tuple[str, ...]:
    values = _value(table, key, list, prefix, default)
    if not all(isinstance(value, str) and value.strip() for value in values):
        raise SettingsError(f"{prefix}.{key}: expected a list of nonempty strings")
    return tuple(values)


def _positive(table: dict, key: str, prefix: str, default: int) -> int:
    value = _value(table, key, int, prefix, default)
    if value < 1:
        raise SettingsError(f"{prefix}.{key}: must be positive")
    return value


def _gaps(table: dict) -> tuple[tuple[str, int], ...]:
    gaps = _value(table, "gaps", dict, "health", {})
    hours = []
    for family, value in gaps.items():
        found = re.fullmatch(r"([1-9][0-9]*)([dh])", value) if isinstance(value, str) else None
        if found is None:
            raise SettingsError(f'health.gaps.{family}: expected a duration such as "2d" or "36h"')
        hours.append((family, int(found[1]) * (24 if found[2] == "d" else 1)))
    return tuple(sorted(hours))


def _prompt(table: dict, key: str, fields: set[str]) -> str:
    prompt = _value(table, key, str, "search.vectors")
    try:
        names = {name for _, name, _, _ in Formatter().parse(prompt) if name is not None}
        if names != fields:
            raise ValueError
        prompt.format(**dict.fromkeys(fields, "text"))
    except (ValueError, KeyError, IndexError, AttributeError) as error:
        raise SettingsError(f"search.vectors.{key}: expected placeholders {', '.join(sorted(fields))}") from error
    return prompt


def _vectors(table: dict) -> Vectors | None:
    if "vectors" not in table:
        return None
    values = _value(table, "vectors", dict, "search")
    return Vectors(
        _value(values, "endpoint", str, "search.vectors"),
        _value(values, "model", str, "search.vectors"),
        _prompt(values, "query_prompt", {"q"}),
        _prompt(values, "document_prompt", {"title", "text"}),
        _positive(values, "chunks_per_file", "search.vectors", 60),
    )


def _search(data: dict, layout: Layout, root: Path) -> Search:
    table = _table(data, "search", optional=True)
    patterns = _strings(table, "same_document", "search", [r"\.part-\d+"])
    for pattern in patterns:
        try:
            re.compile(pattern)
        except re.error as error:
            raise SettingsError("search.same_document: invalid regular expression") from error
    defaults = [
        {"path": layout.sources, "kind": "source"},
        {"path": layout.records, "kind": "record"},
        *({"path": path, "kind": "page"} for path in layout.subjects),
    ]
    folders: list[SearchFolder] = []
    for value in _value(table, "folders", list, "search", defaults):
        if not isinstance(value, dict):
            raise SettingsError("search.folders: expected tables")
        path = _folder(value.get("path"), "search.folders.path")
        if not (root / path).resolve().is_relative_to(root):
            raise SettingsError("search.folders.path: must stay under hub.root")
        folders.append(SearchFolder(path, _value(value, "kind", str, "search.folders")))
    return Search(patterns, tuple(folders), _vectors(table), _ranking(table))


def _number(table: dict, key: str, prefix: str) -> float:
    value = table.get(key, 0)
    if type(value) not in (int, float) or value < 0:
        raise SettingsError(f"{prefix}.{key}: expected a number of zero or more")
    return float(value)


def _ranking(table: dict) -> Ranking:
    values = _value(table, "ranking", dict, "search", {})
    unknown = set(values) - {"recency_half_life", "recency_weight", "candidates"}
    if unknown:
        raise SettingsError(f"search.ranking.{sorted(unknown)[0]}: unknown key")
    half_life = _value(values, "recency_half_life", int, "search.ranking", 0)
    if half_life < 0:
        raise SettingsError("search.ranking.recency_half_life: must not be negative")
    return Ranking(
        half_life,
        _number(values, "recency_weight", "search.ranking"),
        _positive(values, "candidates", "search.ranking", 50),
    )


def valid_model_family(value: object) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[a-z0-9][a-z0-9_-]*", value) is not None


def _model_family(table: dict, where: str) -> str:
    if "model_family" not in table:
        return ""
    value = _value(table, "model_family", str, where)
    if not valid_model_family(value):
        raise SettingsError(f"{where}.model_family: expected a lowercase family label")
    return value


def _open_reader(table: dict, key: str) -> OpenReader:
    values = _value(table, key, dict, "open")
    where = f"open.{key}"
    command = _strings(values, "command", where)
    family = _model_family(values, where)
    if not command or not family:
        raise SettingsError(f"{where}: expected command and model_family")
    return OpenReader(command, family)


def _open(data: dict, root: Path) -> OpenList | None:
    if "open" not in data:
        return None
    table = _table(data, "open")
    families = tuple(dict.fromkeys(_strings(table, "families", "open", ["texts"])))
    if not families:
        raise SettingsError("open.families: must contain a family")
    page = Path(_folder(table.get("page", "open.md"), "open.page"))
    if (
        page.suffix != ".md"
        or any(part.startswith(".") for part in page.parts)
        or not (root / page).resolve().is_relative_to(root)
    ):
        raise SettingsError("open.page: expected a Markdown path under hub.root")
    reader = _open_reader(table, "reader")
    fallback = _open_reader(table, "fallback") if "fallback" in table else None
    if "check" not in table:
        raise SettingsError("open.check: required when [open] is enabled")
    check = _open_reader(table, "check")
    if check.model_family == reader.model_family or (fallback and check.model_family == fallback.model_family):
        raise SettingsError("open.check.model_family: must differ from open.reader and open.fallback")
    misses = _open_reader(table, "misses") if "misses" in table else None
    if misses and misses.model_family in {reader.model_family, fallback.model_family if fallback else ""}:
        raise SettingsError("open.misses.model_family: must differ from open.reader and open.fallback")
    return OpenList(
        reader,
        fallback,
        _open_reader(table, "second") if "second" in table else None,
        families,
        _positive(table, "first_days", "open", 90),
        _positive(table, "ask_after_days", "open", 21),
        page.as_posix(),
        _positive(table, "waiting_alert_hours", "open", 6),
        _prompt_path(table, "rules_prompt", "open"),
        _positive(table, "read_chars", "open", 40000),
        _positive(table, "workers", "open", 1),
        check,
        _prompt_path(table, "reader_prompt", "open"),
        _value(table, "wishes_apart", bool, "open", False),
        misses,
    )


def _meeting_path(value: object, field: str, root: Path) -> str:
    key = f"meetings.{field}"
    path = Path(_folder(value, key))
    target = (root / path).resolve()
    if target == root or not target.is_relative_to(root) or target.is_relative_to(root / ".git"):
        raise SettingsError(f"{key}: expected a path under hub.root")
    return path.as_posix()


def _meetings(data: dict, root: Path, timezone: ZoneInfo) -> Meetings | None:
    if "meetings" not in data:
        return None
    table = _table(data, "meetings")
    unknown = sorted(table.keys() - Meetings.__dataclass_fields__.keys())
    if unknown:
        raise SettingsError(f"meetings.{unknown[0]}: unknown key")
    profile = _value(table, "wispr_profile", str, "meetings")
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", profile):
        raise SettingsError("meetings.wispr_profile: expected a Hermes profile name")
    raw = _meeting_path(table.get("raw_tree", "raw/wispr"), "raw_tree", root)
    cursor = _meeting_path(table.get("cursor", "_meta/state/wispr-sync.json"), "cursor", root)
    if (root / cursor).is_dir():
        raise SettingsError("meetings.cursor: expected a file path, found a directory")
    if (root / cursor).resolve().is_relative_to((root / raw).resolve()):
        raise SettingsError("meetings.cursor: must be outside the Wispr raw tree")
    quarantine = Path(_value(table, "quarantine", str, "meetings")).expanduser()
    if not quarantine.is_absolute() or quarantine.resolve().is_relative_to(root):
        raise SettingsError("meetings.quarantine: expected an absolute path outside hub.root")
    offered = _strings(table, "offer_trees", "meetings", [raw])
    trees = tuple(dict.fromkeys(_meeting_path(tree, "offer_trees", root) for tree in offered))
    if not trees:
        raise SettingsError("meetings.offer_trees: must contain a raw tree")
    calendar = _meeting_path(table["calendar_tree"], "calendar_tree", root) if "calendar_tree" in table else None
    if "timezone" in table:
        try:
            timezone = ZoneInfo(_value(table, "timezone", str, "meetings"))
        except (ValueError, ZoneInfoNotFoundError) as error:
            raise SettingsError("meetings.timezone: unknown timezone") from error
    legacy_slugs = _value(table, "legacy_slugs", bool, "meetings", default=False)
    return Meetings(profile, raw, cursor, quarantine.resolve(), trees, calendar, timezone, legacy_slugs)


def _sessions(data: dict) -> Sessions | None:
    if "sessions" not in data:
        return None
    table = _table(data, "sessions")
    unknown = sorted(
        table.keys()
        - {
            "profile",
            "platform",
            "owner_user_ids",
            "excluded_user_ids",
            "hermes_bin",
            "hermes_home",
            "hermes",
            "claude",
            "other_agents",
        }
    )
    if unknown:
        raise SettingsError(f"sessions.{unknown[0]}: unknown key")
    profile = _profile_name(table, "sessions")
    platform = _value(table, "platform", str, "sessions") if "platform" in table else ""
    if platform not in ("", "telegram"):
        raise SettingsError("sessions.platform: expected telegram")
    owners = _strings(table, "owner_user_ids", "sessions", [] if not platform else None)
    excluded = _strings(table, "excluded_user_ids", "sessions", [] if not platform else None)
    for field, ids in (("owner_user_ids", owners), ("excluded_user_ids", excluded)):
        if platform and (not ids or any(not re.fullmatch(r"[0-9]+", value) for value in ids)):
            raise SettingsError(f"sessions.{field}: expected at least one numeric Telegram user ID")
        if not platform and field in table:
            raise SettingsError(f"sessions.{field}: requires the Telegram platform")
    if set(owners).intersection(excluded):
        raise SettingsError("sessions: owner_user_ids and excluded_user_ids must be disjoint")
    hermes = _hermes_sessions(table) if "hermes" in table else None
    claude = _claude_sessions(table) if "claude" in table else None
    if not (platform or hermes or claude):
        raise SettingsError("sessions: configure Telegram, Hermes inputs or Claude Code")
    others = _other_agents(table)
    if others and hermes is None:
        raise SettingsError("sessions.other_agents: requires [sessions.hermes]")
    profiles = [profile, *(other.profile for other in others)]
    if len(set(profiles)) != len(profiles):
        raise SettingsError("sessions.other_agents: each profile can be named once")
    return Sessions(
        profile,
        platform,
        tuple(dict.fromkeys(owners)),
        tuple(dict.fromkeys(excluded)),
        _session_path(table, "hermes_bin", "sessions") if "hermes_bin" in table else None,
        _session_path(table, "hermes_home", "sessions") if "hermes_home" in table else None,
        hermes,
        claude,
        others,
    )


def _profile_name(table: dict, where: str) -> str:
    profile = _value(table, "profile", str, where)
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", profile):
        raise SettingsError(f"{where}.profile: expected a Hermes profile name")
    return profile


def _other_agents(table: dict) -> tuple[OtherAgent, ...]:
    where = "sessions.other_agents"
    rows = _value(table, "other_agents", list, "sessions") if "other_agents" in table else []
    others = []
    for row in rows:
        if not isinstance(row, dict):
            raise SettingsError(f"{where}: expected tables")
        unknown = sorted(row.keys() - {"profile", "agent", "hermes_home", "desktop_uid"})
        if unknown:
            raise SettingsError(f"{where}.{unknown[0]}: unknown key")
        agent = _value(row, "agent", str, where).strip()
        if not agent or not agent.isprintable():
            raise SettingsError(f"{where}.agent: expected the agent's name on one line")
        uid = _value(row, "desktop_uid", int, where)
        if uid < 0:
            raise SettingsError(f"{where}.desktop_uid: must not be negative")
        home = _session_path(row, "hermes_home", where) if "hermes_home" in row else None
        others.append(OtherAgent(_profile_name(row, where), agent, home, HermesSessions(("desktop",), (), uid)))
    return tuple(others)


def _session_path(table: dict, key: str, where: str) -> Path:
    path = Path(_value(table, key, str, where)).expanduser()
    if not path.is_absolute():
        raise SettingsError(f"{where}.{key}: must be absolute")
    return path


def _hermes_sessions(table: dict) -> HermesSessions:
    where = "sessions.hermes"
    values = _value(table, "hermes", dict, "sessions")
    unknown = sorted(values.keys() - HermesSessions.__dataclass_fields__.keys())
    if unknown:
        raise SettingsError(f"{where}.{unknown[0]}: unknown key")
    inputs = _strings(values, "inputs", where)
    if not inputs or set(inputs) - {"slack", "desktop", "cli", "acp", "phone"}:
        raise SettingsError(f"{where}.inputs: expected slack, desktop, cli, acp or phone")
    owners = _strings(values, "slack_owner_ids", where, [])
    if ("slack" in inputs and not owners) or any(not re.fullmatch(r"[UW][A-Z0-9]+", owner) for owner in owners):
        raise SettingsError(f"{where}.slack_owner_ids: expected Slack owner IDs when Slack is enabled")
    uid = _value(values, "desktop_uid", int, where) if "desktop_uid" in values or "desktop" in inputs else None
    if uid is not None and uid < 0:
        raise SettingsError(f"{where}.desktop_uid: expected a nonnegative UID")
    return HermesSessions(inputs, owners, uid)


def _claude_sessions(table: dict) -> ClaudeSessions:
    where = "sessions.claude"
    values = _value(table, "claude", dict, "sessions")
    unknown = sorted(values.keys() - ClaudeSessions.__dataclass_fields__.keys())
    if unknown:
        raise SettingsError(f"{where}.{unknown[0]}: unknown key")
    scopes = _value(values, "project_scopes", dict, where)
    if not scopes or any(
        not pattern.strip() or not isinstance(scope, str) or not scope.strip() for pattern, scope in scopes.items()
    ):
        raise SettingsError(f"{where}.project_scopes: expected project folder patterns mapped to scopes")
    first = calendar_day(_value(values, "from_day", str, where), f"{where}.from_day") if "from_day" in values else None
    prefix = _value(values, "owner_paste_prefix", str, where) if "owner_paste_prefix" in values else ""
    projects = values.get("projects")
    folders = projects if isinstance(projects, list) and projects else [projects]
    return ClaudeSessions(
        tuple(_session_path({"projects": folder}, "projects", where) for folder in folders),
        _session_path(values, "history", where) if "history" in values else None,
        tuple(scopes.items()),
        first,
        prefix,
    )


def _writers(table: dict, workers: int) -> tuple[Writer, ...]:
    where = "librarian.writers"
    writers: list[Writer] = []
    for entry in _value(table, "writers", list, "librarian", []):
        if not isinstance(entry, dict):
            raise SettingsError(f"{where}: expected tables")
        unknown = sorted(entry.keys() - {"prefixes", "command", "workers", "model_family", "name", "fallback"})
        if unknown:
            raise SettingsError(f"{where}: unknown key {unknown[0]}")
        prefixes = _strings(entry, "prefixes", where, [])
        command = _strings(entry, "command", where)
        name = _value(entry, "name", str, where) if "name" in entry else ""
        if not command or not (prefixes or name):
            raise SettingsError(f"{where}: each entry needs a command and either prefixes or a name")
        if name and (not name.isprintable() or any(char.isspace() for char in name)):
            raise SettingsError(f"{where}.name: expected one printable token")
        writers.append(
            Writer(
                prefixes,
                command,
                _positive(entry, "workers", where, workers),
                _model_family(entry, where),
                name,
                _value(entry, "fallback", str, where) if "fallback" in entry else "",
            )
        )
    return tuple(writers)


def _validate_fallbacks(librarian: Librarian) -> None:
    named = {"default": librarian.default_writer}
    for writer in librarian.writers:
        if writer.name:
            if writer.name in named:
                raise SettingsError(f"librarian.writers.name: duplicate or reserved name {writer.name!r}")
            named[writer.name] = writer
    for writer in (*librarian.writers, librarian.default_writer):
        if not writer.fallback:
            continue
        field = "librarian.fallback" if writer.name == "default" else "librarian.writers.fallback"
        target = named.get(writer.fallback)
        if target is None or not target.command:
            raise SettingsError(f"{field}: unknown writer {writer.fallback!r}")
        if writer == target:
            raise SettingsError(f"{field}: a writer cannot fall back to itself")
        if writer.model_family == target.model_family:
            raise SettingsError(f"{field}: fallback must have a different model_family")


def _judges(table: dict) -> tuple[Judge, ...]:
    judges: list[Judge] = []
    where = "sample.judges"
    for entry in _value(table, "judges", list, "sample", []):
        if not isinstance(entry, dict):
            raise SettingsError(f"{where}: expected tables")
        unknown = sorted(entry.keys() - {"model_family", "command", "prefixes", "workers"})
        if unknown:
            raise SettingsError(f"{where}: unknown key {unknown[0]}")
        family = _model_family(entry, where)
        command = _strings(entry, "command", where)
        prefixes = _strings(entry, "prefixes", where, [])
        if not command or not (family or prefixes):
            raise SettingsError(f"{where}: each entry needs a command and either a model_family or prefixes")
        # Older judge entries could set workers, though the sample uses the librarian's pool size.
        _positive(entry, "workers", where, 1)
        judges.append(Judge(family, command, prefixes))
    return tuple(judges)


def _prompt_path(table: dict, key: str, where: str) -> Path | None:
    if key not in table:
        return None
    path = Path(_value(table, key, str, where))
    if not path.is_absolute():
        raise SettingsError(f"{where}.{key}: must be absolute")
    return path


def _sample(data: dict) -> Sample:
    table = _table(data, "sample", optional=True)
    unknown = sorted(table.keys() - Sample.__dataclass_fields__.keys())
    if unknown:
        raise SettingsError(f"sample: unknown key {unknown[0]}")
    command = _strings(table, "command", "sample", [])
    if "command" in table and not command:
        raise SettingsError("sample.command: must contain a command")
    bars = [
        _value(table, key, int, "sample", default)
        for key, default in (("unsupported", 2), ("overstated", 3), ("wrong_scope", 1))
    ]
    if min(bars) < 0:
        raise SettingsError("sample: bars must not be negative")
    size = _positive(table, "size", "sample", 30)
    every = _positive(table, "every_days", "sample", 7)
    unsupported, overstated, wrong_scope = bars
    return Sample(
        command=command,
        judges=_judges(table),
        size=size,
        unsupported=unsupported,
        overstated=overstated,
        wrong_scope=wrong_scope,
        every_days=every,
        model_family=_model_family(table, "sample"),
        prompt=_prompt_path(table, "prompt", "sample"),
        skip_prompt=_prompt_path(table, "skip_prompt", "sample"),
    )


def _librarian(data: dict) -> Librarian:
    table = _table(data, "librarian", optional=True)
    known = {
        "command",
        "workers",
        "timeout",
        "part_chars",
        "writer_prompt",
        "nightly_prompt",
        "writers",
        "model_family",
        "people_in_map",
        "fallback",
        "settle_by_code",
        "read_documents_from",
    }
    unknown = sorted(table.keys() - known)
    if unknown:
        raise SettingsError(f"librarian: unknown key {unknown[0]}")
    writer_prompt = _prompt_path(table, "writer_prompt", "librarian")
    nightly_prompt = _prompt_path(table, "nightly_prompt", "librarian")
    command = _strings(table, "command", "librarian", [])
    if "command" in table and not command:
        raise SettingsError("librarian.command: must contain a command")
    workers = _positive(table, "workers", "librarian", 5)
    people_in_map = _value(table, "people_in_map", str, "librarian", "all")
    if people_in_map not in {"all", "keyed"}:
        raise SettingsError("librarian.people_in_map: expected all or keyed")
    config = Librarian(
        command,
        workers,
        _positive(table, "timeout", "librarian", 900),
        _positive(table, "part_chars", "librarian", 40000),
        writer_prompt,
        nightly_prompt,
        _writers(table, workers),
        _model_family(table, "librarian"),
        people_in_map,
        _value(table, "fallback", str, "librarian") if "fallback" in table else "",
        _strings(table, "settle_by_code", "librarian", []),
        calendar_day(table["read_documents_from"], "librarian.read_documents_from")
        if "read_documents_from" in table
        else None,
    )
    _validate_fallbacks(config)
    return config


def calendar_day(value: object, key: str) -> date:
    try:
        if isinstance(value, str) and (day := date.fromisoformat(value)).isoformat() == value:
            return day
    except ValueError:
        pass
    raise SettingsError(f"{key}: expected YYYY-MM-DD")


def _history(data: dict) -> History:
    table = _table(data, "history", optional=True)
    unknown = sorted(table.keys() - History.__dataclass_fields__.keys())
    if unknown:
        raise SettingsError(f"history: unknown key {unknown[0]}")
    command = _strings(table, "command", "history", [])
    if "command" in table and not command:
        raise SettingsError("history.command: must contain a command")
    prompt = Path(_value(table, "writer_prompt", str, "history")) if "writer_prompt" in table else None
    if prompt is not None and not prompt.is_absolute():
        raise SettingsError("history.writer_prompt: must be absolute")
    since, until = (calendar_day(table[key], f"history.{key}") if key in table else None for key in ("since", "until"))
    if since is not None and until is not None and since > until:
        raise SettingsError("history.since: must be on or before history.until")
    return History(
        command=command,
        workers=_positive(table, "workers", "history", 5),
        timeout=_positive(table, "timeout", "history", 900),
        part_chars=_positive(table, "part_chars", "history", 40000),
        writer_prompt=prompt,
        model_family=_model_family(table, "history"),
        since=since,
        until=until,
    )


def _reader(data: dict) -> Reader:
    table = _table(data, "reader", optional=True)
    counts = [_value(table, key, int, "reader", 0) for key in ("records", "latest", "documents")]
    counts.append(_value(table, "mentions", int, "reader", 10))
    if min(counts) < 0:
        raise SettingsError("reader: counts must not be negative")
    tree = _value(table, "retired_tree", str, "reader") if "retired_tree" in table else ""
    archive = None
    if "archive_pattern" in table:
        try:
            archive = re.compile(_value(table, "archive_pattern", str, "reader"))
        except re.error as error:
            raise SettingsError(f"reader.archive_pattern: {error}") from error
        if archive.groups != 1:
            raise SettingsError("reader.archive_pattern: expected one group for the parent stem")
    rewrites = []
    key = "reader.citation_rewrites"
    for rule in _value(table, "citation_rewrites", list, "reader", []):
        if not isinstance(rule, dict) or rule.keys() != {"pattern", "replacement"}:
            raise SettingsError(f"{key}: expected tables with pattern and replacement")
        try:
            pattern = re.compile(_value(rule, "pattern", str, key))
            replacement = _value(rule, "replacement", str, key)
            pattern.sub(replacement, "")  # validate the replacement's group references
        except (re.error, IndexError) as error:
            raise SettingsError(f"{key}: {error}") from error
        rewrites.append(CitationRewrite(pattern, replacement))
    return Reader(*counts, retired_tree=tree, citation_rewrites=tuple(rewrites), archive_pattern=archive)


def _rundowns(data: dict) -> Rundowns | None:
    if "rundowns" not in data:
        return None
    table = _table(data, "rundowns")
    root = Path(_value(table, "root", str, "rundowns")).expanduser()
    if not root.is_absolute() or "\0" in str(root):
        raise SettingsError("rundowns.root: expected an absolute folder")
    if unknown := set(table) - {"root", "folders"}:
        raise SettingsError(f"rundowns.{min(unknown)}: unknown setting; the folder map is [rundowns.folders]")
    folders = _value(table, "folders", dict, "rundowns", {})
    for folder, scope in folders.items():
        if not folder.strip() or not folder.isprintable() or Path(folder).name != folder or folder == "..":
            raise SettingsError(f"rundowns.folders: expected a folder name, got {folder!r}")
        if not isinstance(scope, str):
            raise SettingsError(f"rundowns.folders.{folder}: expected a scope name string")
    return Rundowns(root, folders)


def rundowns_root(settings: Settings) -> Path:
    if settings.rundowns is None:
        raise SettingsError("rundowns.root: configure the staging folder")
    root = settings.rundowns.root.resolve()
    target = (settings.root / settings.layout.sources / "rundowns").resolve()
    if target.is_relative_to(root) or root.is_relative_to(target) or settings.state.is_relative_to(root):
        raise SettingsError("rundowns.root: must be separate from the filing destination and hub state")
    return root


def valid_job_name(name: str) -> bool:
    return re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", name) is not None


def _scheduled_job(row: object, where: str, directory: Path) -> ScheduledJob:
    if not isinstance(row, dict):
        raise SettingsError(f"{where}: expected a job table")
    name = _value(row, "name", str, where)
    if not valid_job_name(name):
        raise SettingsError(f"{where}.name: expected a job name using letters, digits, dots, underscores or dashes")
    where = f"schedule.jobs.{name}"
    unknown = sorted(row.keys() - {"name", "cron", "command", "timeout", "credentials"})
    if unknown:
        raise SettingsError(f"{where}.{unknown[0]}: unknown key")
    expression = _value(row, "cron", str, where)
    try:
        timing = cron.parse(expression)
    except ValueError as error:
        raise SettingsError(f"{where}.cron: {error}") from error
    argv = _value(row, "command", list, where)
    if not argv or not all(isinstance(arg, str) and "\0" not in arg for arg in argv) or not argv[0].strip():
        raise SettingsError(f"{where}.command: expected argv with a nonempty executable")
    entry = Path(argv[0])
    if argv[0].startswith("~/"):
        entry = entry.expanduser()
    if not entry.is_absolute():
        if "/" in argv[0] or argv[0] in {".", ".."}:
            raise SettingsError(f"{where}.command: executable must be an absolute path or a bare script name")
        entry = directory / "scripts" / entry
    return ScheduledJob(
        name,
        timing,
        (str(entry), *argv[1:]),
        _positive(row, "timeout", where, 3600),
        _value(row, "credentials", bool, where),
    )


def _schedule_path(table: dict) -> tuple[Path, ...]:
    defaults = ["~/.local/bin", "/opt/homebrew/bin", "/usr/bin", "/bin", "/usr/sbin", "/sbin"]
    directories = []
    for value in _strings(table, "path", "schedule", defaults):
        try:
            directory = Path(value).expanduser()
        except RuntimeError as error:
            raise SettingsError(f"schedule.path: cannot expand {value!r}") from error
        if not directory.is_absolute() or pathsep in str(directory) or "\0" in str(directory):
            raise SettingsError(f"schedule.path: expected an absolute directory usable in PATH, got {value!r}")
        directories.append(directory)
    return tuple(directories)


def _schedule(data: dict, path: Path, name: str) -> Schedule | None:
    if "schedule" not in data:
        return None
    table = _table(data, "schedule")
    unknown = sorted(table.keys() - {"label_prefix", "profile", "hermes_home", "path", "jobs"})
    if unknown:
        raise SettingsError(f"schedule.{unknown[0]}: unknown key")
    prefix = _value(table, "label_prefix", str, "schedule")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", prefix):
        raise SettingsError("schedule.label_prefix: expected letters, digits, dots, underscores or dashes")
    profile = _value(table, "profile", str, "schedule")
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", profile):
        raise SettingsError("schedule.profile: expected a Hermes profile name")
    directory = path.resolve().parent
    home = _session_path(table, "hermes_home", "schedule") if "hermes_home" in table else directory
    rows = _value(table, "jobs", list, "schedule", [])
    jobs = {}
    for index, row in enumerate(rows, start=1):
        job = _scheduled_job(row, f"schedule.jobs row {index}", directory)
        if job.name in jobs:
            raise SettingsError(f"schedule.jobs.{job.name}: duplicate job name")
        if len(f"{prefix}.{name}.{job.name}.plist") > 255:
            raise SettingsError(f"schedule.jobs.{job.name}: launchd label is too long")
        jobs[job.name] = job
    return Schedule(prefix, profile, home, _schedule_path(table), tuple(jobs.values()))


def read_settings(path: Path) -> dict[str, object]:
    try:
        with path.open("rb") as stream:
            return tomllib.load(stream)
    except (OSError, tomllib.TOMLDecodeError) as error:
        raise SettingsError(f"settings: {error}") from error


def _brief(hub: dict[str, object], owner: Owner) -> Brief:
    path = _prompt_path(hub, "brief", "hub")
    try:
        names = {key: getattr(owner, key).replace("{", "{{").replace("}", "}}") for key in ("name", "agent")}
        return replace(briefs.read(path), owner=names["name"], agent=names["agent"])
    except ValueError as error:
        raise SettingsError(f"hub.brief: {error}") from error


def hub_root(data: dict[str, object]) -> Path:
    return _absolute(_table(data, "hub"), "root")


def load(path: Path) -> Settings:
    data = read_settings(path)
    hub, owner, scopes = (_table(data, name) for name in ("hub", "owner", "scopes"))
    layout, queue, health = (_table(data, name, optional=True) for name in ("layout", "queue", "health"))
    root, state = hub_root(data), _absolute(hub, "state")
    if state.is_relative_to(root):
        raise SettingsError("hub.state: must be outside hub.root")
    name = _value(hub, "name", str, "hub")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", name):
        raise SettingsError("hub.name: expected a short name using letters, digits, dots, underscores or dashes")
    try:
        timezone = ZoneInfo(_value(hub, "timezone", str, "hub"))
    except (ValueError, ZoneInfoNotFoundError) as error:
        raise SettingsError("hub.timezone: unknown timezone") from error
    scope_names = tuple(dict.fromkeys(("shared", *_strings(scopes, "names", "scopes"))))
    titles = _value(scopes, "roots", dict, "scopes", {})
    if not titles.keys() <= set(scope_names) or not all(
        isinstance(title, str) and title.strip() and title.isprintable() for title in titles.values()
    ):
        raise SettingsError("scopes.roots: expected a printable title for scopes named in scopes.names or shared")
    subject_folders = _strings(layout, "subjects", "layout", ["subjects"])
    if not subject_folders:
        raise SettingsError("layout.subjects: must contain a folder")
    folder_layout = Layout(
        _folder(layout.get("sources", "sources"), "layout.sources"),
        _folder(layout.get("records", "records"), "layout.records"),
        tuple(_folder(folder, "layout.subjects") for folder in subject_folders),
        _folder(layout.get("documents", "documents"), "layout.documents"),
    )
    person = Owner(_value(owner, "name", str, "owner"), _value(owner, "agent", str, "owner"))
    return Settings(
        name=name,
        root=root,
        state=state,
        branch=_value(hub, "branch", str, "hub"),
        timezone=timezone,
        owner=person,
        scopes=scope_names,
        roots={scope: titles.get(scope, scope) for scope in scope_names},
        brief=_brief(hub, person),
        layout=folder_layout,
        queue=Queue(_positive(queue, "max_attempts", "queue", 4)),
        health=Health(_positive(health, "due_hours", "health", 24), _gaps(health)),
        search=_search(data, folder_layout, root),
        librarian=_librarian(data),
        reader=_reader(data),
        sample=_sample(data),
        history=_history(data),
        open=_open(data, root),
        rundowns=_rundowns(data),
        meetings=_meetings(data, root, timezone),
        sessions=_sessions(data),
        capture_make_people=_value(_table(data, "capture", optional=True), "make_people", bool, "capture", False),
        schedule=_schedule(data, path, name),
        extra={
            key: value
            for key, value in data.items()
            if key
            not in {
                "hub",
                "owner",
                "scopes",
                "layout",
                "queue",
                "health",
                "search",
                "librarian",
                "reader",
                "sample",
                "history",
                "open",
                "rundowns",
                "meetings",
                "sessions",
                "schedule",
            }
        },
    )
