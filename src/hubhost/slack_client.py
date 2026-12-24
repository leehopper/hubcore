"""Build Slack SDK clients with bounded retry waits and private diagnostics."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from urllib.error import URLError

from slack_sdk import WebClient
from slack_sdk.http_retry import (
    BackoffRetryIntervalCalculator,
    ConnectionErrorRetryHandler,
    HttpRequest,
    HttpResponse,
    RetryHandler,
    RetryState,
)

# Slack can signal throttling in HTTP 429 or in a successful HTTP response body.
SLACK_MAX_RETRIES = 2
RATELIMIT_SLEEP_SECONDS = 30
RATELIMIT_SLEEP_CAP = 60


class _SlackRateLimit(RetryHandler):
    """Retry the body signal too and keep both forms inside the run's wait cap."""

    def __init__(
        self,
        defer_long_waits: bool,
        report_retry: Callable[[str], None] | None,
        sleep: Callable[[float], None],
    ) -> None:
        super().__init__(max_retry_count=SLACK_MAX_RETRIES)
        self.defer_long_waits = defer_long_waits
        self.report_retry = report_retry
        self.sleep = sleep

    @staticmethod
    def delay(response: HttpResponse) -> float:
        if response.status_code == 429:
            headers = {name.lower(): values for name, values in response.headers.items()}
            return int(headers.get("retry-after", ["10"])[0])
        hint = (response.body or {}).get("retry_after")
        return hint if isinstance(hint, (int, float)) and hint > 0 else RATELIMIT_SLEEP_SECONDS

    def can_retry(
        self,
        *,
        state: RetryState,
        request: HttpRequest,  # SDK handler signature
        response: HttpResponse | None = None,
        error: Exception | None = None,  # SDK handler signature
    ) -> bool:
        if response is None:
            return False
        if response.status_code == 429:
            attempts = state.current_attempt
        else:
            body = response.body or {}
            if response.status_code != 200 or body.get("ok") or body.get("error") != "ratelimited":
                return False
            attempts = (state.custom_values or {}).get("body_retries", 0)
        return attempts < self.max_retry_count and (
            not self.defer_long_waits or self.delay(response) <= RATELIMIT_SLEEP_CAP
        )

    def prepare_for_next_attempt(
        self,
        *,
        state: RetryState,
        request: HttpRequest,
        response: HttpResponse | None = None,
        error: Exception | None = None,  # SDK handler signature
    ) -> None:
        assert response is not None  # can_retry requires a response
        delay = min(self.delay(response), RATELIMIT_SLEEP_CAP)
        if response.status_code == 429:
            state.increment_current_attempt()
        else:
            api = request.url.rsplit("/", 1)[-1]
            retries = (state.custom_values or {}).get("body_retries", 0) + 1
            state.custom_values = {"body_retries": retries}
            # Each body retry gets the same transport retry allowance as the first request.
            state.current_attempt = 0
            if self.report_retry is not None:
                self.report_retry(
                    f"[slack] {api} ratelimited (body) — retry {retries}/{self.max_retry_count} in {delay:.0f}s"
                )
        self.sleep(delay)
        state.next_attempt_requested = True


def slack_client(
    token: str,
    *,
    timeout: int = 15,
    for_writes: bool = False,
    report_retry: Callable[[str], None] | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> WebClient:
    """Let writers handle lost acknowledgments and throttles beyond the inline wait cap."""
    handlers: list[RetryHandler] = []
    if not for_writes:
        handlers.append(
            ConnectionErrorRetryHandler(
                max_retry_count=SLACK_MAX_RETRIES,
                interval_calculator=BackoffRetryIntervalCalculator(backoff_factor=2),
                error_types=[URLError, TimeoutError, ConnectionResetError],
            )
        )
    handlers.append(_SlackRateLimit(for_writes, report_retry, sleep))
    return WebClient(
        token=token,
        timeout=timeout,
        # SDK diagnostics can contain request text, credentials and response bodies.
        logger=logging.Logger(__name__, level=logging.CRITICAL),  # isolate SDK logs
        retry_handlers=handlers,
    )
