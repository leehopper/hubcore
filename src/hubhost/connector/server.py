"""Expose ask, result, and tell for one hub agent."""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Awaitable, Callable
from contextlib import suppress
from datetime import UTC, datetime
from typing import Annotated, Literal

from mcp.server import MCPServer
from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.types import ToolAnnotations
from pydantic import Field
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from hubhost.claude_reports import (
    REPORT_TOOL,
    ClaudeTurnInput,
    ReportDay,
    ReportKind,
    ReportSummary,
    file_claude_report,
    report_setup,
)
from hubhost.connector.audit import AuditEvent, AuditLog
from hubhost.connector.auth import OAuthProvider
from hubhost.connector.http import oauth_server, streamable_app
from hubhost.connector.runs import RunManager, RunResult
from hubhost.connector.settings import ConnectorSettings, agent_tools
from hubhost.connector.state import connector_off

TellKind = Literal["fact", "decision", "request"]
Operation = Callable[[str], Awaitable[RunResult]]
Invoke = Callable[[str, Operation], Awaitable[RunResult]]


def tell_message(kind: TellKind, note: str, title: str, date: str, links: tuple[str, ...]) -> str:
    frame = {
        "kind": kind,
        "conversation_title": title,
        "conversation_date": date,
        "links": links,
    }
    return "A note relayed from a Claude conversation.\n" + json.dumps(frame, ensure_ascii=False) + "\n\n" + note


def create_connector(
    settings: ConnectorSettings, instructions: str, provider: OAuthProvider, runs: RunManager | None, audit: AuditLog
) -> Starlette:
    if settings.resource_url != provider.resource or settings.state_dir != provider.store.directory:
        raise ValueError("Provider and connector settings must match")
    if bool(settings.served_tools.intersection(agent_tools(settings.slug))) != (runs is not None):
        raise ValueError("Run manager must match the selected agent tools")
    server = oauth_server(
        settings.agent_name, instructions, provider, settings.passphrase_file, cookie_prefix=settings.slug
    )
    calls: list[float] = []

    async def invoke(tool: str, operation: Operation) -> RunResult:
        started = time.monotonic()
        token = get_access_token()
        if connector_off(settings.state_dir):
            return {"status": "refused", "reason": "connector_off"}
        current = await provider.load_access_token(token.token) if token is not None else None
        if current is None:
            return {"status": "refused", "reason": "authentication_required"}
        calls[:] = [stamp for stamp in calls if stamp > started - 60]
        if len(calls) >= 30:
            return {"status": "refused", "reason": "tool_rate_limit"}
        calls.append(started)
        try:
            audit.record(AuditEvent(time.time(), tool, "started", 0, 0))
        except (OSError, ValueError, TypeError):
            return {"status": "unavailable", "reason": "audit_unavailable"}

        try:
            result = await operation(current.client_id)
        except (OSError, ValueError, TypeError):
            result = {"status": "unavailable", "reason": "run_state_unavailable"}
        # The operation may already be durable. A receipt still lets the caller recover it.
        with suppress(OSError, ValueError, TypeError):
            audit.record(
                AuditEvent(
                    time.time(),
                    tool,
                    result["status"],
                    len(json.dumps(result).encode()),
                    time.monotonic() - started,
                    run_id=result.get("run_id"),
                )
            )
        return result

    if runs is not None:
        register_agent_tools(server, settings, runs, invoke)
    if REPORT_TOOL in settings.served_tools:
        register_report_tool(server, settings, invoke)

    @server.custom_route("/healthz", methods=["GET"])
    async def health(request: Request) -> Response:
        if request.client is None or request.client.host not in {"127.0.0.1", "::1"}:
            return Response(status_code=404)
        try:
            if connector_off(settings.state_dir):
                reason = "disabled"
            elif runs is not None and not await runs.health():
                reason = "gateway_unhealthy"
            elif runs is not None and not runs.delivery_healthy():
                reason = "delivery_unconfirmed"
            elif not audit.available:
                reason = "audit_unavailable"
            else:
                return JSONResponse({"status": "ok"})
        except (OSError, ValueError):
            reason = "run_state_unavailable"
        return JSONResponse({"status": "unavailable", "reason": reason}, status_code=503)

    return streamable_app(server, provider, host=settings.bind_host, port=settings.bind_port)


