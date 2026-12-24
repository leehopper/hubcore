"""Read Wispr through the profile that owns the managed MCP connection."""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from functools import partial
from time import monotonic
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

if TYPE_CHECKING:
    from hermes_cli.plugins import PluginContext

PLUGIN = "hub-wispr"
RPC = "wispr.call"
TOOLS = (
    "search_meetings",
    "get_meeting",
    "get_meeting_participants_enriched",
    "search_scratchpad_notes",
    "get_scratchpad_note",
)


def _error_code(error: str) -> str:
    # The MCP envelope carries error text alone, including for a failed OAuth refresh.
    if re.search(r"re-authentication|unauthori[sz]ed|\b(?:401|403)\b|invalid_grant", error, re.IGNORECASE):
        return "auth-required"
    if re.search(r"rate[ _-]?limit|too many requests|\b429\b|quota exceeded", error, re.IGNORECASE):
        return "rate-limited"
    if re.search(
        r"not connected|reconnect requested|unreachable|outcome.*uncertain|timed? out|"
        r"timeouterror|connection closed|session terminated|\b5\d\d\b",
        error,
        re.IGNORECASE,
    ):
        return "mcp-unavailable"
    return "tool-error"


def _call(ctx: PluginContext, params: dict[str, Any], *, session_id: str | None, **_kwargs: Any) -> dict[str, Any]:
    tool, args = params.get("tool"), params.get("args")
    if session_id is not None or tool not in TOOLS or not isinstance(args, dict):
        return {"ok": False, "code": "invalid-request"}
    try:
        envelope = ctx.call_mcp("wispr", tool, args, timeout=45)
    except PermissionError:
        return {"ok": False, "code": "mcp-not-granted"}
    if envelope.get("ok") is False:
        error = str(envelope.get("error", ""))
        return {
            **envelope,
            "code": _error_code(error),
            "error": " ".join(ctx.redact_text(error, force=True).split())[:400],
        }
    return envelope


def _rpc_request(ws: Any, request_id: int, method: str, params: dict[str, Any], timeout: float) -> dict[str, Any]:
    ws.send(json.dumps({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}))
    deadline = monotonic() + timeout
    while (remaining := deadline - monotonic()) > 0:
        reply = json.loads(ws.recv(timeout=remaining))
        if isinstance(reply, dict) and reply.get("id") == request_id:
            result = reply.get("result")
            if isinstance(result, dict):
                return result
            break
    return {"ok": False, "code": "gateway-rpc-failed"}


def _gateway_call(tool: str, args: dict[str, Any]) -> dict[str, Any]:
    # Hermes supplies WebSockets and sets HERMES_HOME before dispatching the plugin CLI.
    from websockets.exceptions import WebSocketException
    from websockets.sync.client import connect

    try:
        attached = subprocess.run(
            ["hermes", "gateway", "attach", "--json"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            check=True,
            timeout=15,
        )
        endpoint = json.loads(attached.stdout)
        url = urlsplit(endpoint["url"])
        protocol = endpoint["protocol"]
        if (url.scheme, url.hostname, url.path, protocol) != (
            "ws",
            "127.0.0.1",
            "/api/ws",
            "hermes-gateway-v1",
        ):
            return {"ok": False, "code": "gateway-attach-failed"}
        with connect(endpoint["url"], subprotocols=endpoint["protocols"], proxy=None) as ws:
            if ws.subprotocol != protocol:
                return {"ok": False, "code": "gateway-attach-failed"}
            description = _rpc_request(ws, 1, "runtime.describe", {}, 5)
            if "plugin-rpc-v1" not in description.get("capabilities", []):
                return {"ok": False, "code": "gateway-plugin-rpc-unavailable"}
            return _rpc_request(ws, 2, f"plugin.{PLUGIN}.{RPC}", {"tool": tool, "args": args}, 115)
    except (OSError, subprocess.SubprocessError, WebSocketException, KeyError, TypeError, ValueError):
        # Transport exceptions can contain the one-use ticket or upstream data.
        return {"ok": False, "code": "gateway-attach-failed"}


def _setup(parser: argparse.ArgumentParser) -> None:
    operations = parser.add_subparsers(dest="operation", required=True)
    call = operations.add_parser("call", help="Read Wispr through the running gateway")
    call.add_argument("tool", choices=TOOLS)
    call.add_argument("--args", required=True, metavar="JSON")


def _run(args: argparse.Namespace) -> None:
    try:
        arguments = json.loads(args.args)
    except ValueError:
        arguments = None
    envelope = (
        _gateway_call(args.tool, arguments) if isinstance(arguments, dict) else {"ok": False, "code": "invalid-request"}
    )
    sys.stdout.write(json.dumps(envelope, ensure_ascii=False) + "\n")


def register(ctx: PluginContext) -> None:
    ctx.register_rpc(RPC, partial(_call, ctx))
    ctx.register_cli_command(
        name=PLUGIN,
        help="Read Wispr meetings through the running gateway",
        setup_fn=_setup,
        handler_fn=_run,
    )
