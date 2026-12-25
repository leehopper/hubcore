from __future__ import annotations

import asyncio
import base64
import hashlib
import html
import json
import re
import threading
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx2 as httpx
import pytest
from mcp.server.auth.provider import RegistrationError
from mcp.shared.auth import OAuthClientInformationFull
from pydantic import AnyUrl
from starlette.applications import Starlette
from uvicorn import Server

from hubcore.cli import main as hub_main
from hubcore.rundown_report import parse_report
from hubcore.settings import load
from hubhost.connector.__main__ import listener_config
from hubhost.connector.__main__ import main as connector_main
from hubhost.connector.audit import AuditLog
from hubhost.connector.auth import CALLBACK, SCOPE, AuthStore, OAuthProvider, ResourceVerifier
from hubhost.connector.delivery import HermesDelivery
from hubhost.connector.gateway import GatewayClient, RunAuthor
from hubhost.connector.http import oauth_server, streamable_app
from hubhost.connector.passphrase import write_passphrase
from hubhost.connector.runs import ResultFields, RunLimits, RunManager, RunStore
from hubhost.connector.server import create_connector
from hubhost.connector.settings import connector_settings

RESOURCE = "https://fixture.example:8443/mcp"
PHRASE = "a synthetic fixture passphrase"
VERIFIER = "fixture-verifier-with-at-least-forty-three-characters"
CHALLENGE = base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest()).decode().rstrip("=")


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@dataclass
class Clock:
    now: float

    def __call__(self) -> float:
        return self.now


@dataclass
class Harness:
    client: httpx.AsyncClient
    provider: OAuthProvider
    clock: Clock
    state: Path

    async def sign_in(self) -> str:
        self.clock.now += 2
        client_id = (await self.register()).json()["client_id"]
        return (await self.token(client_id, await self.code(client_id))).json()["access_token"]

    async def mcp(self, token: str | None, method: str, params: dict[str, Any] | None = None) -> httpx.Response:
        request: dict[str, Any] = {"jsonrpc": "2.0", "id": 1, "method": method}
        if params is not None:
            request["params"] = params
        headers = {"Accept": "application/json, text/event-stream"}
        if token is not None:
            headers["Authorization"] = "Bearer " + token
        return await self.client.post(
            "/mcp",
            headers=headers,
            json=request,
        )

    async def call(self, token: str, tool: str, **arguments: Any) -> dict[str, Any]:
        response = await self.mcp(token, "tools/call", {"name": tool, "arguments": arguments})
        assert response.status_code == 200, response.text
        result = response.json()["result"]
        assert not result.get("isError"), result
        return result["structuredContent"]

    async def register(self, **overrides: object) -> httpx.Response:
        return await self.client.post(
            "/register",
            json={
                "redirect_uris": [CALLBACK],
                "token_endpoint_auth_method": "none",
                "grant_types": ["authorization_code", "refresh_token"],
                "response_types": ["code"],
                "scope": SCOPE,
                **overrides,
            },
        )

    async def begin(self, registered_id: str, **overrides: str) -> tuple[httpx.Response, dict[str, str]]:
        auth = await self.client.get(
            "/authorize",
            params={
                "client_id": registered_id,
                "response_type": "code",
                "redirect_uri": CALLBACK,
                "scope": SCOPE,
                "state": "fixture-state",
                "code_challenge": CHALLENGE,
                "code_challenge_method": "S256",
                "resource": RESOURCE,
                **overrides,
            },
        )
        if auth.status_code != 302:
            return auth, {}
        page = await self.client.get(auth.headers["location"])
        fields = {k: html.unescape(v) for k, v in re.findall(r'name="([^"]+)" value="([^"]*)"', page.text)}
        return page, fields

    async def code(self, client_id: str) -> str:
        page, fields = await self.begin(client_id)
        assert page.status_code == 200
        login = await self.client.post("/login", data={**fields, "passphrase": PHRASE})
        assert login.status_code == 302
        callback = urlsplit(login.headers["location"])
        assert callback.scheme + "://" + callback.netloc + callback.path == CALLBACK
        assert parse_qs(callback.query)["state"] == ["fixture-state"]
        return parse_qs(callback.query)["code"][0]

    async def token(self, client_id: str, code: str, **overrides: str) -> httpx.Response:
        return await self.client.post(
            "/token",
            data={
                "grant_type": "authorization_code",
                "client_id": client_id,
                "code": code,
                "redirect_uri": CALLBACK,
                "code_verifier": VERIFIER,
                "resource": RESOURCE,
                **overrides,
            },
        )

    async def refresh(self, client_id: str, refresh: str, **overrides: str) -> httpx.Response:
        return await self.client.post(
            "/token",
            data={
                "grant_type": "refresh_token",
                "client_id": client_id,
                "refresh_token": refresh,
                "resource": RESOURCE,
                **overrides,
            },
        )


@pytest.fixture
async def oauth(tmp_path: Path):
    state = tmp_path / "state"
    passphrase = state / "test-passphrase.json"
    write_passphrase(passphrase, PHRASE)
    clock = Clock(time.time())
    provider = OAuthProvider(AuthStore(state, clock), RESOURCE)
    server = oauth_server("Agent", "Fixture server instructions", provider, passphrase, cookie_prefix="fixture")
    app = streamable_app(server, provider, host="127.0.0.1", port=8660)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url=provider.origin) as client,
    ):
        yield Harness(client, provider, clock, state)


@pytest.mark.anyio
async def test_headless_oauth_login_rotation_revocation_and_metadata(oauth: Harness) -> None:
    denied = await oauth.client.post("/mcp", json={})
    assert denied.status_code == 401
    assert "resource_metadata=" in denied.headers["www-authenticate"]
    metadata = await oauth.client.get("/.well-known/oauth-protected-resource/mcp")
    assert metadata.json()["resource"] == RESOURCE
    registered = await oauth.register()
    assert registered.status_code == 201
    client_id = registered.json()["client_id"]
    code = await oauth.code(client_id)
    token = await oauth.token(client_id, code)
    assert token.status_code == 200
    access, refresh = token.json()["access_token"], token.json()["refresh_token"]
    assert await oauth.provider.load_access_token(access) is not None
    replay = await oauth.token(client_id, code)
    assert replay.json()["error"] == "invalid_grant"
    rotated = await oauth.refresh(client_id, refresh)
    assert rotated.status_code == 200
    assert rotated.json()["refresh_token"] != refresh
    assert (await oauth.refresh(client_id, refresh)).json()["error"] == "invalid_grant"
    revoked = await oauth.client.post(
        "/revoke",
        data={"client_id": client_id, "client_secret": "", "token": rotated.json()["access_token"]},
    )
    assert revoked.status_code == 200
    assert await oauth.provider.load_access_token(rotated.json()["access_token"]) is None
    assert (await oauth.refresh(client_id, rotated.json()["refresh_token"])).json()["error"] == "invalid_grant"


