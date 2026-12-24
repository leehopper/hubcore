"""Read and refresh the organization's roster."""

from __future__ import annotations

import fcntl
import json
import os
import re
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import TypedDict

from hubhost.people_settings import PeopleSettings
from hubhost.process import run_process

ROSTER_DAYS = 6


class Profile(TypedDict):
    name: str
    role: str


def normalize_key(value: str) -> str:
    """Canonicalize a roster key to lowercase ASCII words joined by dashes."""
    return re.sub(r"[^a-z0-9]+", "-", value.strip().lower()).strip("-")


def load_roster(path: Path | None) -> dict[str, Profile]:
    """Read a saved roster. Missing or unreadable files provide no evidence."""
    if path is None:
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        print("organization's roster unreadable, proceeding without it", file=sys.stderr)
        return {}
    rows = data.get("people") if isinstance(data, dict) else None
    if not isinstance(rows, dict):
        return {}
    return {
        key: {"name": row["name"], "role": row.get("role", "")}
        for key, row in rows.items()
        if isinstance(row, dict) and isinstance(row.get("name"), str) and isinstance(row.get("role", ""), str)
    }


def _command_roster(output: str) -> dict[str, object]:
    data = json.loads(output)
    if not isinstance(data, dict) or not isinstance(data.get("source", ""), str):
        raise ValueError("invalid roster")
    people = data.get("people")
    if not isinstance(people, dict) or not people:
        raise ValueError("missing people")
    for key, row in people.items():
        if (
            not key.strip()
            or not isinstance(row, dict)
            or not isinstance(row.get("name"), str)
            or not row["name"].strip()
            or not isinstance(row.get("role", ""), str)
        ):
            raise ValueError("invalid profile")
    roster: dict[str, object] = {"synced": datetime.now(UTC).isoformat(timespec="seconds")}
    if "source" in data:
        roster["source"] = data["source"]
    roster["people"] = {key: {"name": row["name"], "role": row.get("role", "")} for key, row in people.items()}
    return roster


def _save_roster(path: Path, roster: dict[str, object]) -> None:
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            json.dump(roster, stream, indent=1, ensure_ascii=False)
            stream.write("\n")
            stream.close()
            temporary.replace(path)
        except BaseException:
            temporary.unlink(missing_ok=True)
            raise


def _stale(path: Path) -> bool:
    try:
        return time.time() - path.stat().st_mtime > ROSTER_DAYS * 86400
    except FileNotFoundError:
        return True


def refresh_roster(config: PeopleSettings, *, bin_dir: str | None = None) -> str:
    """Refresh a configured, stale roster and return a problem line on failure."""
    path = config.roster_path
    if not config.roster_command or path is None:
        return ""
    try:
        if not _stale(path):
            return ""
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.with_suffix(path.suffix + ".lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            if _stale(path):
                env = os.environ.copy()
                if bin_dir:
                    env["PATH"] = f"{bin_dir}{os.pathsep}{env.get('PATH', os.defpath)}"
                result = run_process(config.roster_command, path.parent, "", env, 300)
                if result.exit_code or result.timed_out:
                    raise ValueError("roster command failed")
                _save_roster(path, _command_roster(result.stdout))
    except (OSError, ValueError, RecursionError):
        # Both command output and exception messages can contain personal data.
        return f"the organization's roster is missing or older than {ROSTER_DAYS} days and did not refresh"
    return ""
