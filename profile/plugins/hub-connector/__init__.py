"""Launch the hub connector, passing the Hermes profile's API key for agent tools."""

from __future__ import annotations

import argparse
import os
import re
import tomllib
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from hermes_cli.plugins import PluginContext


def _setup(parser: argparse.ArgumentParser) -> None:
    commands = parser.add_subparsers(dest="action", required=True)
    serve = commands.add_parser("serve", help="Serve the profile's hub connector")
    serve.add_argument("--dry-run", action="store_true")


def _serve(args: argparse.Namespace) -> None:
    from hermes_constants import get_hermes_home

    settings = Path(os.environ.get("HUB_SETTINGS") or get_hermes_home() / "hub.toml").expanduser().absolute()
    checkout = Path(os.environ.get("HUB_CORE") or Path.home() / "hubcore").expanduser().absolute()
    entry = checkout / ".venv/bin/hub-connector"
    try:
        with settings.open("rb") as stream:
            connector = tomllib.load(stream)["connector"]
        if not isinstance(connector, dict):
            raise ValueError
        report_only = connector.get("served_tools") == ["file_claude_report"]
    except (OSError, ValueError, KeyError, TypeError):
        raise SystemExit("hub-connector: cannot read [connector] from hub settings") from None
    if not entry.is_file() or not os.access(entry, os.X_OK):
        raise SystemExit("hub-connector: hubcore's .venv/bin/hub-connector is unavailable")

    # Hermes' own interpreter settings would make hubcore's venv import Hermes' packages.
    kept = ("HOME", "PATH", "USER", "LOGNAME", "LANG", "LC_ALL", "LC_CTYPE", "TMPDIR")
    env = {name: os.environ[name] for name in kept if name in os.environ}
    if not report_only:
        from agent.secret_scope import get_secret

        key_env = connector.get("api_key_env")
        if not isinstance(key_env, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key_env):
            raise SystemExit("hub-connector: [connector] api_key_env must name an environment variable")
        key = get_secret("API_SERVER_KEY") or ""
        if len(key) < 16 or not key.isascii() or not key.isprintable() or key != key.strip():
            raise SystemExit("hub-connector: the Hermes profile needs a usable API_SERVER_KEY")
        env[key_env] = key
    if args.dry_run:
        return
    try:
        os.execve(entry, [str(entry), "--settings", str(settings), "serve"], env)
    except OSError:
        raise SystemExit("hub-connector: could not execute the hubcore connector") from None


def register(ctx: PluginContext) -> None:
    ctx.register_cli_command(
        name="hub-connector",
        help="Serve the selected profile's hub connector",
        setup_fn=_setup,
        handler_fn=_serve,
    )