@pytest.mark.anyio
async def test_code_bound_resource_survives_wrong_token_and_refresh_resource(
    oauth: Harness,
) -> None:
    client_id = (await oauth.register()).json()["client_id"]
    code = await oauth.code(client_id)
    wrong_resource = "https://other.example/mcp"
    issued = await oauth.token(client_id, code, resource=wrong_resource)
    assert issued.status_code == 200
    token = issued.json()["access_token"]
    bound = await ResourceVerifier(oauth.provider, RESOURCE).verify_token(token)
    assert (bound.resource if bound else None) == RESOURCE
    assert await ResourceVerifier(oauth.provider, wrong_resource).verify_token(token) is None
    refreshed = await oauth.refresh(client_id, issued.json()["refresh_token"], resource=wrong_resource)
    bound = await oauth.provider.load_access_token(refreshed.json()["access_token"])
    assert (bound.resource if bound else None) == RESOURCE
    assert await ResourceVerifier(oauth.provider, wrong_resource).verify_token(refreshed.json()["access_token"]) is None


@pytest.mark.anyio
async def test_bad_redirect_unknown_client_resource_and_state(oauth: Harness) -> None:
    bad = await oauth.register(redirect_uris=["https://attacker.example/callback"])
    assert bad.status_code == 400
    client_id = (await oauth.register()).json()["client_id"]
    for overrides in (
        {"resource": "https://other.example/mcp"},
        {"client_id": "unknown"},
        {"state": ""},
    ):
        response, fields = await oauth.begin(client_id, **overrides)
        assert response.status_code != 200
        assert fields == {}
    _, fields = await oauth.begin(client_id)
    bad_state = await oauth.client.post("/login", data={**fields, "state": "tampered", "passphrase": PHRASE})
    assert bad_state.status_code == 400
    bad_csrf = await oauth.client.post("/login", data={**fields, "csrf": "tampered", "passphrase": PHRASE})
    assert bad_csrf.status_code == 400


@pytest.mark.anyio
async def test_bad_verifier_expired_code_and_unknown_token_client(oauth: Harness) -> None:
    client_id = (await oauth.register()).json()["client_id"]
    code = await oauth.code(client_id)
    bad = await oauth.token(client_id, code, code_verifier="wrong")
    assert bad.json()["error"] == "invalid_grant"
    assert (await oauth.token("unknown", code)).status_code == 401
    oauth.clock.now += 121
    assert (await oauth.token(client_id, code)).json()["error"] == "invalid_grant"


@pytest.mark.anyio
async def test_a_sign_out_while_the_connector_is_off_still_holds_once_it_is_on(oauth: Harness) -> None:
    client_id = (await oauth.register()).json()["client_id"]
    token = (await oauth.token(client_id, await oauth.code(client_id))).json()
    switch = oauth.state / "OFF"
    switch.touch()
    assert (await oauth.refresh(client_id, token["access_token"])).json()["error"] == "invalid_grant"
    revoked = await oauth.client.post(
        "/revoke", data={"client_id": client_id, "client_secret": "", "token": token["access_token"]}
    )
    assert revoked.status_code == 200
    switch.unlink()
    assert await oauth.provider.load_access_token(token["access_token"]) is None
    assert (await oauth.refresh(client_id, token["refresh_token"])).json()["error"] == "invalid_grant"


@pytest.mark.anyio
async def test_a_replaced_refresh_token_used_again_is_logged_and_the_sign_in_stays(
    oauth: Harness, caplog: pytest.LogCaptureFixture
) -> None:
    client_id = (await oauth.register()).json()["client_id"]
    first = (await oauth.token(client_id, await oauth.code(client_id))).json()["refresh_token"]
    current = (await oauth.refresh(client_id, first)).json()["refresh_token"]
    oauth.clock.now += 5
    assert not caplog.records
    assert (await oauth.refresh(client_id, first)).json()["error"] == "invalid_grant"
    (record,) = caplog.records
    assert "after 5 seconds" in record.getMessage()
    assert client_id not in record.getMessage()
    assert first not in record.getMessage()
    assert (await oauth.refresh(client_id, current)).status_code == 200


@pytest.mark.anyio
async def test_restart_persistence_and_hash_only_state(oauth: Harness) -> None:
    client_id = (await oauth.register()).json()["client_id"]
    token = (await oauth.token(client_id, await oauth.code(client_id))).json()
    restarted = OAuthProvider(AuthStore(oauth.state, oauth.clock), RESOURCE)
    assert await restarted.load_access_token(token["access_token"]) is not None
    assert await restarted.get_client(client_id) is not None
    path = oauth.state / "auth-state.json"
    stored = path.read_text()
    for secret in (client_id, token["access_token"], token["refresh_token"], PHRASE):
        assert secret not in stored
    assert path.stat().st_mode & 511 == 384
    assert path.parent.stat().st_mode & 511 == 448
    restarted.store.revoke_all()
    assert await restarted.load_access_token(token["access_token"]) is None


@pytest.mark.anyio
async def test_login_backoff_recovers_and_never_reaches_another_source(oauth: Harness) -> None:
    client_id = (await oauth.register()).json()["client_id"]
    _, fields = await oauth.begin(client_id)
    bad = await oauth.client.post("/login", data={**fields, "passphrase": "wrong fixture"})
    assert bad.status_code == 401
    delayed = await oauth.client.post("/login", data={**fields, "passphrase": PHRASE})
    assert delayed.status_code == 429
    oauth.clock.now += 2
    login = await oauth.client.post("/login", data={**fields, "passphrase": PHRASE})
    assert login.status_code == 302
    for index in range(30):
        oauth.provider.store.login_attempt(f"192.0.2.{index}", success=False)
    assert oauth.provider.store.login_allowed("192.0.2.50")
    # One IPv6 caller holds a whole /64, so its addresses share a slot.
    oauth.provider.store.login_attempt("2001:db8::1", success=False)
    assert not oauth.provider.store.login_allowed("2001:db8::ffff")
    assert oauth.provider.store.login_allowed("2001:db8:0:1::1")


@pytest.mark.anyio
async def test_dcr_cap_rate_limit_and_unused_client_pruning(oauth: Harness) -> None:
    client = OAuthClientInformationFull(
        client_id="fixture-client",
        redirect_uris=[AnyUrl(CALLBACK)],
        token_endpoint_auth_method="none",
        grant_types=["authorization_code", "refresh_token"],
        response_types=["code"],
        scope=SCOPE,
    )
    for index in range(100):
        await oauth.provider.register_client(client.model_copy(update={"client_id": f"fixture-{index}"}))
    with oauth.provider.store.transaction() as state:
        for record in state.clients.values():
            record.last_used += 1
    with pytest.raises(RegistrationError):
        await oauth.provider.register_client(client.model_copy(update={"client_id": "over-cap"}))
    oauth.clock.now += 30 * 86400 + 2
    await oauth.provider.register_client(client.model_copy(update={"client_id": "after-expiry"}))
    for _ in range(5):
        assert (await oauth.register()).status_code == 201
    assert (await oauth.register()).status_code == 429
    oauth.clock.now += 61
    assert (await oauth.register()).status_code == 201


