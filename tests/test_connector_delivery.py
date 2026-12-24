from __future__ import annotations

from typing import Any

import pytest

from hubhost.connector.delivery import HermesDelivery, parse_receipt
from hubhost.connector.runs import RunRecord


@pytest.mark.parametrize(
    ("stdout", "returncode", "reason"),
    [
        (b"not JSON", 0, "delivery_receipt_unavailable"),
        (b"[]", 1, "delivery_receipt_unavailable"),
        (b'{"delivery":"uncertain","retryable":true}', 1, "delivery_receipt_unavailable"),
        (b'{"unexpected":true}', 0, "delivery_receipt_unavailable"),
        (b'{"success":true}', 1, "delivery_receipt_unavailable"),
        (b'{"delivery":"partial","retryable":true}', 1, "partial_delivery"),
        (b'{"delivered_message_ids":["one"],"retryable":true}', 1, "partial_delivery"),
    ],
)
def test_ambiguous_or_partial_receipts_never_retry(stdout: bytes, returncode: int, reason: str) -> None:
    receipt = parse_receipt(stdout, returncode)
    assert receipt.status == "unconfirmed"
    assert receipt.reason == reason
    assert receipt.retry is False


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.mark.anyio
async def test_send_timeout_reaps_the_process_and_never_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    actions: list[str] = []

    class Process:
        async def communicate(self) -> tuple[bytes, bytes]:
            raise TimeoutError

        def kill(self) -> None:
            actions.append("killed")

        async def wait(self) -> None:
            actions.append("reaped")

    async def launch(*_args: str, **_kwargs: Any) -> Process:
        return Process()

    monkeypatch.setattr("hubhost.connector.delivery.asyncio.create_subprocess_exec", launch)
    record = RunRecord("run", "client", "session", "Question?", 1, 2, answer="Answer.")
    delivery = await HermesDelivery("fixture", "telegram:123").deliver(record)
    assert delivery.status == "unconfirmed"
    assert delivery.reason == "delivery_receipt_unavailable"
    assert delivery.retry is False
    assert actions == ["killed", "reaped"]
