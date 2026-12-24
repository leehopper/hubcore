"""Durable run admission, polling, cancellation, retention, and delivery."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import secrets
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Literal, Protocol

from httpx2 import HTTPError, HTTPStatusError
from pydantic import ConfigDict, TypeAdapter

from hubhost.connector.auth import digest
from hubhost.connector.state import connector_off, file_lock, private_directory, private_file, write_private_json

TERMINAL = frozenset({"completed", "failed", "cancelled", "timed_out"})
NATIVE_FINISHED = TERMINAL | {"unknown", "interrupted"}
RunStatus = Literal["pending", "cancelling", "completed", "failed", "cancelled", "timed_out"]
DeliveryStatus = Literal[
    "disabled", "deferred", "pending", "sending", "thread_ready", "delivered", "failed", "unconfirmed"
]
RunResult = dict[str, Any]


@dataclass(frozen=True)
class ResultFields:
    next_tool: str
    delivery_reference: str = "delivery_reference"
    answer: str = "answer"


@dataclass
class RunRecord:
    __pydantic_config__ = ConfigDict(extra="forbid", allow_inf_nan=False)

    run_id: str
    client_hash: str
    session_id: str
    question: str
    created_at: float
    deadline: float
    status: RunStatus = "pending"
    upstream_id: str = ""
    answer: str = ""
    reason: str = ""
    finished_at: float = 0
    delivered_at: float = 0
    kind: Literal["ask", "tell"] = "ask"
    submission_started: bool = False
    upstream_attempts: int = 0
    upstream_retry_at: float = 0
    cancel_deadline: float = 0
    notify_after: float = 0
    delivery_status: DeliveryStatus = "disabled"
    delivery_reason: str = ""
    delivery_attempts: int = 0
    delivery_retry_at: float | None = 0
    delivery_reference: str = ""
    mirrored: bool | None = None

    def result(self, names: ResultFields) -> RunResult:
        result: RunResult = {
            "run_id": self.run_id,
            "session_id": self.session_id,
            "upstream_run_id": self.upstream_id or None,
            "status": self.status,
            "reason": self.reason,
            "delivery_status": self.delivery_status,
            "delivery_reason": self.delivery_reason,
            names.delivery_reference: self.delivery_reference or None,
            "mirrored": self.mirrored,
            "waiting_for_approval": self.reason == "approval_unavailable" and self.status == "cancelling",
        }
        if self.answer:
            result[names.answer] = self.answer
        if self.status not in TERMINAL:
            result["next_tool"] = names.next_tool
        return result

    @property
    def delivery_due(self) -> bool:
        return self.delivery_status not in {"disabled", "delivered"} and self.delivery_retry_at is not None


_RECORDS = TypeAdapter(dict[str, RunRecord])
_SESSIONS = TypeAdapter(dict[str, str])


@dataclass(frozen=True)
class RunLimits:
    wait_seconds: float = 20
    poll_seconds: float = 1
    run_seconds: float = 4 * 3600
    retention_seconds: float = 24 * 3600
    delivery_poll_seconds: float = 5
    stop_grace_seconds: float = 30


class RunStore:
    def __init__(
        self,
        directory: Path,
        clock: Callable[[], float] = time.time,
        *,
        run_prefix: str = "connector-",
        file_prefix: str = "",
        migrate: Callable[[dict[str, Any], float], dict[str, Any]] | None = None,
    ) -> None:
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", run_prefix):
            raise ValueError("Invalid run prefix")
        self.directory = directory
        self.clock = clock
        self.run_prefix = run_prefix
        self.file_prefix = file_prefix
        self.migrate = migrate
        self.limits = RunLimits()

    @property
    def off(self) -> bool:
        return connector_off(self.directory)

    def read_state(self, path: Path) -> tuple[dict[str, RunRecord], dict[str, str]]:
        try:
            private_file(path)
        except FileNotFoundError:
            return {}, {}
        try:
            rows = json.loads(path.read_bytes())
            sessions = _SESSIONS.validate_python(rows.pop("_sessions", {}), strict=True)
            if self.migrate is not None:
                now = self.clock()
                rows = {key: self.migrate(row, now) for key, row in rows.items()}
            records = _RECORDS.validate_json(json.dumps(rows), strict=True)
            for key, row in records.items():
                if key != row.run_id or sessions.setdefault(row.session_id, row.client_hash) != row.client_hash:
                    raise ValueError
            return records, sessions
        except (ValueError, TypeError, AttributeError, KeyError):
            raise ValueError("Invalid run state") from None

    @contextmanager
    def state(self) -> Iterator[tuple[dict[str, RunRecord], dict[str, str]]]:
        private_directory(self.directory)
        path = self.directory / f"{self.file_prefix}runs.json"
        with file_lock(self.directory / f"{self.file_prefix}runs.lock"):
            cutoff = self.clock() - self.limits.retention_seconds
            saved, sessions = self.read_state(path)
            records = {
                key: row
                for key, row in saved.items()
                if row.status not in TERMINAL
                or row.delivery_due
                or max(row.delivered_at, row.finished_at or row.created_at) > cutoff
            }
            yield records, sessions
            write_private_json(
                path,
                {"_sessions": sessions, **{key: asdict(row) for key, row in records.items()}},
                prefix=self.file_prefix.rstrip("-") or "connector",
            )

    @contextmanager
    def transaction(self) -> Iterator[dict[str, RunRecord]]:
        with self.state() as (records, _):
            yield records

    def records(self) -> list[RunRecord]:
        with self.transaction() as records:
            return list(records.values())

    def get(self, run_id: str) -> RunRecord | None:
        with self.transaction() as records:
            return records.get(run_id)

    def reserve(
        self,
        client: str,
        question: str,
        thread: str | None,
        *,
        kind: Literal["ask", "tell"] = "ask",
        delivery_status: DeliveryStatus = "disabled",
        notify_after: float = 0,
    ) -> RunRecord | None:
        with self.state() as (records, sessions):
            client_hash = digest(client)
            if kind == "ask" and any(
                row.client_hash == client_hash and row.kind == "ask" and row.status not in TERMINAL
                for row in records.values()
            ):
                return None
            run_id = secrets.token_hex(16)
            session = self.run_prefix + digest(client + ":" + (thread or run_id))[:32]
            if thread and sessions.get(thread) == client_hash:
                session = thread
            sessions[session] = client_hash
            now = self.clock()
            record = RunRecord(
                run_id,
                client_hash,
                session,
                question,
                now,
                now + self.limits.run_seconds,
                kind=kind,
                delivery_status=delivery_status,
                notify_after=notify_after,
            )
            records[run_id] = record
            return record

    def save(self, record: RunRecord) -> None:
        with self.transaction() as records:
            records[record.run_id] = record


@dataclass(frozen=True)
class NativeRun:
    run_id: str
    status: str
    answer: str = ""
    reason: str = ""


class RunBackend(Protocol):
    async def health(self) -> bool: ...
    async def submit(self, record: RunRecord) -> NativeRun: ...
    async def poll(self, run_id: str) -> NativeRun: ...
    async def stop(self, run_id: str) -> NativeRun: ...


@dataclass(frozen=True)
class DeliveryReceipt:
    status: Literal["thread_ready", "delivered", "failed", "unconfirmed"]
    reason: str = ""
    reference: str = ""
    mirrored: bool | None = None
    retry: bool = True
    retry_after: float = 0


class Delivery(Protocol):
    reconciles: bool

    async def deliver(self, record: RunRecord) -> DeliveryReceipt: ...


def delivery_retry_delay(attempts: int, retry_after: float = 0) -> float:
    return max(retry_after, float(min(300, 5 * 2 ** min(attempts, 6))))


def permanent_refusal(error: Exception) -> bool:
    if isinstance(error, HTTPStatusError):
        status = error.response.status_code
        return 400 <= status < 500 and status not in {408, 425, 429}
    return False


class RunManager:
    def __init__(
        self,
        store: RunStore,
        backend: RunBackend,
        limits: RunLimits | None = None,
        delivery: Delivery | None = None,
        *,
        delivery_mode: Literal["late", "always", "disabled"] = "late",
        result_fields: ResultFields = ResultFields("agent_result"),
    ) -> None:
        limits = limits or RunLimits()
        if (
            not 0 < limits.wait_seconds <= 20
            or min(
                limits.poll_seconds,
                limits.run_seconds,
                limits.retention_seconds,
                limits.delivery_poll_seconds,
                limits.stop_grace_seconds,
            )
            <= 0
        ):
            raise ValueError("Invalid run limits")
        self.store = store
        self.backend = backend
        self.limits = store.limits = limits
        self.delivery = delivery
        self.delivery_mode = delivery_mode
        self.result_fields = result_fields
        self.tasks: dict[str, asyncio.Task[None]] = {}

    async def health(self) -> bool:
        return await self.backend.health()

    def delivery_healthy(self) -> bool:
        return not any(row.delivery_status in {"failed", "unconfirmed"} for row in self.store.records())

    async def wait_for_gateway(self, *, wait_seconds: float) -> None:
        deadline = time.monotonic() + wait_seconds
        while not await self.health():
            if time.monotonic() >= deadline:
                raise RuntimeError("Gateway health probe failed")
            await asyncio.sleep(1)

    def resume_pending(self) -> None:
        for record in self.store.records():
            if record.status not in TERMINAL or record.delivery_due:
                self.schedule(record.run_id)

    async def close(self) -> None:
        tasks = list(self.tasks.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self.tasks.clear()

    def schedule(self, run_id: str) -> asyncio.Task[None]:
        task = self.tasks.get(run_id)
        if task is None or task.done():
            task = self.tasks[run_id] = asyncio.create_task(self.drive(run_id))
            task.add_done_callback(lambda finished: self.worker_finished(run_id, finished))
        return task

    def worker_finished(self, run_id: str, task: asyncio.Task[None]) -> None:
        if self.tasks.get(run_id) is task:
            self.tasks.pop(run_id)
        if not task.cancelled() and task.exception() is not None:
            logging.getLogger(__name__).error("Connector run worker failed: run=%s", run_id)

    async def ask(self, client_id: str, question: str, thread: str | None) -> RunResult:
        started = time.monotonic()
        if not question.strip() or len(question) > 12000 or (thread is not None and len(thread) > 128):
            return {"status": "refused", "reason": "invalid_question_or_thread"}
        if self.store.off:
            return {"status": "refused", "reason": "connector_off"}
        try:
            async with asyncio.timeout(self.limits.wait_seconds):
                healthy = await self.health()
        except TimeoutError:
            healthy = False
        if not healthy:
            return {"status": "refused", "reason": "lane_unavailable"}
        if self.store.off:
            return {"status": "refused", "reason": "connector_off"}
        remaining = max(0, self.limits.wait_seconds - (time.monotonic() - started))
        delivery_status: DeliveryStatus = "disabled"
        if self.delivery is not None and self.delivery_mode != "disabled":
            delivery_status = "deferred" if self.delivery_mode == "late" else "pending"
        record = self.store.reserve(
            client_id, question, thread, delivery_status=delivery_status, notify_after=self.store.clock() + remaining
        )
        if record is None:
            return {"status": "busy", "reason": "one_active_ask"}
        self.schedule(record.run_id)
        remaining = max(0, self.limits.wait_seconds - (time.monotonic() - started))
        return await self.result(client_id, record.run_id, wait_seconds=remaining)

    def tell(self, client_id: str, message: str) -> RunResult:
        if self.store.off:
            return {"status": "refused", "reason": "connector_off"}
        record = self.store.reserve(client_id, message, None, kind="tell")
        assert record is not None
        self.schedule(record.run_id)
        return {"status": "accepted", "run_id": record.run_id}

    async def result(self, client_id: str, run_id: str, *, wait_seconds: float | None = None) -> RunResult:
        if self.store.off:
            return {"status": "refused", "reason": "connector_off"}
        record = self.store.get(run_id)
        if record is None or record.client_hash != digest(client_id):
            return {"status": "not_found", "reason": "run_not_found"}
        if record.status not in TERMINAL:
            task = self.schedule(run_id)
            # A timed-out or disconnected request leaves its worker running.
            with suppress(TimeoutError):
                await asyncio.wait_for(
                    asyncio.shield(task),
                    timeout=self.limits.wait_seconds
                    if wait_seconds is None
                    else min(self.limits.wait_seconds, wait_seconds),
                )
        if self.store.off:
            return {"status": "refused", "reason": "connector_off"}
        record = self.store.get(run_id)
        return record.result(self.result_fields) if record else {"status": "not_found", "reason": "run_expired"}

    async def status(self, client_id: str, run_id: str) -> RunResult:
        return await self.result(client_id, run_id, wait_seconds=0)

    async def deliver(self, record: RunRecord) -> None:
        if self.store.off or (record.delivery_retry_at or 0) > self.store.clock():
            return
        if self.delivery is None:
            receipt = DeliveryReceipt("unconfirmed", "delivery_unavailable")
        elif record.delivery_status == "sending" and not self.delivery.reconciles:
            receipt = DeliveryReceipt("unconfirmed", "delivery_receipt_unavailable", retry=False)
        else:
            if not self.delivery.reconciles:
                record.delivery_status = "sending"
                self.store.save(record)
            receipt = await self.delivery.deliver(record)
        record.delivery_status, record.delivery_reason = receipt.status, receipt.reason
        record.delivery_reference = receipt.reference or record.delivery_reference
        record.mirrored = receipt.mirrored
        if receipt.status in {"failed", "unconfirmed"}:
            record.delivery_retry_at = (
                self.store.clock() + delivery_retry_delay(record.delivery_attempts, receipt.retry_after)
                if receipt.retry
                else None
            )
            record.delivery_attempts += 1
        else:
            record.delivery_attempts, record.delivery_retry_at = 0, 0
            if receipt.status == "delivered":
                record.delivered_at = self.store.clock()
        self.store.save(record)

    async def drive(self, run_id: str) -> None:
        while (record := self.store.get(run_id)) is not None:
            if record.status in TERMINAL:
                if not record.delivery_due:
                    return
                await self.deliver(record)
                if not record.delivery_due:
                    return
                await asyncio.sleep(self.limits.delivery_poll_seconds)
                continue
            remaining = record.deadline - self.store.clock()
            if (
                self.delivery_mode == "always"
                and record.status == "pending"
                and record.delivery_due
                and record.delivery_status != "thread_ready"
                and remaining > 0
            ):
                with suppress(TimeoutError):
                    async with asyncio.timeout(remaining):
                        await self.deliver(record)
            try:
                if await self.advance(record):
                    continue
            except (HTTPError, OSError):
                if record.status != "cancelling":
                    record.reason = "upstream_unavailable"
                self.store.save(record)
            except ValueError:
                self.finish(record, "failed", "invalid_upstream_response")
                continue
            deadline = record.cancel_deadline or record.deadline
            await asyncio.sleep(min(self.limits.poll_seconds, max(0, deadline - self.store.clock())))

    async def advance(self, record: RunRecord) -> bool:
        now = self.store.clock()
        reason = "connector_off" if self.store.off else "run_limit" if now >= record.deadline else ""
        if not record.upstream_id:
            if reason:
                self.finish(record, "timed_out" if reason == "run_limit" else "cancelled", reason)
                return True
            if now < record.upstream_retry_at:
                return False
            if not record.submission_started:
                record.submission_started = True
                self.store.save(record)
            remaining = record.deadline - self.store.clock()
            if self.store.off or remaining <= 0:
                return True
            try:
                async with asyncio.timeout(remaining):
                    native = await self.backend.submit(record)
            except (HTTPError, OSError) as error:
                if permanent_refusal(error):
                    self.finish(record, "failed", "upstream_submit_rejected")
                    return True
                record.reason = "upstream_unavailable"
                self.defer_upstream(record)
                return False
            record.upstream_id = native.run_id
            record.upstream_attempts, record.upstream_retry_at = 0, 0
            self.store.save(record)
            return True
        if not reason and record.status != "cancelling":
            async with asyncio.timeout(max(0, record.deadline - self.store.clock())):
                native = await self.backend.poll(record.upstream_id)
            if native.status in {"waiting_for_approval", "waiting_for_input"}:
                reason = (
                    "approval_unavailable" if native.status == "waiting_for_approval" else "interaction_unavailable"
                )
            elif native.status in NATIVE_FINISHED:
                self.finish_native(record, native)
                return True
            else:
                record.reason = native.reason
                self.store.save(record)
                return False

        if not record.cancel_deadline:
            record.status, record.reason = "cancelling", reason or record.reason
            grace = self.limits.stop_grace_seconds
            record.cancel_deadline = min(self.store.clock() + grace, record.deadline + grace)
            record.upstream_attempts, record.upstream_retry_at = 0, 0
            self.store.save(record)
        return await self.cancel(record)

    def defer_upstream(self, record: RunRecord) -> None:
        delay = min(30, self.limits.poll_seconds * 2 ** min(record.upstream_attempts, 15))
        record.upstream_attempts += 1
        record.upstream_retry_at = self.store.clock() + delay
        self.store.save(record)

    async def cancel(self, record: RunRecord) -> bool:
        now = self.store.clock()
        if now >= record.cancel_deadline:
            self.finish(record, "timed_out", "stop_unconfirmed")
            return True
        if now < record.upstream_retry_at:
            return False
        rejected = False
        try:
            async with asyncio.timeout(record.cancel_deadline - now):
                stopped = await self.backend.stop(record.upstream_id)
        except (HTTPError, OSError) as error:
            rejected = permanent_refusal(error)
            stopped = None
        remaining = record.cancel_deadline - self.store.clock()
        if remaining > 0 and (stopped is None or stopped.status not in NATIVE_FINISHED):
            try:
                async with asyncio.timeout(remaining):
                    stopped = await self.backend.poll(record.upstream_id)
            except (HTTPError, OSError):
                stopped = None
        if stopped is not None and stopped.status in NATIVE_FINISHED:
            if stopped.status in {"unknown", "interrupted"} or (
                stopped.status in {"completed", "failed"} and record.reason in {"connector_off", "run_limit"}
            ):
                self.finish_native(record, stopped)
            else:
                self.finish(record, "timed_out" if record.reason == "run_limit" else "cancelled", record.reason)
            return True
        if rejected:
            self.finish(record, "failed", "upstream_stop_rejected")
            return True
        self.defer_upstream(record)
        return False

    def finish_native(self, record: RunRecord, native: NativeRun) -> None:
        status: RunStatus = "failed"
        if native.status in ("completed", "failed", "cancelled", "timed_out"):
            status = native.status
        reason = native.reason or ("runtime_outcome_unknown" if native.status in {"unknown", "interrupted"} else "")
        self.finish(record, status, reason, native.answer)

    def finish(self, record: RunRecord, status: RunStatus, reason: str, answer: str = "") -> None:
        record.status, record.reason, record.answer = status, reason, answer[:60000]
        record.finished_at = self.store.clock()
        if record.delivery_status == "deferred":
            record.delivery_status = "pending" if record.finished_at >= record.notify_after else "disabled"
        self.store.save(record)