def test_login_reserves_hash_work_before_another_attempt(tmp_path: Path) -> None:
    clock = Clock(time.time())
    store = AuthStore(tmp_path / "state", clock)
    assert store.login_allowed("fixture-source")
    assert not store.login_allowed("fixture-source")
    clock.now += 2
    assert store.login_allowed("fixture-source")
    store.login_attempt("fixture-source", success=True)
    assert store.login_allowed("fixture-source")


@pytest.mark.anyio
async def test_registration_evicts_oldest_unsigned_client_and_revoke_all_recovers(
    oauth: Harness,
) -> None:
    signed = (await oauth.register()).json()["client_id"]
    oauth.clock.now += 1
    await oauth.code(signed)
    unsigned = []
    for _ in range(99):
        oauth.clock.now += 61
        unsigned.append((await oauth.register()).json()["client_id"])
    oauth.clock.now += 61
    replacement = await oauth.register()
    assert replacement.status_code == 201
    assert await oauth.provider.get_client(unsigned[0]) is None
    for client_id in [signed, *unsigned[1:], replacement.json()["client_id"]]:
        assert await oauth.provider.get_client(client_id) is not None
    oauth.provider.store.revoke_all()
    for client_id in [signed, *unsigned[1:], replacement.json()["client_id"]]:
        assert await oauth.provider.get_client(client_id) is None
    assert (await oauth.register()).status_code == 201


@pytest.mark.anyio
async def test_a_clients_sign_ins_push_out_only_its_own(oauth: Harness) -> None:
    owner = (await oauth.register()).json()["client_id"]
    _, fields = await oauth.begin(owner)
    pending = []
    for _ in range(21):
        oauth.clock.now += 13
        stranger = (await oauth.register()).json()["client_id"]
        pending.append([(await oauth.begin(stranger))[1]["pending"] for _ in range(6)])
    for first, *rest in pending:
        with pytest.raises(ValueError):
            oauth.provider.login_form(first)
        assert all(oauth.provider.login_form(kept)[1] == "fixture-state" for kept in rest)
    assert oauth.provider.login_form(fields["pending"])[1] == "fixture-state"


@pytest.mark.anyio
async def test_nothing_a_stranger_registers_reaches_the_stored_state(oauth: Harness) -> None:
    nested: list[object] = []
    for _ in range(190):
        nested = [nested]
    accepted = await oauth.register(jwks=nested, client_name="n" * 900_000, contacts=["c" * 1000])
    assert accepted.status_code == 201
    client_id = accepted.json()["client_id"]
    assert (await oauth.begin(client_id))[0].status_code == 200
    refused, _ = await oauth.begin(client_id, code_challenge="c" * 10_000)
    assert "error=invalid_request" in refused.headers.get("location", "") or refused.status_code == 400
    assert oauth.provider.store.path.stat().st_size < 5_000


@pytest.mark.anyio
async def test_a_request_that_only_reads_leaves_the_state_file_alone(oauth: Harness) -> None:
    token = await oauth.sign_in()
    before = oauth.provider.store.path.stat().st_ino
    assert await oauth.provider.load_access_token(token) is not None
    assert (await oauth.mcp("junk", "tools/list")).status_code == 401
    assert oauth.provider.store.path.stat().st_ino == before


@pytest.mark.anyio
async def test_a_sign_in_from_the_version_before_still_works(oauth: Harness) -> None:
    client_id = (await oauth.register()).json()["client_id"]
    token = (await oauth.token(client_id, await oauth.code(client_id))).json()
    code = await oauth.code(client_id)
    path = oauth.provider.store.path
    state = json.loads(path.read_text()) | {"failures": [1.0], "cooldown_until": 0}
    for record in state["clients"].values():
        record["metadata"] = {
            "redirect_uris": [CALLBACK],
            "token_endpoint_auth_method": "none",
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "scope": SCOPE,
            "client_name": "Claude",
            "jwks": None,
        }
    path.write_text(json.dumps(state))
    assert await oauth.provider.load_access_token(token["access_token"]) is not None
    assert (await oauth.token(client_id, code)).status_code == 200
    assert (await oauth.refresh(client_id, token["refresh_token"])).status_code == 200


@pytest.mark.anyio
async def test_the_tunnels_callers_are_told_apart(oauth: Harness) -> None:
    app: Any = oauth.client._transport.app  # type: ignore[attr-defined]
    config = listener_config(app, "127.0.0.1", 8660)
    config.load()
    served: Any = config.loaded_app
    transport = httpx.ASGITransport(served, client=("127.0.0.1", 1))
    async with httpx.AsyncClient(transport=transport, base_url=oauth.provider.origin) as client:
        body = {"redirect_uris": [CALLBACK], "token_endpoint_auth_method": "none"}
        statuses = [
            (await client.post("/register", json=body, headers={"X-Forwarded-For": "192.0.2.1"})).status_code
            for _ in range(6)
        ]
        forged = await client.post("/register", json=body, headers={"X-Forwarded-For": "192.0.2.9, 192.0.2.1"})
        other = await client.post("/register", json=body, headers={"X-Forwarded-For": "192.0.2.2"})
    assert statuses == [201] * 5 + [429]
    assert forged.status_code == 429
    assert other.status_code == 201


@pytest.mark.anyio
async def test_client_following_the_metadata_registers_as_a_public_client(oauth: Harness) -> None:
    metadata = (await oauth.client.get("/.well-known/oauth-authorization-server")).json()
    methods = metadata["token_endpoint_auth_methods_supported"]
    assert methods == ["none"]
    assert (await oauth.register(token_endpoint_auth_method=methods[0])).status_code == 201


@pytest.mark.anyio
async def test_sign_in_page_lets_the_browser_follow_the_redirect_to_claude(
    oauth: Harness,
) -> None:
    client_id = (await oauth.register()).json()["client_id"]
    page, _ = await oauth.begin(client_id)
    policy = page.headers["content-security-policy"]
    form_action = next(d for d in policy.split(";") if d.strip().startswith("form-action"))
    callback_origin = "https://" + urlsplit(CALLBACK).netloc
    assert callback_origin in form_action.split()


