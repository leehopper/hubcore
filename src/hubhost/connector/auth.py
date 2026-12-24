"""Own OAuth state under a whole-transaction lock; malformed state fails closed."""

from __future__ import annotations

import base64
import hashlib
import ipaddress
import logging
import re
import secrets
import time
from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import asdict, dataclass
from pathlib import Path
from types import TracebackType
from typing import Literal
from urllib.parse import urlencode

from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    AuthorizeError,
    OAuthAuthorizationServerProvider,
    RefreshToken,
    RegistrationError,
    TokenError,
    construct_redirect_uri,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from pydantic import AnyUrl, ConfigDict, TypeAdapter

from hubhost.connector.state import connector_off, file_lock, private_directory, private_file, write_private_json

CALLBACK = "https://claude.ai/api/mcp/auth_callback"
SCOPE = "agent:connect"
CLIENTS = 100
CLIENT_SIGN_INS = 5
LOGIN_SOURCES = 1000


def digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def source_key(source: str) -> str:
    """One key for each network a caller controls: a whole IPv6 /64, or a single IPv4 address."""
    try:
        address = ipaddress.ip_address(source)
    except ValueError:
        return digest(source)
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is None:
        return digest(str(ipaddress.ip_network((address, 64), strict=False)))
    return digest(str(getattr(address, "ipv4_mapped", None) or address))


@dataclass
class ClientRecord:
    created_at: float
    last_used: float


@dataclass
class Pending:
    client_hash: str
    state: str
    resource: str
    challenge: str
    scopes: list[str]
    explicit_redirect: bool
    expires_at: float
    csrf_hash: str = ""


@dataclass
class Grant:
    kind: Literal["code", "access", "refresh"]
    client_hash: str
    scopes: list[str]
    resource: str
    expires_at: float
    family: str
    challenge: str = ""
    explicit_redirect: bool = True


@dataclass
class LoginThrottle:
    failures: int = 0
    last_failure: float = 0
    last_attempt: float = 0
    until: float = 0


@dataclass
class AuthState:
    # A field an older version wrote is dropped on the next write.
    __pydantic_config__ = ConfigDict(allow_inf_nan=False)

    clients: dict[str, ClientRecord]
    pending: dict[str, Pending]
    grants: dict[str, Grant]
    login: dict[str, LoginThrottle]
    registrations: dict[str, list[float]]


_AUTH_STATE = TypeAdapter(AuthState)


class AuthStore:
    def __init__(self, directory: Path, clock: Callable[[], float] = time.time, *, file_prefix: str = "") -> None:
        self.directory = directory
        self.clock = clock
        self.file_prefix = file_prefix

    @property
    def path(self) -> Path:
        return self.directory / f"{self.file_prefix}auth-state.json"

    def transaction(self) -> AuthTransaction:
        return AuthTransaction(self)

    def read(self) -> AuthState:
        path = self.path
        try:
            private_file(path)
        except FileNotFoundError:
            return AuthState({}, {}, {}, {}, {})
        try:
            return _AUTH_STATE.validate_json(path.read_bytes(), strict=True)
        except ValueError:
            raise ValueError("Invalid OAuth state") from None

    def revoke_all(self) -> None:
        with self.transaction() as state:
            state.grants.clear()
            state.pending.clear()
            state.clients.clear()

    def registration_allowed(self, source: str) -> bool:
        with self.transaction() as state:
            now = self.clock()
            # No limit across sources: strangers would use it up and keep the owner from connecting an app.
            state.registrations = {
                k: [t for t in v if t > now - 60] for k, v in state.registrations.items() if v and v[-1] > now - 60
            }
            key = source_key(source)
            attempts = state.registrations.setdefault(key, [])
            if len(attempts) >= 5:
                return False
            attempts.append(now)
            return True

    def login_allowed(self, source: str) -> bool:
        """Reserve the source's hash-check slot before scrypt runs outside the lock."""
        with self.transaction() as state:
            return reserve_hash_check(state, source, self.clock())

    def login_attempt(self, source: str, *, success: bool) -> None:
        with self.transaction() as state:
            record_login_attempt(state, source, self.clock(), success=success)


