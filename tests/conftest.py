from __future__ import annotations

import json
from collections.abc import Callable
from email.message import Message
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qsl
from urllib.request import Request

import pytest

from hubcore.cli import main
from hubcore.settings import Settings, load


@pytest.fixture(autouse=True)
def isolated_git(monkeypatch: pytest.MonkeyPatch) -> None:
    # Git hooks export repository paths that would redirect the fixtures' nested repositories.
    for name in ("GIT_DIR", "GIT_COMMON_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_PREFIX"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def settings_path(tmp_path: Path) -> Path:
    path = tmp_path / "settings.toml"
    path.write_text(
        f"""[hub]
name = "example"
root = {json.dumps(str(tmp_path / "hub"))}
state = {json.dumps(str(tmp_path / "state"))}
branch = "knowledge"
timezone = "Etc/UTC"
[owner]
name = "Owner Name"
agent = "Agent Name"
[scopes]
names = ["scope-a", "scope-b"]
[scopes.roots]
shared = "The organization"
[layout]
subjects = ["subjects", "people"]
[adapter]
folders = ["inbox"]
""",
        encoding="utf-8",
    )
    return path


@pytest.fixture
def hub(settings_path: Path) -> Settings:
    assert main(["--settings", str(settings_path), "init"]) == 0
    return load(settings_path)


@pytest.fixture
def slack_http(monkeypatch: pytest.MonkeyPatch) -> Callable[..., None]:
    """Serve fixture responses through the real Slack SDK request and paging code."""
    from slack_fixtures import check
    from slack_sdk.web import base_client

    monkeypatch.setattr(base_client, "load_http_proxy_from_env", lambda _logger: None)
    monkeypatch.setattr(base_client, "urlopen", lambda *_a, **_kw: pytest.fail("Unstubbed Slack call"))

    def serve(reply: Callable[..., dict], *, bearer: str | None = None) -> None:
        def urlopen(request: Request, **_options: object) -> SimpleNamespace:
            if bearer is not None:
                check(request.get_header("Authorization"), f"Bearer {bearer}")
            api = request.full_url.rsplit("/", 1)[-1]
            assert request.data is None or isinstance(request.data, bytes)
            body_data = (request.data or b"").decode()
            params = (
                json.loads(body_data)
                if request.get_header("Content-type") == "application/json;charset=utf-8"
                else dict(parse_qsl(body_data))
            )
            payload = {"ok": True, **reply(api, **params)}
            headers = Message()
            headers["Content-Type"] = "application/json"
            body = BytesIO(json.dumps(payload).encode())
            return SimpleNamespace(code=200, headers=headers, read=body.read)

        monkeypatch.setattr(base_client, "urlopen", urlopen)

    return serve


@pytest.fixture
def slack_runtime(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from slack_fixtures import config_at

    from hubhost import slack_fetch

    monkeypatch.setenv("SLACK_USER_TOKEN", "fixture")
    monkeypatch.delenv("SLACK_BOT_TOKEN", raising=False)
    with slack_fetch.fetch_context(config_at(tmp_path)):
        yield
