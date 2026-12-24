"""Run a hub job with the selected profile's declared credentials."""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import tempfile
import tomllib
from collections.abc import Iterator
from pathlib import Path
from typing import TYPE_CHECKING

from agent.secret_scope import get_secret
from hermes_constants import get_hermes_home

if TYPE_CHECKING:
    from hermes_cli.plugins import PluginContext

SECRET_FIELD = re.compile(r"(?:^|_)(?:token|key|secret|password)_env$")
ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def _secret_names(config: object) -> Iterator[str]:
    if isinstance(config, dict):
        for field, value in config.items():
            if SECRET_FIELD.search(field) and isinstance(value, str) and ENV_NAME.fullmatch(value):
                yield value
            yield from _secret_names(value)
    elif isinstance(config, list):
        for item in config:
            yield from _secret_names(item)


def _setup(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("job")
    parser.add_argument("--settings", type=Path)


def _run(args: argparse.Namespace) -> None:
    home = Path(get_hermes_home())
    settings = (args.settings or home / "hub.toml").expanduser().resolve()
    env = {
        "HOME": str(Path.home()),
        "PATH": os.environ.get("PATH", os.defpath),
        "TMPDIR": os.environ.get("TMPDIR") or tempfile.gettempdir(),
        "LANG": os.environ.get("LANG", "en_US.UTF-8"),
        "HERMES_HOME": str(home),
    }
    try:
        with settings.open("rb") as stream:
            names = set(_secret_names(tomllib.load(stream)))
        for name in sorted(names - env.keys()):
            if value := get_secret(name):
                env[name] = value
        done = subprocess.run(["hub-job", "run", args.job, "--settings", str(settings)], env=env, check=False)
    except (OSError, ValueError) as error:
        raise SystemExit(f"hub-run: {error}") from None
    raise SystemExit(done.returncode)


def register(ctx: PluginContext) -> None:
    ctx.register_cli_command(
        name="hub-run",
        help="Run a scheduled hub job with the profile's credentials",
        setup_fn=_setup,
        handler_fn=_run,
    )
