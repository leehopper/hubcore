"""Exercise the runtime bridge with a fake Hermes scope and child processes."""

from __future__ import annotations

import asyncio
import importlib.util
import subprocess
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

PROFILE = Path(__file__).resolve().parents[1] / "profile"


def installed_plugin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    agent = ModuleType("agent")
    secret = ModuleType("agent.secret_scope")
    constants = ModuleType("hermes_constants")
    refs = {"FIXTURE_SLACK_USER": "fixture-user", "FIXTURE_SLACK_BOT": "fixture-bot"}
    setattr(secret, "get_secret", refs.get)  # noqa: B010  # Populate a runtime stub.
    setattr(constants, "get_hermes_home", lambda: tmp_path)  # noqa: B010  # Populate a runtime stub.
    monkeypatch.setitem(sys.modules, "agent", agent)
    monkeypatch.setitem(sys.modules, "agent.secret_scope", secret)
    monkeypatch.setitem(sys.modules, "hermes_constants", constants)
    monkeypatch.delenv("HUB_SETTINGS", raising=False)
    monkeypatch.setenv("HUB_CORE", str(tmp_path))
    (tmp_path / "hub.toml").write_text(
        '[slack]\ntoken_env = "FIXTURE_SLACK_USER"\nbot_token_env = "FIXTURE_SLACK_BOT"\n'
    )
    spec = importlib.util.spec_from_file_location("hub_slack_fixture", PROFILE / "plugins/hub-slack/__init__.py")
    assert spec is not None and spec.loader is not None
    plugin = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(plugin)
    return plugin


def test_gateway_queues_reply_before_requesting_refresh(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin = installed_plugin(tmp_path, monkeypatch)
    calls = []
    acks = []
    parent, reply = "1767370000.000100", "1767370001.000100"

    async def launch(*argv, **kw):
        calls.append((argv[-3:], {name: value for name, value in kw["env"].items() if name.startswith("FIXTURE_")}))

        async def wait() -> int:
            return 0

        return SimpleNamespace(wait=wait)

    async def acknowledge() -> None:
        acks.append(True)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", launch)
    handlers = []
    plugin.wire(SimpleNamespace(use=handlers.append), None)
    (edit,) = handlers
    event = {
        "type": "message",
        "subtype": "message_changed",
        "channel": "CBEDS01",
        "message": {"ts": reply, "thread_ts": parent, "edited": True},
    }

    async def dispatch() -> None:
        await edit(event, acknowledge)
        await asyncio.sleep(0)
        await edit({**event, "message": {**event["message"], "ts": parent}}, acknowledge)

    asyncio.run(dispatch())

    assert len(acks) == 2
    assert calls == [
        (("--queue-edit", "CBEDS01", parent), {}),
        (
            ("--refetch-edit", "CBEDS01", parent),
            {"FIXTURE_SLACK_USER": "fixture-user", "FIXTURE_SLACK_BOT": "fixture-bot"},
        ),
    ]


def test_launcher_selects_the_profile(tmp_path: Path) -> None:
    home = tmp_path / "profiles" / "fixture-profile"
    (home / "scripts").mkdir(parents=True)
    launcher = home / "scripts/hub-chat.sh"
    launcher.write_bytes((PROFILE / "scripts" / launcher.name).read_bytes())
    stub = tmp_path / "hermes"
    stub.write_text("#!/bin/sh\nprintf '%s\\n' \"$@\"\n")
    stub.chmod(0o755)
    done = subprocess.run(
        ["bash", str(launcher), "--dry-run"],
        env={"HERMES_BIN": str(stub), "HUB_CORE": str(tmp_path), "PATH": "/usr/bin:/bin"},
        capture_output=True,
        text=True,
        check=True,
    )
    assert done.stdout.splitlines() == [
        "-p",
        "fixture-profile",
        "hub-slack",
        "--settings",
        str(home / "hub.toml"),
        "--",
        "--dry-run",
    ]
