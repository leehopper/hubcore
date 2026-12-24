"""Read Wispr through the gateway CLI. Incomplete pages fail the run closed."""

from __future__ import annotations

import asyncio
import json
import os
import re
import shlex
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol, TypeVar

from hubhost.process import run_process

CONTENT_CHARS = 8000
MIN_CONTENT_CHARS = 1000
PAGE_SIZE = 25
_CONTINUATION = re.compile(
    r"\(\.\.\.truncated, \d+ chars remaining; continue with "
    r"view_(?:content|transcript)\.start_char=(\d+)\.\.\.\)\s*\Z"
)
T = TypeVar("T")


class Client(Protocol):
    async def call(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]: ...


@dataclass(frozen=True)
class ErrorDetail:
    code: str = ""
    message: str = ""
    http_status: int | None = None
    retry_after: str = ""


class WisprError(Exception):
    """A bounded failure with a separate decision about whether fetching can continue."""

    def __init__(self, label: str, *, detail: ErrorDetail | None = None, stop_run: bool = False) -> None:
        self.label = label
        self.detail = detail or ErrorDetail()
        self.stop_run = stop_run
        super().__init__(label)


class IncompletePage(WisprError):
    def __init__(self, label: str = "incomplete Wispr page") -> None:
        super().__init__(label, stop_run=True)


def continued_range(text: str) -> tuple[str, int | None]:
    """The text before the trailing marker, and its continuation offset when present."""
    if match := _CONTINUATION.search(text):
        return text[: match.start()], int(match[1])
    if re.search(r"\(\.\.\.truncated[^\n]*\)\s*\Z", text):
        raise IncompletePage("unrecognized Wispr continuation marker")
    return text, None


def next_cursor(page: dict[str, Any], seen: set[str]) -> str | None:
    more, cursor = page.get("has_more"), page.get("next_cursor")
    if more is False:
        return None
    if more is not True or not isinstance(cursor, str) or not cursor or cursor in seen:
        raise IncompletePage("incomplete Wispr search pagination")
    return cursor


async def read_page(
    client: Client,
    name: str,
    arguments: dict[str, Any],
    parse: Callable[[dict[str, Any]], T],
    *,
    view: str | None = None,
) -> T:
    """Retry the same cursor or offset with a smaller payload before accepting any rows."""
    args = arguments.copy()
    while True:
        try:
            page = await client.call(name, args)
            try:
                if page.get("truncated"):  # Wispr can also mark partial data inside the envelope.
                    raise IncompletePage()
                return parse(page)
            except (KeyError, TypeError, ValueError, AttributeError):
                raise IncompletePage() from None
        except IncompletePage:
            if view is not None and (limit := args[view]["char_limit"]) > MIN_CONTENT_CHARS:
                args[view] = {**args[view], "char_limit": max(MIN_CONTENT_CHARS, limit // 2)}
            elif args.get("limit", 1) > 1:
                args["limit"] //= 2
            else:
                raise


def _failure(envelope: dict[str, Any], login: str) -> WisprError:
    code = envelope.get("code")
    if code == "auth-required":
        label = f"Wispr authorization required. Run `{login}`"
    elif code == "mcp-unavailable":
        label = f"Wispr unavailable. If authorization is needed, run `{login}`"
    else:
        label = f"Wispr {code}" if isinstance(code, str) else "Wispr gateway error"
    message = envelope.get("error", "")
    detail = ErrorDetail(
        code=code if isinstance(code, str) else "",
        message=message if isinstance(message, str) else "",
    )
    return WisprError(label, detail=detail, stop_run=code != "tool-error")


def _response(stdout: str, login: str) -> dict[str, Any]:
    try:
        envelope = json.loads(stdout)
        if not isinstance(envelope, dict):
            raise IncompletePage()
        if envelope.get("truncated"):
            raise IncompletePage("truncated Wispr gateway response")
        if envelope.get("ok") is False:
            raise _failure(envelope, login)
        if envelope.get("ok") is not True:
            raise IncompletePage()
        result = envelope.get("structuredContent", envelope.get("result"))
        if isinstance(result, str):
            result = json.loads(result)
        if not isinstance(result, dict):
            raise IncompletePage()
    except ValueError:
        raise IncompletePage() from None
    return result


@dataclass(frozen=True)
class WisprClient:
    command: tuple[str, ...]
    login: str

    @classmethod
    def for_profile(cls, profile: str) -> WisprClient:
        hermes = ("hermes", "-p", profile)
        return cls((*hermes, "hub-wispr", "call"), shlex.join((*hermes, "mcp", "login", "wispr")))

    async def call(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        child = await asyncio.to_thread(
            run_process,
            (*self.command, name, "--args", json.dumps(arguments, ensure_ascii=False)),
            Path.cwd(),
            "",
            os.environ,
            160,
        )
        if child.timed_out or child.exit_code:
            # A child diagnostic can contain response data.
            code = "TimeoutExpired" if child.timed_out else "CalledProcessError"
            raise WisprError(
                "Wispr gateway CLI failed", detail=ErrorDetail(code=child.start_error or code), stop_run=True
            )
        return _response(child.stdout, self.login)