def reserve_hash_check(state: AuthState, source: str, now: float) -> bool:
    state.login = {k: v for k, v in state.login.items() if max(v.last_failure, v.last_attempt) > now - 3600}
    key = source_key(source)
    while key not in state.login and len(state.login) >= LOGIN_SOURCES:
        del state.login[min(state.login, key=lambda k: state.login[k].last_attempt)]
    record = state.login.setdefault(key, LoginThrottle())
    if now < record.until:
        return False
    record.last_attempt, record.until = now, now + 1
    return True


def record_login_attempt(state: AuthState, source: str, now: float, *, success: bool) -> None:
    key = source_key(source)
    if success:
        state.login.pop(key, None)
        return
    record = state.login.setdefault(key, LoginThrottle())
    record.failures = record.failures + 1 if now - record.last_failure < 900 else 1
    record.last_failure = now
    record.until = now + min(2 ** min(record.failures - 1, 10), 900)


def verified_pending(state: AuthState, pending_id: str, csrf: str, oauth_state: str, now: float) -> Pending:
    pending = state.pending.get(digest(pending_id))
    client = state.clients.get(pending.client_hash) if pending is not None else None
    if (
        pending is None
        or pending.expires_at <= now
        or not pending.csrf_hash
        or not secrets.compare_digest(pending.csrf_hash, digest(csrf))
        or not secrets.compare_digest(pending.state.encode(), oauth_state.encode())
        or client is None
        or client.last_used < now - 30 * 86400
    ):
        raise ValueError("Invalid authorization state")
    return pending


class AuthTransaction:
    def __init__(self, store: AuthStore) -> None:
        self.store = store
        self.locks = ExitStack()

    def __enter__(self) -> AuthState:
        private_directory(self.store.directory)
        with ExitStack() as locks:
            locks.enter_context(file_lock(self.store.directory / f"{self.store.file_prefix}auth.lock"))
            self.state = self.store.read()
            self.stored = asdict(self.state)
            now = self.store.clock()
            self.state.grants = {key: grant for key, grant in self.state.grants.items() if grant.expires_at > now}
            self.locks = locks.pop_all()
        return self.state

    def __exit__(
        self, exception: type[BaseException] | None, _error: BaseException | None, _traceback: TracebackType | None
    ) -> None:
        try:
            # Anyone can send a request that only reads, so a read costs no write.
            if exception is None and (state := asdict(self.state)) != self.stored:
                write_private_json(self.store.path, state, prefix=self.store.file_prefix.rstrip("-") or "connector")
        finally:
            self.locks.close()


class ResourceVerifier:
    def __init__(self, provider: OAuthProvider, resource: str) -> None:
        self.provider = provider
        self.resource = resource

    async def verify_token(self, token: str) -> AccessToken | None:
        try:
            access = self.provider.lookup_access_token(token)
        except (OSError, ValueError):
            return None
        return access if access is not None and access.resource == self.resource else None


