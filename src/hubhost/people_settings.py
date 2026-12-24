"""Settings for roster-backed offers from filed captures."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from hubcore.settings import Settings, SettingsError
from hubhost.capture_settings import adapter_path, adapter_table

FAMILIES = ("mail", "calendar", "meetings", "files", "slack")


@dataclass(frozen=True)
class PeopleSettings:
    meeting_trees: tuple[str, ...]
    roster_path: Path | None
    roster_command: tuple[str, ...] = ()


def read_people_settings(settings: Settings) -> PeopleSettings:
    table = adapter_table(settings.extra, "people")
    unknown = table.keys() - {"meeting_trees", "roster_path", "roster_command"}
    if unknown:
        raise SettingsError(f"[people] {min(unknown)}: unknown key")

    trees = table.get("meeting_trees", [])
    if not isinstance(trees, list) or any(
        not isinstance(tree, str)
        or not tree.strip()
        or not tree.isprintable()
        or not Path(tree).parts
        or Path(tree).is_absolute()
        or any(part.startswith(".") for part in Path(tree).parts)
        or not (settings.root / tree).resolve().is_relative_to(settings.root)
        for tree in trees
    ):
        raise SettingsError("[people] meeting_trees: expected relative folders under hub.root")

    path = adapter_path(table, "roster_path", "people")
    if path is not None and (path.resolve().is_relative_to(settings.root) or path.is_dir()):
        raise SettingsError("[people] roster_path: expected a file outside hub.root")
    meeting_trees = tuple(dict.fromkeys(trees))
    if "roster_command" not in table:
        return PeopleSettings(meeting_trees, path)
    command = table["roster_command"]
    if (
        not isinstance(command, list)
        or not command
        or not all(isinstance(arg, str) for arg in command)
        or not Path(command[0]).is_absolute()
    ):
        raise SettingsError("[people] roster_command: expected a list of strings starting with an absolute path")
    if path is None:
        raise SettingsError("[people] roster_command: requires roster_path")
    return PeopleSettings(meeting_trees, path, tuple(command))
