from __future__ import annotations

import argparse
import importlib.util
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest


def test_hub_run_passes_only_declared_credentials_and_the_minimal_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "profile"
    home.mkdir()
    settings = home / "hub.toml"
    settings.write_text(
        '[adapter]\nroster_token_env = "DECLARED_ONE"\n[[adapter.accounts]]\napi_key_env = "DECLARED_TWO"\n'
        'token_env = "DECLARED_ONE"\nmissing_secret_env = "MISSING"\nother_env = "UNDECLARED"\n'
        'unused_token_env = "$INVALID"\n'
    )
    looked_up = []
    values = {"DECLARED_ONE": "first fixture", "DECLARED_TWO": "second fixture"}

    def lookup(name: str) -> str | None:
        looked_up.append(name)
        return values.get(name)

    monkeypatch.setitem(sys.modules, "agent", ModuleType("agent"))
    monkeypatch.setitem(sys.modules, "agent.secret_scope", SimpleNamespace(get_secret=lookup))
    monkeypatch.setitem(sys.modules, "hermes_constants", SimpleNamespace(get_hermes_home=lambda: home))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PATH", "/fixture/bin")
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    monkeypatch.setenv("LANG", "C")
    monkeypatch.setenv("HERMES_HOME", "/wrong/profile")
    monkeypatch.setenv("UNDECLARED", "ambient fixture")
    monkeypatch.setenv("DECLARED_ONE", "ambient fixture")

    path = Path(__file__).resolve().parents[1] / "profile/plugins/hub-run/__init__.py"
    spec = importlib.util.spec_from_file_location("hub_run_fixture", path)
    assert spec is not None and spec.loader is not None
    plugin = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(plugin)

    calls = []

    def run(argv, *, env, check):
        calls.append((argv, env, check))
        return SimpleNamespace(returncode=42)

    monkeypatch.setattr(plugin, "subprocess", SimpleNamespace(run=run))
    commands = []
    plugin.register(SimpleNamespace(register_cli_command=lambda **command: commands.append(command)))
    (command,) = commands
    assert command["name"] == "hub-run"
    parser = argparse.ArgumentParser()
    command["setup_fn"](parser)
    with pytest.raises(SystemExit) as exit_info:
        command["handler_fn"](parser.parse_args(["capture"]))

    assert exit_info.value.code == 42
    assert looked_up == ["DECLARED_ONE", "DECLARED_TWO", "MISSING"]
    assert calls == [
        (
            ["hub-job", "run", "capture", "--settings", str(settings)],
            {
                "HOME": str(tmp_path),
                "PATH": "/fixture/bin",
                "TMPDIR": str(tmp_path),
                "LANG": "C",
                "HERMES_HOME": str(home),
                **values,
            },
            False,
        )
    ]