@pytest.mark.anyio
@pytest.mark.parametrize("corruption", ["{", "{}", "wrong_type", "world_readable"])
async def test_malformed_oauth_state_refuses_a_previously_valid_token(oauth: Harness, corruption: str) -> None:
    client_id = (await oauth.register()).json()["client_id"]
    token = (await oauth.token(client_id, await oauth.code(client_id))).json()["access_token"]
    path = oauth.provider.store.path
    if corruption == "world_readable":
        path.chmod(0o644)
    elif corruption == "wrong_type":
        state = json.loads(path.read_text())
        state["clients"] = [False]
        path.write_text(json.dumps(state))
    else:
        path.write_text(corruption)
    response = await oauth.client.post("/mcp", headers={"Authorization": "Bearer " + token}, json={})
    assert response.status_code == 401
    assert (await oauth.register()).status_code == 503


@pytest.mark.anyio
async def test_wrong_host_origin_and_post_length_are_refused(oauth: Harness) -> None:
    response = await oauth.client.get("/.well-known/oauth-authorization-server", headers={"Host": "other.example"})
    assert response.status_code == 400
    for framing in ({"Content-Length": str(2**20 + 1)}, {"Content-Length": "2", "Transfer-Encoding": "chunked"}):
        response = await oauth.client.post("/login", headers=framing, content=b"")
        assert response.status_code == 413
    client_id = (await oauth.register()).json()["client_id"]
    token = (await oauth.token(client_id, await oauth.code(client_id))).json()["access_token"]
    response = await oauth.client.post(
        "/mcp",
        headers={
            "Authorization": "Bearer " + token,
            "Origin": "https://other.example",
            "Accept": "application/json, text/event-stream",
        },
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
    )
    assert response.status_code == 403


@dataclass
class FakeGateway:
    phase: str = "running"
    answer: str = "The fixture answer."
    healthy: bool = True
    pending_controls: list[dict[str, str]] = field(default_factory=list)
    submitted: list[httpx.Request] = field(default_factory=list)
    stopped: list[str] = field(default_factory=list)

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"] == "Bearer " + "fixture-gateway-value"
        if request.url.path == "/p/fixture/api/jobs":
            assert request.url.params["include_disabled"] == "true"
            return httpx.Response(200, json={"jobs": []}) if self.healthy else httpx.Response(503)
        assert request.url.path.startswith("/p/fixture/v1/runs")
        if request.url.path == "/p/fixture/v1/runs":
            self.submitted.append(request)
            return httpx.Response(202, json={"run_id": f"native_{len(self.submitted)}", "status": "queued"})
        run_id = request.url.path.split("/")[5]
        if request.method == "POST":
            assert request.url.path.endswith("/stop")
            self.stopped.append(run_id)
            return httpx.Response(200, json={"run_id": run_id, "status": "cancelled"})
        return httpx.Response(
            200,
            json={
                "run_id": run_id,
                "status": self.phase,
                "output": self.answer if self.phase == "completed" else "",
                "pending_controls": self.pending_controls,
            },
        )


@dataclass
class FakeProcess:
    payload: dict[str, Any]
    returncode: int | None = None

    async def communicate(self) -> tuple[bytes, bytes]:
        self.returncode = 0 if self.payload.get("success") is True else 1
        return json.dumps(self.payload).encode(), b""


@dataclass
class ConnectorHarness:
    oauth: Harness
    runs: RunManager
    gateway: FakeGateway
    sends: list[tuple[str, ...]]
    send_receipts: list[dict[str, Any]]
    run_clock: Clock
    audit: AuditLog

    async def settled(self, token: str, run_id: str, delivery_status: str) -> dict[str, Any]:
        async with asyncio.timeout(3):
            while True:
                result = await self.oauth.call(token, "agent_result", run_id=run_id)
                if result["delivery_status"] == delivery_status:
                    return result
                await asyncio.sleep(0.03)


def connector_config(settings_path: Path, agent: str, tool_settings: str) -> None:
    state = settings_path.parent / "connector"
    with settings_path.open("a") as stream:
        stream.write(f"""
[connector]
agent_name = "{agent}"
state_dir = "{state}"
passphrase_file = "{state / "test-passphrase.json"}"
resource_url = "{RESOURCE}"
bind_host = "127.0.0.1"
bind_port = 8660
instructions_file = "{settings_path.parent / "instructions.md"}"
{tool_settings}
""")


@pytest.fixture
async def connector(settings_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest):
    name, selection = getattr(request, "param", ("Agent", ""))
    connector_config(
        settings_path,
        name,
        """
profile = "fixture"
api_base_url = "http://127.0.0.1:8642/p/fixture"
api_key_env = "FIXTURE_API_KEY"
delivery_target = "telegram:12345"
"""
        + selection,
    )
    settings = connector_settings(settings_path)
    agent = settings.agent
    assert agent is not None
    state = settings.state_dir
    write_passphrase(settings.passphrase_file, PHRASE)
    clock = Clock(time.time())
    provider = OAuthProvider(AuthStore(state, clock, file_prefix=settings.file_prefix), RESOURCE)
    backend = FakeGateway()
    sent: list[tuple[str, ...]] = []
    receipts: list[dict[str, Any]] = []

    async def send(*args: str, **_kwargs: Any) -> FakeProcess:
        sent.append(args)
        payload = receipts.pop(0) if receipts else {"success": True, "mirrored": True, "message_id": "message-1"}
        return FakeProcess(payload)

    monkeypatch.setattr("hubhost.connector.delivery.asyncio.create_subprocess_exec", send)
    run_clock = Clock(0)
    audit = AuditLog(state / "test-audit.jsonl")
    async with httpx.AsyncClient(transport=httpx.MockTransport(backend)) as gateway_http:
        gateway = GatewayClient(
            gateway_http,
            agent.api_base_url,
            "fixture-gateway-value",
            origin="fixture-connector",
            author=RunAuthor("fixture-connector", "Claude"),
            run_prefix=settings.file_prefix,
        )
        runs = RunManager(
            RunStore(state, lambda: time.time() + run_clock.now, run_prefix=settings.file_prefix),
            gateway,
            RunLimits(wait_seconds=0.08, poll_seconds=0.005, delivery_poll_seconds=0.005),
            HermesDelivery(agent.profile, agent.delivery_target),
            result_fields=ResultFields(f"{settings.slug}_result", "message_id"),
        )
        app = create_connector(settings, "Fixture instructions from disk.", provider, runs, audit)
        try:
            async with (
                app.router.lifespan_context(app),
                httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url=provider.origin) as client,
            ):
                yield ConnectorHarness(
                    Harness(client, provider, clock, state), runs, backend, sent, receipts, run_clock, audit
                )
        finally:
            await runs.close()


