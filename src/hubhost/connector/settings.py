"""Resolve a connector's section from the hub settings."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from pydantic import AnyHttpUrl

from hubcore.settings import SettingsError, hub_root, read_settings
from hubhost.capture_settings import adapter_table
from hubhost.claude_reports import REPORT_TOOL
from hubhost.connector.gateway import loopback_gateway_url

LOOPBACK = frozenset({"127.0.0.1", "::1", "localhost"})


def resource_origin(resource: str) -> str:
    url = urlsplit(resource)
    if (
        url.scheme != "https"
        or not url.hostname
        or url.path != "/mcp"
        or url.query
        or url.fragment
        or url.username is not None
        or "*" in url.hostname
        or str(AnyHttpUrl(resource)) != resource
    ):
        raise ValueError("Public resource must be a canonical HTTPS URL ending in /mcp")
    return resource.removesuffix("/mcp")


@dataclass(frozen=True)
class AgentSettings:
    profile: str
    api_base_url: str
    api_key_env: str
    delivery_target: str


@dataclass(frozen=True)
class ConnectorSettings:
    agent_name: str
    state_dir: Path
    passphrase_file: Path
    resource_url: str
    bind_host: str
    bind_port: int
    instructions_file: Path
    hub_settings: Path
    served_tools: frozenset[str]
    agent: AgentSettings | None
    report_description: str
    report_scopes: tuple[str, ...] | None

    @property
    def slug(self) -> str:
        return _slug(self.agent_name)

    @property
    def file_prefix(self) -> str:
        return self.slug + "-"


def _slug(name: str) -> str:
    return re.sub(r"[ -]+", "_", name.lower())


def agent_tools(slug: str) -> tuple[str, str, str]:
    return f"ask_{slug}", f"{slug}_result", f"tell_{slug}"


def connector_settings(settings_path: Path) -> ConnectorSettings:
    # The agent tools and OAuth only need the connector table and the hub root for path confinement.
    data = read_settings(settings_path)
    table = adapter_table(data, "connector")

    def value(field: str, kind: type) -> Any:
        item = table.get(field)
        if type(item) is not kind or (isinstance(item, str) and (not item.strip() or not item.isprintable())):
            raise SettingsError(f"[connector] {field}: expected a nonempty {kind.__name__}")
        return item

    def path(field: str) -> Path:
        result = Path(value(field, str)).expanduser()
        if not result.is_absolute():
            raise SettingsError(f"[connector] {field}: expected an absolute path")
        return result

    def names(field: str) -> tuple[str, ...]:
        items = value(field, list)
        if not items or any(not isinstance(item, str) or not item.strip() or not item.isprintable() for item in items):
            raise SettingsError(f"[connector] {field}: expected a nonempty list of names")
        if len(set(items)) != len(items):
            raise SettingsError(f"[connector] {field}: each name must be listed once")
        return tuple(items)

    name = value("agent_name", str)
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9 _-]{0,46}[A-Za-z0-9]|[A-Za-z]", name):
        raise SettingsError(
            "[connector] agent_name: expected a short name using letters, digits, spaces, underscores or dashes"
        )
    defaults = agent_tools(_slug(name))
    served = frozenset(names("served_tools") if "served_tools" in table else defaults)
    if served.difference((*defaults, REPORT_TOOL)):
        raise SettingsError("[connector] served_tools: unknown tool name")

    agent = None
    if served.intersection(defaults):
        profile = value("profile", str)
        key_env = value("api_key_env", str)
        target = value("delivery_target", str)
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", profile):
            raise SettingsError("[connector] profile: expected a Hermes profile name")
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key_env):
            raise SettingsError("[connector] api_key_env: expected an environment variable name")
        if not re.fullmatch(r"[a-z][a-z0-9_-]*:[^\s:][^\s]*", target):
            raise SettingsError("[connector] delivery_target: expected an explicit platform and chat")
        try:
            base_url = loopback_gateway_url(value("api_base_url", str))
        except ValueError:
            raise SettingsError("[connector] api_base_url: expected loopback HTTP with an explicit port") from None
        agent = AgentSettings(profile, base_url, key_env, target)

    state, passphrase = path("state_dir"), path("passphrase_file")
    root = hub_root(data)
    if any(item.resolve().is_relative_to(root) for item in (state, passphrase)):
        raise SettingsError("[connector] state_dir and passphrase_file must be outside the hub root")

    resource = value("resource_url", str)
    try:
        resource_origin(resource)
    except ValueError:
        raise SettingsError("[connector] resource_url: expected a canonical HTTPS URL ending in /mcp") from None
    host, port = value("bind_host", str), value("bind_port", int)
    if host not in LOOPBACK or not 1 <= port <= 65535:
        raise SettingsError("[connector] bind_host and bind_port must specify a loopback listener")
    description = f"File a report in {name}'s hub for one Claude conversation on one day."
    if "report_description" in table:
        description = value("report_description", str)
    return ConnectorSettings(
        name,
        state,
        passphrase,
        resource,
        host,
        port,
        path("instructions_file"),
        settings_path,
        served,
        agent,
        description,
        names("report_scopes") if "report_scopes" in table else None,
    )
