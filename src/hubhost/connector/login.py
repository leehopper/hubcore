"""The browser sign-in form binds the passphrase check to OAuth state and CSRF."""

from __future__ import annotations

import asyncio
import html
import secrets
import threading
from pathlib import Path

from mcp.server import MCPServer
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response

from hubhost.connector.auth import OAuthProvider
from hubhost.connector.passphrase import verify_passphrase

# Each check costs about 32 MB, and callers can come from any number of addresses.
HASH_CHECKS = 4
_hash_slots = threading.BoundedSemaphore(HASH_CHECKS)

HEADERS = {
    "Cache-Control": "no-store",
    "Referrer-Policy": "no-referrer",
    # Browsers apply form-action to the redirect as well as the form POST.
    "Content-Security-Policy": "default-src 'none'; form-action 'self' https://claude.ai; frame-ancestors 'none'",
}


def login_page(provider: OAuthProvider, pending_id: str, agent_name: str, cookie: str) -> Response:
    csrf, state = provider.login_form(pending_id)
    values = {"pending": pending_id, "csrf": csrf, "state": state}
    hidden = "".join(
        f'<input type="hidden" name="{key}" value="{html.escape(value, quote=True)}">' for key, value in values.items()
    )
    name = html.escape(agent_name)
    response = HTMLResponse(
        f'<!doctype html><html lang="en"><meta charset="utf-8"><title>{name} sign-in</title>'
        f"<h1>Connect Claude to {name}</h1><p>Return to claude.ai after signing in.</p>"
        '<form method="post" action="/login">'
        + hidden
        + '<label>Passphrase <input type="password" name="passphrase" autocomplete="current-password" required></label>'
        '<button type="submit">Connect</button></form></html>',
        headers=HEADERS,
    )
    response.set_cookie(cookie, csrf, secure=True, httponly=True, samesite="lax", max_age=600, path="/login")
    return response


async def submit_login(request: Request, provider: OAuthProvider, passphrase: Path, cookie: str) -> Response:
    source = request.client.host if request.client else "unknown"
    async with request.form() as form:
        csrf, pending, state, phrase = (form.get(key, "") for key in ("csrf", "pending", "state", "passphrase"))
    if not all(isinstance(value, str) for value in (csrf, pending, state, phrase)):
        return Response("Invalid sign-in state", 400, headers=HEADERS)
    if not csrf or not secrets.compare_digest(str(csrf).encode(), request.cookies.get(cookie, "").encode()):
        return Response("Invalid sign-in state", 400, headers=HEADERS)
    pending_id, csrf_value, oauth_state = str(pending), str(csrf), str(state)
    # Taken before the caller's own limit is touched, so a refusal here counts against nobody.
    if not _hash_slots.acquire(blocking=False):
        return Response("Sign-in is busy. Try again.", 429, headers=HEADERS)
    try:
        if not provider.begin_login(pending_id, csrf_value, oauth_state, source):
            return Response("Sign-in temporarily delayed. Try later.", 429, headers=HEADERS)
        try:
            valid = await asyncio.to_thread(verify_passphrase, passphrase, str(phrase))
        except (OSError, ValueError):
            return Response("Sign-in unavailable", 503, headers=HEADERS)
    finally:
        _hash_slots.release()
    if not valid:
        # Counted against the caller even if the sign-in page was reloaded while the check ran.
        provider.store.login_attempt(source, success=False)
        return Response("Sign-in failed", 401, headers=HEADERS)
    redirect = provider.complete_login(pending_id, csrf_value, oauth_state, source=source)
    response = RedirectResponse(redirect, status_code=302, headers=HEADERS)
    response.delete_cookie(cookie, path="/login", secure=True, httponly=True, samesite="lax")
    return response


def register_login(
    server: MCPServer, provider: OAuthProvider, passphrase: Path, *, agent_name: str, cookie_prefix: str
) -> None:
    cookie = f"{cookie_prefix}_login"

    @server.custom_route("/login", methods=["GET", "POST"])
    async def login(request: Request) -> Response:
        try:
            if request.method == "GET":
                return login_page(provider, request.query_params.get("pending", ""), agent_name, cookie)
            return await submit_login(request, provider, passphrase, cookie)
        except ValueError:
            return Response("Invalid or expired sign-in state", 400, headers=HEADERS)
        except OSError:
            return Response("Sign-in unavailable", 503, headers=HEADERS)