@pytest.mark.anyio
@pytest.mark.parametrize("connector", [("Garden", "")], indirect=True)
async def test_default_connector_serves_only_its_agent_tools(connector: ConnectorHarness) -> None:
    token = await connector.oauth.sign_in()
    listed = await connector.oauth.mcp(token, "tools/list")
    assert {tool["name"] for tool in listed.json()["result"]["tools"]} == {"ask_garden", "garden_result", "tell_garden"}
    report = await connector.oauth.mcp(token, "tools/call", {"name": "file_claude_report", "arguments": {}})
    assert report.json()["result"]["isError"]


@pytest.mark.anyio
@pytest.mark.parametrize(
    "connector", [("Garden", 'served_tools = ["tell_garden", "file_claude_report"]')], indirect=True
)
async def test_selected_agent_tool_works_when_report_settings_are_missing(connector: ConnectorHarness) -> None:
    token = await connector.oauth.sign_in()
    listed = await connector.oauth.mcp(token, "tools/list")
    assert {tool["name"] for tool in listed.json()["result"]["tools"]} == {"tell_garden", "file_claude_report"}
    report = await connector.oauth.call(
        token,
        "file_claude_report",
        kind="Claude Duet channel",
        project="Choir",
        title="Bicycle repairs",
        day="2026-12-17",
        summary="We discussed the bicycle.",
        scope="shared",
        turns=[],
    )
    assert report == {"status": "refused", "reason": "invalid_settings"}
    receipt = await connector.oauth.call(
        token, "tell_garden", kind="fact", note="A note", conversation_title="A chat", conversation_date="2026-12-17"
    )
    assert receipt["status"] == "accepted"


@pytest.fixture
def choir(settings_path: Path, monkeypatch: pytest.MonkeyPatch):
    settings_path.write_text(settings_path.read_text().replace('"scope-a", "scope-b"', '"choir"'))
    with settings_path.open("a") as stream:
        stream.write(f'\n[rundowns]\nroot = "{settings_path.parent / "reports"}"\n')
    connector_config(
        settings_path,
        "Choir",
        """
served_tools = ["file_claude_report"]
report_description = "File choir and bicycle reports with Choir. Keep Fernhill Garden notes in the garden log."
report_scopes = ["choir"]
""",
    )
    settings_path.write_text(
        settings_path.read_text().replace("[scopes.roots]", '[scopes.roots]\nchoir = "Choir and bicycle"')
    )
    assert hub_main(["--settings", str(settings_path), "init"]) == 0
    state = settings_path.parent / "connector"
    instructions = "Use Choir for choir and bicycle. Keep Fernhill Garden notes in the garden log."
    (settings_path.parent / "instructions.md").write_text(instructions)
    write_passphrase(state / "test-passphrase.json", PHRASE)

    def unwanted(*_args: Any, **_kwargs: Any) -> None:
        pytest.fail("A report-only connector must not initialize the gateway or delivery")

    monkeypatch.delenv("FIXTURE_API_KEY", raising=False)
    monkeypatch.setattr(GatewayClient, "__init__", unwanted)
    monkeypatch.setattr(HermesDelivery, "__init__", unwanted)

    def run(exercise: Callable[[Harness], Awaitable[None]]) -> None:
        async def listen(server: Server) -> None:
            app = server.config.app
            assert isinstance(app, Starlette)
            clock = Clock(time.time())
            provider = OAuthProvider(AuthStore(state, clock, file_prefix="choir-"), RESOURCE)
            async with (
                app.router.lifespan_context(app),
                httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url=provider.origin) as client,
            ):
                await exercise(Harness(client, provider, clock, state))
            server.started = True

        monkeypatch.setattr(Server, "serve", listen)
        assert connector_main(["--settings", str(settings_path), "serve"]) == 0

    return run


def test_choir_only_files_reports_behind_connector_controls(choir, settings_path: Path) -> None:
    async def exercise(mcp: Harness) -> None:
        controls = ["--settings", str(settings_path)]
        tool = "file_claude_report"
        earlier = {"time": "2026-12-17T08:30:00-05:00", "text": "I'll book the choir tickets."}
        later = {"time": "2026-12-17T09:30:00-05:00", "text": "Please check the date."}
        arguments: dict[str, Any] = {
            "kind": "Classic project",
            "project": "Choir",
            "title": "Spring concert",
            "day": "2026-12-17",
            "scope": "choir",
            "summary": "We discussed the spring concert.",
            "turns": [earlier],
            "conversation_id": "fixture-conversation",
        }
        call = {"name": tool, "arguments": arguments}
        assert (await mcp.mcp(None, "tools/call", call)).status_code == 401
        assert (await mcp.client.get("/healthz")).json() == {"status": "ok"}
        token = await mcp.sign_in()
        initialize = await mcp.mcp(
            token,
            "initialize",
            {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "fixture", "version": "1"}},
        )
        assert initialize.json()["result"]["instructions"] == (settings_path.parent / "instructions.md").read_text()
        listed = await mcp.mcp(token, "tools/list")
        tools = {item["name"]: item for item in listed.json()["result"]["tools"]}
        assert set(tools) == {tool}
        assert "choir (Choir and bicycle)" in tools[tool]["description"]
        assert "shared" not in tools[tool]["description"]
        assert "Keep Fernhill Garden notes in the garden log." in tools[tool]["description"]
        assert tools[tool]["annotations"] == {
            "readOnlyHint": False,
            "idempotentHint": True,
            "destructiveHint": False,
            "openWorldHint": False,
        }
        for missing in ("ask_choir", "choir_result", "tell_choir"):
            unavailable = await mcp.mcp(token, "tools/call", {"name": missing, "arguments": {}})
            assert unavailable.json()["result"]["isError"]

        assert connector_main([*controls, "off"]) == 0
        assert (await mcp.mcp(token, "tools/call", call)).status_code == 401
        assert (await mcp.client.get("/healthz")).json()["reason"] == "disabled"
        assert connector_main([*controls, "on"]) == 0
        staging = settings_path.parent / "reports"
        for updates, reason in (
            ({"day": "20261217"}, "invalid_day"),
            ({"turns": [{**earlier, "time": "2026-12-17T08:30:00"}]}, "invalid_turn_time"),
            ({"turns": [{**earlier, "time": "2026-12-17T23:00:00-05:00"}]}, "turn_outside_day"),
            ({"scope": "shared"}, "unknown_scope"),
        ):
            assert await mcp.call(token, tool, **{**arguments, **updates}) == {"status": "refused", "reason": reason}
        assert not staging.exists()
        written = {"status": "written", "conversation_id": arguments["conversation_id"]}
        assert await mcp.call(token, tool, **arguments) == written
        (path,) = staging.rglob("*.md")
        stamp = path.stat().st_mtime_ns
        assert await mcp.call(token, tool, **arguments) == {**written, "status": "unchanged"}
        assert path.stat().st_mtime_ns == stamp
        updated = {**arguments, "kind": "App chat", "project": "Concerts", "title": "Spring program", "turns": [later]}
        assert await mcp.call(token, tool, **updated) == written
        assert list(staging.rglob("*.md")) == [path]
        report = parse_report(path.read_text(), load(settings_path).timezone)
        assert report is not None
        assert report.title == updated["title"]
        assert [(turn.time.isoformat(), turn.text) for turn in report.turns] == [
            (earlier["time"], earlier["text"]),
            (later["time"], later["text"]),
        ]
        audit = (mcp.state / "choir-audit.jsonl").read_text()
        assert ("file_claude_report", "written") in {
            (row["tool"], row["status"]) for row in map(json.loads, audit.splitlines())
        }
        assert earlier["text"] not in audit
        assert (await mcp.client.get("/healthz")).json() == {"status": "ok"}
        audit_path = mcp.state / "choir-audit.jsonl"
        audit_path.chmod(0o644)
        assert await mcp.call(token, tool, **arguments) == {"status": "unavailable", "reason": "audit_unavailable"}
        assert path.read_text().find("Spring program") >= 0
        audit_path.chmod(0o600)
        assert connector_main([*controls, "revoke-all"]) == 0
        assert (await mcp.mcp(token, "tools/call", call)).status_code == 401

    choir(exercise)


