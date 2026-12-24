"""Expose the shared hub-meetings entry to the agent in its hub profile."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from hermes_cli.plugins import PluginContext


def meeting_sync(args: dict[str, Any]) -> str:
    action = args.get("action")
    if action not in ("fetch", "status"):
        return json.dumps({"success": False, "reason": "unknown meeting sync action"})
    sources = args.get("source_ids", [])
    if (
        not isinstance(sources, list)
        or (sources and action != "status")
        or any(not isinstance(source, str) for source in sources)
    ):
        return json.dumps({"success": False, "reason": "source_ids must be a list of IDs for status"})

    from hermes_constants import get_hermes_home

    profile = get_hermes_home()
    settings = Path(os.environ.get("HUB_SETTINGS") or profile / "hub.toml").expanduser().absolute()
    checkout = Path(os.environ.get("HUB_CORE") or Path.home() / "hubcore").expanduser().absolute()
    kept = (
        "HOME",
        "PATH",
        "USER",
        "LOGNAME",
        "LANG",
        "LC_ALL",
        "LC_CTYPE",
        "TMPDIR",
        "HERMES_RUNTIME_HOME",
        "HERMES_DATA_DIR_SUFFIX",
    )
    env = {name: os.environ[name] for name in kept if name in os.environ}
    try:
        result = subprocess.run(
            [
                str(checkout / ".venv/bin/hub-meetings"),
                "--settings",
                str(settings),
                "--sync" if action == "fetch" else "--status",
                *(f"--source-id={source}" for source in sources),
            ],
            env={**env, "HERMES_HOME": str(profile)},
            capture_output=True,
            text=True,
            timeout=300,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return json.dumps({"success": False, "reason": "meeting sync timed out"})
    except OSError:
        return json.dumps({"success": False, "reason": "meeting sync could not start"})
    output = result.stdout.strip()
    if result.returncode:
        return json.dumps({"success": False, "reason": output or f"meeting {action} failed (exit {result.returncode})"})
    return json.dumps({"success": True, "output": output})


def register(ctx: PluginContext) -> None:
    ctx.register_tool(
        name="meeting_sync",
        toolset="meeting-sync",
        handler=meeting_sync,
        schema={
            "name": "meeting_sync",
            "description": (
                "On the owner's explicit request, fetch and queue recent meetings now. "
                "Status returns meeting intake counts and receipts for any requested meeting source IDs."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["fetch", "status"]},
                    "source_ids": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["action"],
                "additionalProperties": False,
            },
        },
    )