class OAuthProvider(OAuthAuthorizationServerProvider[AuthorizationCode, RefreshToken, AccessToken]):
    def __init__(self, store: AuthStore, resource: str, *, scope: str = SCOPE) -> None:
        self.store = store
        self.scope = scope
        self.resource = resource
        self.origin = resource.removesuffix("/mcp")
        # When each refresh token was replaced, kept only while this process runs.
        self.replaced: dict[str, float] = {}

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        with self.store.transaction() as state:
            record = state.clients.get(digest(client_id))
            if record is None or record.last_used < self.store.clock() - 30 * 86400:
                return None
            # Registration accepts only this one client, so nothing a caller sent is kept or read back.
            return OAuthClientInformationFull(
                client_id=client_id,
                redirect_uris=[AnyUrl(CALLBACK)],
                token_endpoint_auth_method="none",
                grant_types=["authorization_code", "refresh_token"],
                response_types=["code"],
                scope=self.scope,
            )

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        if (
            [str(u) for u in (client_info.redirect_uris or [])] != [CALLBACK]
            or client_info.token_endpoint_auth_method != "none"  # OAuth public-client method, not a secret.
            or client_info.client_secret
            or set(client_info.grant_types or []) != {"authorization_code", "refresh_token"}
            or client_info.response_types != ["code"]
        ):
            raise RegistrationError("invalid_client_metadata", "Only the hosted Claude public client is supported")
        with self.store.transaction() as state:
            now = self.store.clock()
            state.clients = {k: v for k, v in state.clients.items() if v.last_used >= now - 30 * 86400}
            while len(state.clients) >= CLIENTS:
                unsigned = [key for key, record in state.clients.items() if record.last_used == record.created_at]
                if not unsigned:
                    raise RegistrationError("invalid_client_metadata", "Client registration limit reached")
                oldest = min(unsigned, key=lambda key: state.clients[key].created_at)
                del state.clients[oldest]
            state.pending = {k: v for k, v in state.pending.items() if v.client_hash in state.clients}
            state.clients[digest(client_info.client_id or "")] = ClientRecord(now, now)

    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        if (
            params.resource != self.resource
            or str(params.redirect_uri) != CALLBACK
            or not params.state
            or len(params.state) > 1024
            or set(params.scopes or []) != {self.scope}
            or not re.fullmatch(r"[A-Za-z0-9_-]{43}", params.code_challenge)
        ):
            raise AuthorizeError("invalid_request", "Invalid resource, state, scope or redirect")
        pending_id = secrets.token_urlsafe(32)
        with self.store.transaction() as state:
            key = digest(client.client_id or "")
            if key not in state.clients:
                raise AuthorizeError("unauthorized_client")
            now = self.store.clock()
            state.pending = {k: v for k, v in state.pending.items() if v.expires_at > now}
            owned = sorted(
                (k for k, pending in state.pending.items() if pending.client_hash == key),
                key=lambda k: state.pending[k].expires_at,
            )
            # A limit across clients would let a stranger's sign-ins push out the owner's.
            for oldest in owned[: 1 - CLIENT_SIGN_INS]:
                del state.pending[oldest]
            state.pending[digest(pending_id)] = Pending(
                key,
                params.state,
                self.resource,
                params.code_challenge,
                [self.scope],
                params.redirect_uri_provided_explicitly,
                now + 600,
            )
        return self.origin + "/login?" + urlencode({"pending": pending_id})

    def login_form(self, pending_id: str) -> tuple[str, str]:
        csrf = secrets.token_urlsafe(32)
        with self.store.transaction() as state:
            pending = state.pending.get(digest(pending_id))
            if pending is None or pending.expires_at <= self.store.clock():
                raise ValueError("Authorization request expired")
            pending.csrf_hash = digest(csrf)
            return csrf, pending.state

    def begin_login(self, pending_id: str, csrf: str, oauth_state: str, source: str) -> bool:
        with self.store.transaction() as state:
            now = self.store.clock()
            verified_pending(state, pending_id, csrf, oauth_state, now)
            return reserve_hash_check(state, source, now)

    def complete_login(self, pending_id: str, csrf: str, oauth_state: str, *, source: str | None = None) -> str:
        with self.store.transaction() as state:
            now = self.store.clock()
            pending = verified_pending(state, pending_id, csrf, oauth_state, now)
            if source is not None:
                record_login_attempt(state, source, now, success=True)
            code = secrets.token_urlsafe(32)
            state.grants[digest(code)] = Grant(
                "code",
                pending.client_hash,
                pending.scopes,
                pending.resource,
                now + 120,
                secrets.token_hex(16),
                pending.challenge,
                pending.explicit_redirect,
            )
            state.clients[pending.client_hash].last_used = now
            del state.pending[digest(pending_id)]
        return construct_redirect_uri(CALLBACK, code=code, state=pending.state)

    def grant(self, state: AuthState, raw: str, kind: str, client_id: str) -> Grant | None:
        grant = state.grants.get(digest(raw))
        if (
            grant is None
            or grant.kind != kind
            or grant.client_hash != digest(client_id)
            or grant.expires_at <= self.store.clock()
            or grant.resource != self.resource
            or grant.client_hash not in state.clients
        ):
            return None
        return grant

    async def load_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: str
    ) -> AuthorizationCode | None:
        with self.store.transaction() as state:
            grant = self.grant(state, authorization_code, "code", client.client_id or "")
            if grant is None:
                return None
            return AuthorizationCode(
                code=authorization_code,
                scopes=grant.scopes,
                expires_at=grant.expires_at,
                client_id=client.client_id or "",
                code_challenge=grant.challenge,
                redirect_uri=AnyUrl(CALLBACK),
                redirect_uri_provided_explicitly=grant.explicit_redirect,
                resource=grant.resource,
            )

    def issue(self, state: AuthState, grant: Grant, client_id: str) -> OAuthToken:
        # The public client id travels in the opaque token so SDK revocation can recover
        # it without storing plaintext client ids. The hash of the ENTIRE token authenticates it.
        prefix = base64.urlsafe_b64encode(client_id.encode()).decode().rstrip("=")
        access = prefix + "." + secrets.token_urlsafe(32)
        refresh = prefix + "." + secrets.token_urlsafe(32)
        now = self.store.clock()
        state.clients[grant.client_hash].last_used = now
        state.grants[digest(access)] = Grant(
            "access", grant.client_hash, grant.scopes, grant.resource, now + 3600, grant.family
        )
        state.grants[digest(refresh)] = Grant(
            "refresh",
            grant.client_hash,
            grant.scopes,
            grant.resource,
            now + 30 * 86400,
            grant.family,
        )
        return OAuthToken(
            access_token=access,
            token_type="Bearer",  # OAuth token type, not a secret.
            expires_in=3600,
            refresh_token=refresh,
            scope=" ".join(grant.scopes),
        )

    async def exchange_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: AuthorizationCode
    ) -> OAuthToken:
        with self.store.transaction() as state:
            grant = self.grant(state, authorization_code.code, "code", client.client_id or "")
            if grant is None:
                raise TokenError("invalid_grant")
            del state.grants[digest(authorization_code.code)]
            return self.issue(state, grant, client.client_id or "")

    async def load_refresh_token(self, client: OAuthClientInformationFull, refresh_token: str) -> RefreshToken | None:
        with self.store.transaction() as state:
            client_id, now = client.client_id or "", self.store.clock()
            # Revocation asks here last. An access token must be found too, because the lookup that
            # normally finds it answers nothing while the connector is off. A refresh still rejects it.
            grant = self.grant(state, refresh_token, "refresh", client_id) or self.grant(
                state, refresh_token, "access", client_id
            )
            if grant is None and (replaced := self.replaced.get(digest(refresh_token))) is not None:
                # Logged and not acted on: two refreshes at once from one app look the same as a stolen token.
                logging.getLogger(__name__).error(
                    "A replaced refresh token was sent again, to refresh or to sign out, after %d seconds: client=%s",
                    now - replaced,
                    digest(client_id)[:8],
                )
            return (
                None
                if grant is None
                else RefreshToken(
                    token=refresh_token,
                    client_id=client_id,
                    scopes=grant.scopes,
                    expires_at=int(grant.expires_at),
                )
            )

    async def exchange_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: RefreshToken, scopes: list[str]
    ) -> OAuthToken:
        with self.store.transaction() as state:
            grant = self.grant(state, refresh_token.token, "refresh", client.client_id or "")
            if grant is None or not set(scopes) <= set(grant.scopes):
                raise TokenError("invalid_grant")
            state.grants = {k: v for k, v in state.grants.items() if v.family != grant.family}
            grant.scopes = sorted(set(scopes))
            now = self.store.clock()
            self.replaced = {k: v for k, v in self.replaced.items() if v > now - 30 * 86400}
            self.replaced[digest(refresh_token.token)] = now
            return self.issue(state, grant, client.client_id or "")

    def lookup_access_token(self, token: str) -> AccessToken | None:
        if connector_off(self.store.directory):
            return None
        with self.store.transaction() as state:
            grant = state.grants.get(digest(token))
            if (
                grant is None
                or grant.kind != "access"
                or grant.expires_at <= self.store.clock()
                or grant.client_hash not in state.clients
            ):
                return None
            try:
                prefix = token.split(".", 1)[0]
                client_id = base64.urlsafe_b64decode(prefix + "=" * (-len(prefix) % 4)).decode()
            except (ValueError, UnicodeError):
                return None
            if digest(client_id) != grant.client_hash:
                return None
            return AccessToken(
                token=token,
                client_id=client_id,
                scopes=grant.scopes,
                expires_at=int(grant.expires_at),
                resource=grant.resource,
            )

    async def load_access_token(self, token: str) -> AccessToken | None:
        return await ResourceVerifier(self, self.resource).verify_token(token)

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        with self.store.transaction() as state:
            grant = state.grants.get(digest(token.token))
            if grant is not None:
                state.grants = {k: v for k, v in state.grants.items() if v.family != grant.family}