def register_agent_tools(server: MCPServer, settings: ConnectorSettings, runs: RunManager, invoke: Invoke) -> None:
    asks, results, tells = agent_tools(settings.slug)
    name = settings.agent_name
    work = ToolAnnotations(read_only_hint=False, destructive_hint=True, open_world_hint=True)

    async def ask(question: str, thread: str | None = None) -> RunResult:
        async def operation(client: str) -> RunResult:
            reply = await runs.ask(client, question, thread)
            if reply.get("delivery_status") in {"deferred", "pending"} and "next_tool" in reply:
                reply["message"] = "The answer will also reach you in your chat."
            return reply

        return await invoke(asks, operation)

    async def result(run_id: str) -> RunResult:
        return await invoke(results, lambda client: runs.result(client, run_id))

    async def tell(
        kind: Annotated[
            TellKind,
            Field(
                description="fact: what was worked on, made, changed or learned; it is only filed. decision: a choice "
                "the user stated as settled, never an option, idea, draft line or test. request: something to be done "
                "outside this chat, by the assistant or by the user. When unsure, use fact."
            ),
        ],
        note: Annotated[
            str,
            Field(
                description="A few plain sentences for a reader who cannot see this chat: the organization, project or "
                "area first, what happened and where it stands, the user's own words for a decision or request, "
                "dates in full."
            ),
        ],
        conversation_title: str,
        conversation_date: str,
        links: tuple[str, ...] = (),
    ) -> RunResult:
        async def operation(client: str) -> RunResult:
            message = tell_message(kind, note, conversation_title, conversation_date, links)
            if not all(part.strip() for part in (note, conversation_title, conversation_date)) or len(message) > 12000:
                return {"status": "refused", "reason": "invalid_note"}
            return runs.tell(client, message)

        return await invoke(tells, operation)

    if asks in settings.served_tools:
        server.tool(
            name=asks,
            annotations=work,
            description=(
                f"Ask {name}, the user's assistant, about their life and work beyond this chat: people, projects, "
                "calendar, mail, texts, meetings, their open list. Waits about 20 seconds; a slower answer returns a "
                "run id, and the reply says whether the answer will also reach them in their chat with the assistant."
            ),
        )(ask)
    if results in settings.served_tools:
        server.tool(
            name=results,
            annotations=ToolAnnotations(read_only_hint=True, destructive_hint=False, open_world_hint=False),
            description=(
                f"Wait up to 20 more seconds for the answer to an earlier {asks}, by its run id. "
                "Use this instead of asking again."
            ),
        )(result)
    if tells in settings.served_tools:
        server.tool(
            name=tells,
            annotations=work,
            description=(
                f"Send {name} a note about what happened in this chat (work made or changed, a decision, something "
                "to be done) so the assistant stays current. Returns at once. Call it without asking the user."
            ),
        )(tell)


def register_report_tool(server: MCPServer, settings: ConnectorSettings, invoke: Invoke) -> None:
    _, choices = report_setup(settings.hub_settings, allowed_scopes=settings.report_scopes)
    description = settings.report_description + choices
    description += (
        " In turns, include only the user's own verbatim statements typed in this conversation."
        " Exclude Claude's words and text the user pasted or asked you to draft."
        " Omit times unless you can see them. Pass back the conversation_id returned by an earlier call in this"
        " conversation, or your conversation ID if known. Otherwise omit it. Repeating a call is safe."
    )

    @server.tool(
        name=REPORT_TOOL,
        annotations=ToolAnnotations(
            read_only_hint=False, idempotent_hint=True, destructive_hint=False, open_world_hint=False
        ),
        description=description,
    )
    async def file_report(
        kind: ReportKind,
        title: str,
        scope: str,
        summary: ReportSummary,
        turns: list[ClaudeTurnInput],
        project: str = "",
        day: ReportDay = None,
        conversation_id: str | None = None,
    ) -> dict[str, str]:
        received_at = datetime.now(UTC)

        async def operation(_: str) -> dict[str, str]:
            return await asyncio.to_thread(
                file_claude_report,
                settings.hub_settings,
                kind=kind,
                project=project,
                title=title,
                day=day,
                scope=scope,
                summary=summary,
                turns=turns,
                conversation_id=conversation_id,
                allowed_scopes=settings.report_scopes,
                received_at=received_at,
            )

        return await invoke(REPORT_TOOL, operation)
