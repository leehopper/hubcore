"""Bridge the Slack-owning Hermes profile to hubcore chat capture."""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import re
import subprocess
import tomllib
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from agent.secret_scope import get_secret
from hermes_constants import get_hermes_home

if TYPE_CHECKING:
    from hermes_cli.plugins import PluginContext

LOG = logging.getLogger(__name__)
SLACK_ID = re.compile(r"[CGD][A-Z0-9]{5,}")
TIMESTAMP = re.compile(r"\d{10}\.\d{6}")
ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def _settings() -> Path:
    return Path(os.environ.get("HUB_SETTINGS") or Path(get_hermes_home()) / "hub.toml").expanduser()


def _command(settings: Path, *args: str) -> list[str]:
    core = Path(os.environ.get("HUB_CORE") or Path.home() / "hubcore").expanduser()
    return [str(core / ".venv/bin/hub-chat"), "--settings", str(settings), *args]


def _env(settings: Path, *, credentials: bool) -> dict[str, str]:
    env = {name: os.environ[name] for name in ("HOME", "PATH", "TMPDIR", "LANG") if name in os.environ}
    if credentials:
        with settings.open("rb") as stream:
            config = tomllib.load(stream)["slack"]
        for field in ("token_env", "bot_token_env"):
            name = config.get(field)
            if isinstance(name, str) and ENV_NAME.fullmatch(name) and (token := get_secret(name)):
                env[name] = token
    return env


def edited_reply(event: dict | None) -> tuple[str, str] | None:
    if not event or event.get("type") != "message" or event.get("subtype") != "message_changed":
        return None
    message = event.get("message")
    if not isinstance(message, dict) or not message.get("edited"):
        return None
    channel, parent, reply = event.get("channel"), message.get("thread_ts"), message.get("ts")
    if (
        isinstance(channel, str)
        and SLACK_ID.fullmatch(channel)
        and isinstance(parent, str)
        and TIMESTAMP.fullmatch(parent)
        and isinstance(reply, str)
        and TIMESTAMP.fullmatch(reply)
        and reply != parent
    ):
        return channel, parent
    return None


def wire(native: Any, _adapter: Any) -> None:
    settings = _settings()
    if not settings.is_file():
        return
    with settings.open("rb") as stream:
        if "slack" not in tomllib.load(stream):
            return
    active: set[asyncio.Task[bool]] = set()

    async def capture(mode: str, target: tuple[str, str]) -> bool:
        try:
            process = await asyncio.create_subprocess_exec(
                *_command(settings, mode, *target),
                env=_env(settings, credentials=mode == "--refetch-edit"),
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            if await process.wait():
                LOG.warning("Slack edit %s failed for %s/%s", mode, *target)
                return False
        except (OSError, ValueError, KeyError, TypeError):
            LOG.warning("Slack edit %s could not start", mode)
            return False
        return True

    async def edit(event: dict | None, next_: Callable[[], Awaitable[None]]) -> None:
        # Queue the edit before starting the immediate refresh. Slack still dispatches the event.
        try:
            if (target := edited_reply(event)) and await capture("--queue-edit", target):
                task = asyncio.create_task(capture("--refetch-edit", target))
                active.add(task)
                task.add_done_callback(active.discard)
        finally:
            await next_()

    native.use(edit)


def _setup(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--settings", type=Path)
    parser.add_argument("capture_args", nargs=argparse.REMAINDER)


def _run(args: argparse.Namespace) -> None:
    settings = (args.settings or _settings()).expanduser().resolve()
    capture_args = args.capture_args
    if capture_args and capture_args[0] == "--":
        capture_args = capture_args[1:]
    try:
        done = subprocess.run(_command(settings, *capture_args), env=_env(settings, credentials=True), check=False)
    except (OSError, ValueError, KeyError, TypeError):
        raise SystemExit("hub-chat: could not start capture from the Hermes profile") from None
    raise SystemExit(done.returncode)


def register(ctx: PluginContext) -> None:
    ctx.register_platform_handler("slack", wire)
    ctx.register_cli_command(
        name="hub-slack",
        help="Run hubcore Slack chat capture",
        setup_fn=_setup,
        handler_fn=_run,
    )
