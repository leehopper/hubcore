from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import runpy
import sys
from collections.abc import Callable
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest
from mcp.server.auth.provider import AuthorizationParams
from mcp.shared.auth import OAuthClientInformationFull
from pydantic import AnyUrl
from uvicorn import Server

from hubhost.connector.__main__ import main
from hubhost.connector.audit import AuditEvent, AuditLog
from hubhost.connector.auth import CALLBACK, SCOPE, AuthStore, OAuthProvider
from hubhost.connector.gateway import GatewayClient
from hubhost.connector.passphrase import verify_passphrase, write_passphrase

PHRASE = "synthetic fixture passphrase only"


@pytest.fixture
def config(tmp_path: Path) -> Path:
    settings = tmp_path / "hub.toml"
    settings.write_text(
        f"""
[hub]
name = "fixture"
root = "{tmp_path / "hub"}"
state = "{tmp_path / "state"}"
branch = "main"
timezone = "Etc/UTC"

[owner]
name = "Fixture owner"
agent = "Agent"

[scopes]
names = []

[connector]
profile = "fixture"
agent_name = "Agent"
api_base_url = "http://127.0.0.1:8642/p/fixture"
api_key_env = "FIXTURE_CONNECTOR_API_KEY"
delivery_target = "telegram:12345"
state_dir = "{tmp_path / "connector"}"
passphrase_file = "{tmp_path / "connector/passphrase.json"}"
resource_url = "https://fixture.example/mcp"
bind_host = "127.0.0.1"
bind_port = 8660
instructions_file = "{tmp_path / "instructions.md"}"
"""
    )
    return settings