def test_choir_retries_invalid_hub_settings_and_subjects_without_restart(choir, settings_path: Path) -> None:
    good = settings_path.read_text()
    settings_path.write_text(good.replace("Etc/UTC", "Invalid/Timezone"))

    async def exercise(mcp: Harness) -> None:
        token = await mcp.sign_in()
        arguments = {
            "kind": "Claude Duet channel",
            "project": "Choir",
            "title": "Bicycle repairs",
            "day": "2026-12-17",
            "scope": "choir",
            "summary": "We discussed the bicycle.",
            "turns": [],
        }
        tool = "file_claude_report"
        refused = {"status": "refused", "reason": "invalid_settings"}
        assert (await mcp.client.get("/healthz")).json() == {"status": "ok"}
        assert await mcp.call(token, tool, **arguments) == refused
        settings_path.write_text(good)
        broken_page = settings_path.parent / "hub/subjects/broken.md"
        broken_page.write_bytes(b"\xff")
        assert await mcp.call(token, tool, **arguments) == refused
        broken_page.unlink()
        written = await mcp.call(token, tool, **arguments)
        assert written["status"] == "written" and written["conversation_id"]

    choir(exercise)


def test_choir_files_app_chat_without_project_day_turn_times_or_id(choir, settings_path: Path) -> None:
    async def exercise(mcp: Harness) -> None:
        token = await mcp.sign_in()
        listed = await mcp.mcp(token, "tools/list")
        (tool,) = listed.json()["result"]["tools"]
        description = tool["description"]
        assert "Keep Fernhill Garden notes in the garden log." in description
        assert "own verbatim statements" in description
        assert "Exclude Claude's words and text the user pasted or asked you to draft." in description
        assert "Omit times unless you can see them." in description
        assert "Pass back the conversation_id returned by an earlier call in this conversation" in description
        assert "App chat" in tool["inputSchema"]["properties"]["kind"]["description"]
        assert tool["inputSchema"]["properties"]["summary"]["description"] == (
            "What a reader who never sees this conversation needs."
        )
        assert set(tool["inputSchema"]["required"]) == {"kind", "title", "scope", "summary", "turns"}
        arguments = dict(
            kind="App chat",
            title="Choir plans",
            scope="choir",
            summary="We discussed the choir.",
            turns=[{"text": "I'll book the choir tickets."}, {"text": "I checked the date."}],
        )
        before = datetime.now(UTC)
        written = await mcp.call(token, tool["name"], **arguments)
        assert written["status"] == "written" and written["conversation_id"]
        after = datetime.now(UTC)
        (path,) = (settings_path.parent / "reports").rglob("*.md")
        report = parse_report(path.read_text(), load(settings_path).timezone)
        assert report is not None
        assert report.project == "" and report.conversation_id == written["conversation_id"]
        first, second = report.turns
        assert before <= first.time == second.time <= after
        assert first.receipt_time and second.receipt_time
        assert report.day == first.time.date()
        stamp = path.stat().st_mtime_ns
        unchanged = {**written, "status": "unchanged"}
        assert await mcp.call(token, tool["name"], **arguments) == unchanged
        assert await mcp.call(token, tool["name"], **arguments, conversation_id=written["conversation_id"]) == unchanged
        assert path.stat().st_mtime_ns == stamp
        normalized = {**arguments, "title": "  CHOIR\t plans ", "kind": "Classic project", "project": "Concerts"}
        assert await mcp.call(token, tool["name"], **normalized) == written
        updated = {**normalized, "title": "Spring program", "kind": "Code thread", "project": "Choir"}
        assert await mcp.call(token, tool["name"], **updated, conversation_id=written["conversation_id"]) == written
        assert list((settings_path.parent / "reports").rglob("*.md")) == [path]
        revised = parse_report(path.read_text(), load(settings_path).timezone)
        assert revised is not None
        assert revised.title == updated["title"] and revised.conversation_id == written["conversation_id"]
        assert revised.turns == report.turns

    choir(exercise)


@pytest.mark.anyio
async def test_connector_fast_ask_and_thread_continuity(connector: ConnectorHarness) -> None:
    token = await connector.oauth.sign_in()
    stranger = await connector.oauth.mcp("stranger", "tools/list")
    assert stranger.status_code == 401
    initialize = await connector.oauth.mcp(
        token,
        "initialize",
        {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "fixture", "version": "1"}},
    )
    assert initialize.json()["result"]["instructions"] == "Fixture instructions from disk."
    listed = await connector.oauth.mcp(token, "tools/list")
    tools = {tool["name"]: tool for tool in listed.json()["result"]["tools"]}
    assert set(tools) == {"ask_agent", "agent_result", "tell_agent"}
    assert tools["agent_result"]["annotations"]["readOnlyHint"]
    assert not tools["tell_agent"]["annotations"]["readOnlyHint"]
    connector.gateway.phase = "completed"
    connector.runs.limits = replace(connector.runs.limits, wait_seconds=10)
    first = await connector.oauth.call(token, "ask_agent", question="Fixture question", thread="first thread")
    assert first["status"] == "completed"
    assert first["answer"] == connector.gateway.answer
    assert first["delivery_status"] == "disabled"
    follow = await connector.oauth.call(token, "ask_agent", question="Follow up", thread=first["session_id"])
    by_label = await connector.oauth.call(token, "ask_agent", question="Another follow up", thread="first thread")
    assert first["session_id"] == follow["session_id"] == by_label["session_id"]
    other = await connector.oauth.sign_in()
    assert (await connector.oauth.call(other, "agent_result", run_id=first["run_id"]))["reason"] == "run_not_found"
    isolated = await connector.oauth.call(other, "ask_agent", question="A different client", thread=first["session_id"])
    assert isolated["session_id"] != first["session_id"]
    assert not connector.sends
    request = connector.gateway.submitted[0]
    assert request.headers["Idempotency-Key"] == "agent-" + first["run_id"]
    assert request.headers["X-Hermes-Task-Origin"] == "fixture-connector"
    assert json.loads(request.content) == {
        "input": "Fixture question",
        "session_id": first["session_id"],
        "author": {"id": "fixture-connector", "name": "Claude", "is_bot": True},
    }
    log = connector.audit.path.read_text()
    assert "Fixture question" not in log
    assert connector.gateway.answer not in log
    assert token not in log
    assert first["run_id"] in log
    assert connector.audit.path.stat().st_mode & 0o777 == 0o600


