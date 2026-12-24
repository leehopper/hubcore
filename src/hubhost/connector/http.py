"""Reusable OAuth and endpoint policy for Streamable HTTP MCP servers."""

from __future__ import annotations

import json
from pathlib import Path
from urllib.parse import urlsplit

from mcp.server import MCPServer
from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import AnyHttpUrl
from starlette.applications import Starlette
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.types import ASGIApp

from hubhost.connector.auth import AuthStore, OAuthProvider
from hubhost.connector.login import register_login
from hubhost.connector.settings import resource_origin

MAX_BODY = 1_048_576


class PublicEndpointPolicy(BaseHTTPMiddleware):
    def __init__(self, app: ASGIApp, store: AuthStore) -> None:
        super().__init__(app)
        self.store = store

    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        if request.method == "POST":
            size = request.headers.get("content-length", "")
            digits = size.lstrip("0") or "0"
            # A chunked body is read past the length the header claims.
            if (
                "transfer-encoding" in request.headers
                or not size.isascii()
                or not size.isdecimal()
                or len(digits) > 7
                or int(digits) > MAX_BODY
            ):
                return Response("Request body length required and limited to 1 MiB", 413)
        if request.url.path == "/register" and request.method == "POST":
            source = request.client.host if request.client else "unknown"
            try:
                allowed = self.store.registration_allowed(source)
            except (OSError, ValueError):
                return JSONResponse({"error": "temporarily_unavailable"}, 503)
            if not allowed:
                return Response("Registration temporarily delayed", 429)
        response = await call_next(request)
        if request.url.path == "/.well-known/oauth-authorization-server":
            return await public_client_metadata(response)
        return response


async def public_client_metadata(response: Response) -> Response:
    if response.status_code != 200:
        return response
    # The SDK also advertises methods that require a client secret.
    body = b"".join([chunk async for chunk in response.body_iterator])  # type: ignore[attr-defined]
    metadata = json.loads(body)
    metadata["token_endpoint_auth_methods_supported"] = ["none"]
    metadata["revocation_endpoint_auth_methods_supported"] = ["none"]
    headers = {k: v for k, v in response.headers.items() if k != "content-length"}
    return JSONResponse(metadata, headers=headers)


def oauth_server(
    agent_name: str, instructions: str, provider: OAuthProvider, passphrase: Path, *, cookie_prefix: str
) -> MCPServer:
    origin = resource_origin(provider.resource)
    server = MCPServer(
        agent_name,
        instructions=instructions,
        auth_server_provider=provider,
        log_level="ERROR",
        auth=AuthSettings(
            issuer_url=AnyHttpUrl(origin),
            validate_token_resource=True,
            resource_server_url=AnyHttpUrl(provider.resource),
            required_scopes=[provider.scope],
            client_registration_options=ClientRegistrationOptions(
                enabled=True, valid_scopes=[provider.scope], default_scopes=[provider.scope]
            ),
            revocation_options=RevocationOptions(enabled=True),
        ),
    )
    register_login(server, provider, passphrase, agent_name=agent_name, cookie_prefix=cookie_prefix)
    return server


def streamable_app(server: MCPServer, provider: OAuthProvider, *, host: str, port: int) -> Starlette:
    url = urlsplit(provider.resource)
    public_host = url.hostname or ""
    if ":" in public_host:
        public_host = f"[{public_host}]"
    app = server.streamable_http_app(
        stateless_http=True,
        json_response=True,
        max_request_body_size=MAX_BODY,
        host=host,
        transport_security=TransportSecuritySettings(
            allowed_hosts=[url.netloc, f"127.0.0.1:{port}", f"localhost:{port}", f"[::1]:{port}"],
            allowed_origins=[provider.origin, "https://claude.ai"],
        ),
    )
    app.add_middleware(PublicEndpointPolicy, store=provider.store)
    app.add_middleware(
        TrustedHostMiddleware,
        allowed_hosts=[public_host, "127.0.0.1", "localhost", "[::1]"],
        www_redirect=False,
    )
    return app