def test_passphrase_and_controls(
    config: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr("hubhost.connector.passphrase.getpass.getpass", lambda _prompt: PHRASE)
    args = ["--settings", str(config)]
    state = config.parent / "connector"
    phrase = state / "passphrase.json"
    assert main([*args, "--dry-run", "passphrase", "set"]) == 0
    assert main([*args, "--dry-run", "off"]) == 0
    assert not state.exists()
    assert main([*args, "passphrase", "set"]) == 0
    assert state.stat().st_mode & 0o777 == 0o700
    assert phrase.stat().st_mode & 0o777 == 0o600
    assert verify_passphrase(phrase, PHRASE)
    assert not verify_passphrase(phrase, "wrong fixture phrase")
    assert PHRASE not in phrase.read_text()
    assert main([*args, "passphrase", "set"]) == 1
    assert main([*args, "off"]) == 0
    assert (state / "OFF").exists()
    assert main([*args, "on"]) == 0
    assert not (state / "OFF").exists()
    captured = capsys.readouterr()
    assert PHRASE not in captured.out + captured.err


def test_entry_serves_after_gateway_readiness(
    config: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    state = config.parent / "connector"
    write_passphrase(state / "passphrase.json", PHRASE)
    (config.parent / "instructions.md").write_text("A fixture server instruction.")
    monkeypatch.setenv("HUB_SETTINGS", str(config))
    monkeypatch.delenv("FIXTURE_CONNECTOR_API_KEY", raising=False)
    assert main([]) == 1
    assert json.loads(capsys.readouterr().err)["reason"] == "api_key_unavailable"
    monkeypatch.setenv("FIXTURE_CONNECTOR_API_KEY", "fake fixture value")
    order: list[str] = []

    async def healthy(gateway: GatewayClient) -> bool:
        order.append("health")
        assert gateway.base_url == "http://127.0.0.1:8642/p/fixture"
        return True

    async def listen(server: Server) -> None:
        order.append("serve")
        assert server.config.host == "127.0.0.1"
        assert server.config.port == 8660
        assert not server.config.access_log
        assert server.config.forwarded_allow_ips == "127.0.0.1,::1"
        server.started = True

    monkeypatch.setattr(GatewayClient, "health", healthy)
    monkeypatch.setattr(Server, "serve", listen)
    assert main([]) == 0
    assert order == ["health", "serve"]
    assert (state / "agent-audit.jsonl").is_file()


def test_audit_prunes_metadata_after_thirty_days(tmp_path: Path) -> None:
    now = 1_800_000_000
    log = AuditLog(tmp_path / "events.jsonl", lambda: now)
    log.record(AuditEvent(now, "fixture_result", "completed", 110, 0.25, run_id="run-a"))
    now += 30 * 86400 + 1
    log.record(AuditEvent(now, "ask_fixture", "started", 0, 0))
    rows = log.path.read_text().splitlines()
    assert len(rows) == 1
    assert json.loads(rows[0])["tool"] == "ask_fixture"


def test_revoke_all_entry_revokes_active_grants_and_pending_sign_ins(config: Path) -> None:
    state = config.parent / "connector"
    provider = OAuthProvider(AuthStore(state, file_prefix="agent-"), "https://fixture.example/mcp")

    async def exercise() -> None:
        client = OAuthClientInformationFull(
            client_id="fixture-client",
            redirect_uris=[AnyUrl(CALLBACK)],
            token_endpoint_auth_method="none",
            grant_types=["authorization_code", "refresh_token"],
            response_types=["code"],
            scope=SCOPE,
        )
        await provider.register_client(client)
        params = AuthorizationParams(
            state="fixture-state",
            scopes=[SCOPE],
            code_challenge="c" * 43,
            redirect_uri=AnyUrl(CALLBACK),
            redirect_uri_provided_explicitly=True,
            resource=provider.resource,
        )
        url = await provider.authorize(client, params)
        pending = url.split("pending=", 1)[1]
        csrf, oauth_state = provider.login_form(pending)
        redirect = provider.complete_login(pending, csrf, oauth_state)
        code = redirect.split("code=", 1)[1].split("&", 1)[0]
        grant = await provider.load_authorization_code(client, code)
        assert grant is not None
        tokens = await provider.exchange_authorization_code(client, grant)
        await provider.authorize(client, params)
        assert await provider.load_access_token(tokens.access_token) is not None
        assert provider.store.read().pending

        assert main(["--settings", str(config), "revoke-all"]) == 0
        assert await provider.load_access_token(tokens.access_token) is None
        assert await provider.get_client("fixture-client") is None
        stored = provider.store.read()
        assert not stored.grants
        assert not stored.pending

    asyncio.run(exercise())


def test_the_manuals_install_command_brings_every_extra() -> None:
    manual = (Path(__file__).resolve().parents[1] / "docs/manual.md").read_text()
    install = re.search(r"^uv sync (.+)$", manual, re.M)
    assert install is not None
    assert set(re.findall(r"--extra (\w+)", install[1])) == {"capture", "vectors", "host"}


@pytest.fixture
def plugin_launcher(config: Path, monkeypatch: pytest.MonkeyPatch):
    parser = argparse.ArgumentParser()
    handlers: list[Callable[[argparse.Namespace], None]] = []
    secrets: list[str | None] = []
    lookups: list[str] = []
    executed: list[tuple[Path, list[str], dict[str, str]]] = []

    def register(
        *,
        name: str,
        help: str,
        setup_fn: Callable[[argparse.ArgumentParser], None],
        handler_fn: Callable[[argparse.Namespace], None],
    ) -> None:
        assert name == "hub-connector" and help
        setup_fn(parser)
        handlers.append(handler_fn)

    def get_secret(name: str) -> str | None:
        lookups.append(name)
        return secrets.pop(0)

    def execve(path: Path, argv: list[str], env: dict[str, str]) -> None:
        executed.append((path, argv, {name: env[name] for name in env if name == "FIXTURE_CONNECTOR_API_KEY"}))

    scope = ModuleType("agent.secret_scope")
    scope.__dict__["get_secret"] = get_secret
    constants = ModuleType("hermes_constants")
    constants.__dict__["get_hermes_home"] = lambda: config.parent
    monkeypatch.setitem(sys.modules, "agent.secret_scope", scope)
    monkeypatch.setitem(sys.modules, "hermes_constants", constants)
    monkeypatch.setattr(os, "execve", execve)
    monkeypatch.setenv("HUB_CORE", str(config.parent / "checkout"))
    monkeypatch.delenv("HUB_SETTINGS", raising=False)
    entry = config.parent / "checkout/.venv/bin/hub-connector"
    entry.parent.mkdir(parents=True)
    entry.touch(mode=0o700)
    path = Path(__file__).resolve().parents[1] / "profile/plugins/hub-connector/__init__.py"
    runpy.run_path(str(path))["register"](SimpleNamespace(register_cli_command=register))

    def invoke(*args: str) -> None:
        handlers[0](parser.parse_args(args))

    return invoke, secrets, lookups, executed, entry


@pytest.mark.parametrize("credential", [None, "fifteen-chars!!"])
def test_plugin_refuses_missing_and_short_profile_api_keys(plugin_launcher, credential: str | None) -> None:
    invoke, secrets, lookups, executed, _ = plugin_launcher
    secrets.append(credential)
    with pytest.raises(SystemExit, match="usable API_SERVER_KEY"):
        invoke("serve")
    assert lookups == ["API_SERVER_KEY"]
    assert not executed


def test_plugin_dry_run_then_execs_with_the_configured_key_env(
    config: Path, plugin_launcher, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    invoke, secrets, lookups, executed, entry = plugin_launcher
    secrets.extend([PHRASE, PHRASE])
    invoke("serve", "--dry-run")
    assert not executed
    alternate = config.with_name("alternate.toml")
    config.rename(alternate)
    monkeypatch.setenv("HUB_SETTINGS", str(alternate))
    invoke("serve")
    assert lookups == ["API_SERVER_KEY", "API_SERVER_KEY"]
    assert executed == [
        (entry, [str(entry), "--settings", str(alternate), "serve"], {"FIXTURE_CONNECTOR_API_KEY": PHRASE})
    ]
    captured = capsys.readouterr()
    assert PHRASE not in captured.out + captured.err


def test_plugin_launches_a_report_only_connector_without_a_profile_key(config: Path, plugin_launcher) -> None:
    config.write_text(
        "".join(
            line
            for line in config.read_text().splitlines(keepends=True)
            if not line.startswith(("api_key_env", "api_base_url", "delivery_target"))
        )
        + 'served_tools = ["file_claude_report"]\n'
    )
    invoke, _, lookups, executed, entry = plugin_launcher
    invoke("serve", "--dry-run")
    invoke("serve")
    assert not lookups
    assert executed == [(entry, [str(entry), "--settings", str(config), "serve"], {})]