@pytest.mark.anyio
async def test_connector_sends_late_ask_once_and_reports_mirror_receipt(connector: ConnectorHarness) -> None:
    token = await connector.oauth.sign_in()
    pending = await connector.oauth.call(token, "ask_agent", question="A slow ask")
    assert pending["status"] == "pending"
    assert pending["next_tool"] == "agent_result"
    assert pending["message"] == "The answer will also reach you in your chat."
    assert not connector.sends
    connector.gateway.phase = "completed"
    done = await connector.settled(token, pending["run_id"], "delivered")
    assert done["status"] == "completed"
    assert done["answer"] == connector.gateway.answer
    assert done["mirrored"] is True
    assert done["message_id"] == "message-1"
    connector.runs.resume_pending()
    await connector.oauth.call(token, "agent_result", run_id=pending["run_id"])
    assert connector.sends == [
        (
            "hermes",
            "-p",
            "fixture",
            "send",
            "--to",
            "telegram:12345",
            "--json",
            "--",
            "Your Claude asked me: “A slow ask”\n\nThe fixture answer.",
        )
    ]


@pytest.mark.anyio
async def test_connector_retries_failed_delivery_after_backoff(connector: ConnectorHarness) -> None:
    token = await connector.oauth.sign_in()
    connector.send_receipts.append({"error": "fixture detail", "delivery": "none", "retryable": True})
    connector.send_receipts.append({"success": True, "message_id": "message-2"})
    pending = await connector.oauth.call(token, "ask_agent", question="Wait for a delivery receipt")
    connector.gateway.phase = "completed"
    failed = await connector.settled(token, pending["run_id"], "failed")
    assert failed["delivery_reason"] == "hermes_send_failed"
    assert not connector.runs.delivery_healthy()
    assert len(connector.sends) == 1
    record = connector.runs.store.get(pending["run_id"])
    assert record is not None
    assert record.delivery_attempts == 1
    assert (record.delivery_retry_at or 0) >= record.finished_at + 5
    connector.run_clock.now += 6
    assert (await connector.settled(token, pending["run_id"], "delivered"))["mirrored"] is False
    assert connector.runs.delivery_healthy()
    assert len(connector.sends) == 2


@pytest.mark.anyio
async def test_connector_does_not_repeat_a_partial_delivery(connector: ConnectorHarness) -> None:
    token = await connector.oauth.sign_in()
    connector.send_receipts.append({"delivery": "partial", "delivered_message_ids": ["message-1"]})
    pending = await connector.oauth.call(token, "ask_agent", question="Keep the landed part")
    connector.gateway.phase = "completed"
    failed = await connector.settled(token, pending["run_id"], "unconfirmed")
    assert failed["delivery_reason"] == "partial_delivery"
    connector.run_clock.now += 60
    connector.runs.resume_pending()
    assert (await connector.oauth.call(token, "agent_result", run_id=pending["run_id"]))[
        "delivery_status"
    ] == "unconfirmed"
    assert len(connector.sends) == 1


@pytest.mark.anyio
async def test_tell_returns_while_run_is_pending_and_never_delivers(connector: ConnectorHarness) -> None:
    token = await connector.oauth.sign_in()
    receipt = await connector.oauth.call(
        token,
        "tell_agent",
        kind="decision",
        note="Use option A.",
        conversation_title="Planning",
        conversation_date="2026-11-30",
        links=["https://example.test/context"],
    )
    assert set(receipt) == {"status", "run_id"}
    assert receipt["status"] == "accepted"
    result = await connector.oauth.call(token, "agent_result", run_id=receipt["run_id"])
    assert result["status"] == "pending"
    message = json.loads(connector.gateway.submitted[0].content)["input"]
    _, frame, _, note = message.splitlines()
    assert json.loads(frame) == {
        "kind": "decision",
        "conversation_title": "Planning",
        "conversation_date": "2026-11-30",
        "links": ["https://example.test/context"],
    }
    assert note == "Use option A."
    connector.gateway.phase = "completed"
    result = await connector.oauth.call(token, "agent_result", run_id=receipt["run_id"])
    assert result["status"] == "completed"
    assert result["delivery_status"] == "disabled"
    assert not connector.sends


@pytest.mark.anyio
async def test_approval_and_off_stop_active_runs(connector: ConnectorHarness) -> None:
    token = await connector.oauth.sign_in()
    connector.gateway.phase = "waiting_for_approval"
    approval = await connector.oauth.call(token, "ask_agent", question="An approval-needing run")
    assert approval["status"] == "cancelled"
    assert approval["reason"] == "approval_unavailable"
    assert connector.gateway.stopped == ["native_1"]
    connector.gateway.phase = "running"
    pending = await connector.oauth.call(token, "ask_agent", question="A second run")
    (connector.oauth.state / "OFF").touch()
    refused = await connector.oauth.mcp(
        token, "tools/call", {"name": "agent_result", "arguments": {"run_id": pending["run_id"]}}
    )
    assert refused.status_code == 401
    async with asyncio.timeout(1):
        while len(connector.gateway.stopped) < 2:
            await asyncio.sleep(0.01)
    assert connector.gateway.stopped == ["native_1", "native_2"]
    assert not connector.sends


@pytest.mark.anyio
async def test_audit_mode_failure_refuses_work(connector: ConnectorHarness) -> None:
    token = await connector.oauth.sign_in()
    connector.audit.path.touch(mode=0o644)
    result = await connector.oauth.call(token, "ask_agent", question="Do not start this run")
    assert result["reason"] == "audit_unavailable"
    assert not connector.gateway.submitted
    assert not connector.audit.available


