from __future__ import annotations

import argparse
import json
import runpy
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

PLUGIN = Path(__file__).resolve().parents[1] / "profile/plugins/hub-wispr/__init__.py"


class PluginContext:
    def __init__(self) -> None:
        self.result: dict[str, Any] = {"ok": True, "structuredContent": {"meetings": []}}
        self.granted = True
        self.calls: list[tuple[str, str, dict, int]] = []
        self.rpc: dict[str, Callable[..., dict]] = {}
        self.cli: dict[str, tuple[Callable, Callable]] = {}

    def call_mcp(self, server: str, tool: str, arguments: dict, *, timeout: int) -> dict:
        self.calls.append((server, tool, arguments, timeout))
        if not self.granted:
            raise PermissionError
        return self.result

    def redact_text(self, error: str, *, force: bool) -> str:
        assert force
        return error.replace("fixture-private-value", "[redacted]")

    def register_rpc(self, name: str, handler: Callable[..., dict]) -> None:
        self.rpc[name] = handler

    def register_cli_command(self, *, name: str, help: str, setup_fn: Callable, handler_fn: Callable) -> None:
        assert help
        self.cli[name] = (setup_fn, handler_fn)


@pytest.fixture
def plugin() -> PluginContext:
    ctx = PluginContext()
    runpy.run_path(str(PLUGIN))["register"](ctx)
    return ctx


def test_rpc_only_calls_the_allowed_wispr_tools_without_a_session(plugin: PluginContext) -> None:
    call = plugin.rpc["wispr.call"]
    search = {"tool": "search_meetings", "args": {"limit": 1}}
    assert call(search, session_id="chat") == {"ok": False, "code": "invalid-request"}
    assert call({**search, "tool": "delete_meeting"}, session_id=None) == {"ok": False, "code": "invalid-request"}
    assert call({**search, "args": []}, session_id=None) == {"ok": False, "code": "invalid-request"}
    assert plugin.calls == []
    assert call(search, session_id=None) == plugin.result
    assert plugin.calls == [("wispr", "search_meetings", {"limit": 1}, 45)]
    plugin.granted = False
    assert call(search, session_id=None) == {"ok": False, "code": "mcp-not-granted"}


@pytest.mark.parametrize(
    ("error", "code"),
    [
        ("OAuth invalid_grant", "auth-required"),
        ("401 Unauthorized", "auth-required"),
        ("re-authentication required", "auth-required"),
        ("429 too many requests", "rate-limited"),
        ("503 upstream unreachable", "mcp-unavailable"),
        ("Unknown option", "tool-error"),
    ],
)
def test_rpc_classifies_and_redacts_mcp_errors(plugin: PluginContext, error: str, code: str) -> None:
    plugin.result = {"ok": False, "error": f"{error}\nfixture-private-value {'a' * 500}"}
    envelope = plugin.rpc["wispr.call"]({"tool": "get_meeting", "args": {}}, session_id=None)
    assert envelope == {"ok": False, "code": code, "error": (error + " [redacted] " + "a" * 500)[:400]}


def test_cli_prints_one_json_envelope(plugin: PluginContext, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    setup, run = plugin.cli["hub-wispr"]
    parser = argparse.ArgumentParser()
    setup(parser)
    monkeypatch.setitem(run.__globals__, "_gateway_call", lambda tool, args: {"ok": True, "result": [tool, args]})
    for arguments, expected in [
        ('{"limit":1}', {"ok": True, "result": ["search_meetings", {"limit": 1}]}),
        ("[]", {"ok": False, "code": "invalid-request"}),
        ("{", {"ok": False, "code": "invalid-request"}),
    ]:
        run(parser.parse_args(["call", "search_meetings", "--args", arguments]))
        captured = capsys.readouterr()
        (line,) = captured.out.splitlines()
        assert captured.err == ""
        assert json.loads(line) == expected