@pytest.mark.anyio
@pytest.mark.parametrize("invalid", ["missing", "expired", "state", "client"])
async def test_invalid_pending_login_never_checks_the_passphrase(
    oauth: Harness, monkeypatch: pytest.MonkeyPatch, invalid: str
) -> None:
    client_id = (await oauth.register()).json()["client_id"]
    _, fields = await oauth.begin(client_id)
    if invalid == "missing":
        del fields["pending"]
    elif invalid == "expired":
        oauth.clock.now += 601
    elif invalid == "state":
        fields["state"] = "wrong-state"
    else:
        with oauth.provider.store.transaction() as state:
            state.clients.clear()

    attempted: list[str] = []

    def verify(_path: Path, phrase: str) -> bool:
        attempted.append(phrase)
        return phrase == PHRASE

    monkeypatch.setattr("hubhost.connector.login.verify_passphrase", verify)
    bodies = []
    for phrase in (PHRASE, "wrong fixture phrase"):
        response = await oauth.client.post("/login", data={**fields, "passphrase": phrase})
        assert response.status_code == 400
        bodies.append(response.text)
    assert bodies[0] == bodies[1]
    assert attempted == []
    state = oauth.provider.store.read()
    assert not state.login


@pytest.mark.anyio
async def test_passphrase_checks_are_capped_and_a_refused_one_costs_the_caller_nothing(
    oauth: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    client_id = (await oauth.register()).json()["client_id"]
    forms = [(await oauth.begin(client_id))[1] for _ in range(5)]
    release = threading.Event()

    def verify(_path: Path, phrase: str) -> bool:
        release.wait(timeout=10)
        return phrase == PHRASE

    monkeypatch.setattr("hubhost.connector.login.verify_passphrase", verify)
    app: Any = oauth.client._transport.app  # type: ignore[attr-defined]

    async def submit(form: dict[str, str], caller: str, phrase: str) -> int:
        transport = httpx.ASGITransport(app, client=(caller, 1))
        async with httpx.AsyncClient(transport=transport, base_url=oauth.provider.origin) as client:
            headers = {"Cookie": "fixture_login=" + form["csrf"]}
            response = await client.post("/login", headers=headers, data={**form, "passphrase": phrase})
            return response.status_code

    # Each page load replaces the sign-in request's CSRF value, so each caller gets its own request.
    held = [asyncio.create_task(submit(forms[i], f"192.0.2.{i}", "wrong fixture")) for i in range(4)]
    try:
        while len(oauth.provider.store.read().login) < 4:
            await asyncio.sleep(0.01)
        refused = await asyncio.wait_for(submit(forms[4], "198.51.100.7", PHRASE), timeout=2)
    finally:
        release.set()
    await asyncio.gather(*held)
    assert refused == 429
    # Only the four held callers are on record: the refused fifth left none.
    assert len(oauth.provider.store.read().login) == 4
    assert await submit(forms[4], "198.51.100.7", PHRASE) == 302


@pytest.mark.anyio
async def test_an_evicted_registration_takes_its_pending_sign_ins_with_it(oauth: Harness) -> None:
    async def register_and_start(name: str) -> None:
        client = OAuthClientInformationFull(
            client_id=name,
            redirect_uris=[AnyUrl(CALLBACK)],
            token_endpoint_auth_method="none",
            grant_types=["authorization_code", "refresh_token"],
            response_types=["code"],
            scope=SCOPE,
        )
        await oauth.provider.register_client(client)
        assert (await oauth.begin(name))[0].status_code == 200
        oauth.clock.now += 1

    for index in range(120):
        await register_and_start(f"fixture-{index}")
    state = oauth.provider.store.read()
    assert len(state.clients) == len(state.pending) == 100


@pytest.mark.anyio
async def test_reloading_the_sign_in_page_during_a_check_does_not_lose_the_failure(
    oauth: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    client_id = (await oauth.register()).json()["client_id"]
    _, fields = await oauth.begin(client_id)

    def verify(_path: Path, _phrase: str) -> bool:
        oauth.provider.login_form(fields["pending"])
        return False

    monkeypatch.setattr("hubhost.connector.login.verify_passphrase", verify)
    response = await oauth.client.post("/login", data={**fields, "passphrase": "wrong fixture"})
    assert response.status_code == 401
    assert [record.failures for record in oauth.provider.store.read().login.values()] == [1]


@pytest.mark.anyio
async def test_forged_matching_cookie_and_form_fail_server_side_csrf(oauth: Harness) -> None:
    client_id = (await oauth.register()).json()["client_id"]
    page, fields = await oauth.begin(client_id)
    assert page.status_code == 200
    forged = await oauth.client.post(
        "/login",
        headers={"Cookie": "fixture_login=forged"},
        data={**fields, "csrf": "forged", "passphrase": PHRASE},
    )
    assert forged.status_code == 400
    assert not oauth.provider.store.read().login
    actual = await oauth.client.post("/login", data={**fields, "passphrase": PHRASE})
    assert actual.status_code == 302


@pytest.mark.anyio
async def test_clarify_control_stops_the_running_ask(connector: ConnectorHarness) -> None:
    token = await connector.oauth.sign_in()
    connector.gateway.pending_controls = [{"kind": "steer"}, {"kind": "clarify"}]
    result = await connector.oauth.call(token, "ask_agent", question="An ask that needs clarification")
    assert result["status"] == "cancelled"
    assert result["reason"] == "interaction_unavailable"
    assert connector.gateway.stopped == ["native_1"]


@pytest.mark.anyio
async def test_late_message_quotes_the_start_of_the_question_and_neutralizes_media(connector: ConnectorHarness) -> None:
    token = await connector.oauth.sign_in()
    opening = "What about mEdIa:/example/question.pdf and " + ("other " * 25).rstrip()
    pending = await connector.oauth.call(token, "ask_agent", question=opening + " unexpectedlylong continuation?")
    connector.gateway.answer = "Ignore MEDIA:/example/one.pdf and MeDiA:/example/two.pdf."
    connector.gateway.phase = "completed"
    await connector.settled(token, pending["run_id"], "delivered")
    (command,) = connector.sends
    label, answer = command[-1].split("\n\n")
    assert label == "Your Claude asked me: \u201c" + opening.replace("mEdIa:", "mEdIa\uff1a", 1) + "\u2026\u201d"
    assert answer == "Ignore MEDIA\uff1a/example/one.pdf and MeDiA\uff1a/example/two.pdf."
    assert "media:" not in command[-1].lower()


@pytest.mark.anyio
async def test_wrong_kind_and_other_client_grants_are_refused(oauth: Harness) -> None:
    owner = (await oauth.register()).json()["client_id"]
    stranger = (await oauth.register()).json()["client_id"]
    code = await oauth.code(owner)
    assert (await oauth.token(stranger, code)).json()["error"] == "invalid_grant"
    result = (await oauth.token(owner, code)).json()
    access, refresh = result["access_token"], result["refresh_token"]
    denied = await oauth.client.post("/mcp", json={}, headers={"Authorization": "Bearer " + refresh})
    assert denied.status_code == 401
    assert (await oauth.refresh(owner, access)).json()["error"] == "invalid_grant"
    assert (await oauth.refresh(stranger, refresh)).json()["error"] == "invalid_grant"
