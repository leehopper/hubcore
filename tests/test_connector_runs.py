from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field
from pathlib import Path

import httpx2 as httpx
import pytest

from hubhost.connector.gateway import GatewayClient, RunAuthor, loopback_gateway_url, parse_native_run
from hubhost.connector.runs import DeliveryReceipt, NativeRun, ResultFields, RunLimits, RunManager, RunRecord, RunStore


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@dataclass
class Backend:
    finished: asyncio.Event = field(default_factory=asyncio.Event)
    admitted: asyncio.Event = field(default_factory=asyncio.Event)
    jobs: dict[str, str] = field(default_factory=dict)
    cancelled: set[str] = field(default_factory=set)
    healthy: bool = True
    poll_unavailable: bool = False
    disconnect_once: bool = False
    answer: str = "Found the answer in wiki/knowledge/fixture.md."

    async def health(self) -> bool:
        return self.healthy

    async def submit(self, record: RunRecord) -> NativeRun:
        upstream_id = self.jobs.setdefault(record.run_id, "native_" + record.run_id)
        self.admitted.set()
        if self.disconnect_once:
            self.disconnect_once = False
            raise httpx.ConnectError("Fixture disconnect after admission")
        return NativeRun(upstream_id, "queued")

    async def poll(self, run_id: str) -> NativeRun:
        if self.poll_unavailable:
            raise httpx.ConnectError("Fixture status route unavailable")
        if run_id in self.cancelled:
            return NativeRun(run_id, "cancelled")
        return NativeRun(run_id, "completed", self.answer) if self.finished.is_set() else NativeRun(run_id, "running")

    async def stop(self, run_id: str) -> NativeRun:
        if self.finished.is_set():
            return NativeRun(run_id, "completed", self.answer)
        self.cancelled.add(run_id)
        return NativeRun(run_id, "cancelled")


def manager(tmp_path: Path, backend: Backend) -> RunManager:
    return RunManager(
        RunStore(tmp_path / "state"),
        backend,
        RunLimits(wait_seconds=0.05, poll_seconds=0.002),
        result_fields=ResultFields("fixture_result"),
    )


@pytest.mark.anyio
async def test_pending_late_collection_ownership_and_one_active_ask(tmp_path: Path) -> None:
    backend = Backend()
    runs = manager(tmp_path, backend)
    runs.resume_pending()
    try:
        pending = await runs.ask("client-a", "What do we know about the fixture?", "thread")
        assert pending["status"] == "pending"
        assert pending["next_tool"] == "fixture_result"
        assert (await runs.ask("client-a", "Another question", None))["status"] == "busy"
        assert (await runs.result("client-b", pending["run_id"]))["status"] == "not_found"
        first, second = await asyncio.gather(
            runs.result("client-a", pending["run_id"]), runs.result("client-a", pending["run_id"])
        )
        assert first["run_id"] == second["run_id"]
        assert first["status"] == "pending"
        backend.finished.set()
        complete = await runs.result("client-a", pending["run_id"])
        assert complete["status"] == "completed"
        assert "wiki/knowledge/fixture.md" in complete["answer"]
    finally:
        await runs.close()


@pytest.mark.anyio
async def test_disconnect_does_not_cancel_the_backend_work(tmp_path: Path) -> None:
    backend = Backend()
    runs = manager(tmp_path, backend)
    runs.resume_pending()
    request = asyncio.create_task(runs.ask("client", "A deep question", None))
    try:
        await asyncio.wait_for(backend.admitted.wait(), timeout=1)
        request.cancel()
        with pytest.raises(asyncio.CancelledError):
            await request
        record = runs.store.records()[0]
        backend.finished.set()
        assert (await runs.result("client", record.run_id))["status"] == "completed"
        assert backend.cancelled == set()
    finally:
        await runs.close()


@pytest.mark.anyio
async def test_restart_resumes_pending_work_and_expires_collected_results(tmp_path: Path) -> None:
    backend = Backend()
    before = manager(tmp_path, backend)
    pending = await before.ask("client", "Question", "thread")
    record = before.store.get(pending["run_id"])
    assert record is not None
    native_id = record.upstream_id
    await before.close()
    after = manager(tmp_path, backend)
    after.resume_pending()
    try:
        assert (await after.ask("client", "Question", None))["status"] == "busy"
        backend.finished.set()
        assert (await after.result("client", pending["run_id"]))["status"] == "completed"
        record = after.store.get(pending["run_id"])
        assert record is not None
        assert record.upstream_id == native_id
        expires = record.finished_at + 86401
        after.store.clock = lambda: expires
        assert (await after.result("client", pending["run_id"]))["status"] == "not_found"
    finally:
        await after.close()


@pytest.mark.anyio
async def test_absolute_deadline_cancels_and_releases_the_ask_slot(tmp_path: Path) -> None:
    backend = Backend()
    runs = manager(tmp_path, backend)
    pending = await runs.ask("client", "Question", None)
    try:
        record = runs.store.get(pending["run_id"])
        assert record is not None
        runs.store.clock = lambda: record.deadline + 1
        backend.poll_unavailable = True
        result = await runs.result("client", record.run_id)
        assert result["status"] == "timed_out"
        assert result["reason"] == "run_limit"
        assert record.upstream_id in backend.cancelled
        backend.finished.set()
        backend.poll_unavailable = False
        assert (await runs.ask("client", "Next question", None))["status"] == "completed"
    finally:
        await runs.close()


@pytest.mark.anyio
async def test_submit_disconnect_and_restart_reuses_idempotent_admission(tmp_path: Path) -> None:
    backend = Backend(disconnect_once=True)
    before = manager(tmp_path, backend)
    pending = await before.ask("client", "Question", None)
    await before.close()
    after = manager(tmp_path, backend)
    after.resume_pending()
    try:
        backend.finished.set()
        assert (await after.result("client", pending["run_id"]))["status"] == "completed"
        assert set(backend.jobs) == {pending["run_id"]}
    finally:
        await after.close()


@pytest.mark.anyio
async def test_answer_cap_kill_switch_and_unhealthy_lane(tmp_path: Path) -> None:
    backend = Backend(answer="x" * 60001)
    backend.finished.set()
    runs = manager(tmp_path, backend)
    try:
        answer = await runs.ask("client", "Question", None)
        assert answer["answer"] == "x" * 60000
        (runs.store.directory / "OFF").touch()
        assert (await runs.ask("client", "Question", None))["reason"] == "connector_off"
    finally:
        await runs.close()
    backend.healthy = False
    with pytest.raises(RuntimeError):
        await runs.wait_for_gateway(wait_seconds=0)


@pytest.mark.anyio
async def test_results_remain_available_for_a_full_day_after_completion(tmp_path: Path) -> None:
    backend = Backend()
    now = 1_800_000_000.0
    runs = RunManager(
        RunStore(tmp_path / "state", lambda: now),
        backend,
        RunLimits(wait_seconds=0.02, poll_seconds=0.002),
    )
    try:
        pending = await runs.ask("client", "Question", None)
        now += 500
        backend.finished.set()
        assert (await runs.result("client", pending["run_id"]))["status"] == "completed"
        now += 86400 - 1
        assert (await runs.result("client", pending["run_id"]))["status"] == "completed"
        now += 2
        assert (await runs.result("client", pending["run_id"]))["status"] == "not_found"
    finally:
        await runs.close()


@pytest.mark.anyio
async def test_ask_wait_budget_includes_lane_health_check(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    backend = Backend()

    async def slow_health() -> bool:
        await asyncio.sleep(0.2)
        return True

    monkeypatch.setattr(backend, "health", slow_health)
    runs = RunManager(RunStore(tmp_path / "state"), backend, RunLimits(wait_seconds=0.3, poll_seconds=0.002))
    try:
        pending = await asyncio.wait_for(runs.ask("client", "Question", None), timeout=0.4)
        assert pending["status"] == "pending"
        assert backend.cancelled == set()
    finally:
        await runs.close()


@pytest.mark.anyio
async def test_restart_collects_a_finished_answer_after_the_ask_deadline(tmp_path: Path) -> None:
    backend = Backend()
    before = manager(tmp_path, backend)
    pending = await before.ask("client", "Question", None)
    await before.close()
    backend.finished.set()
    after = manager(tmp_path, backend)
    record = after.store.get(pending["run_id"])
    assert record is not None
    after.store.clock = lambda: record.deadline + 1
    after.resume_pending()
    try:
        answer = await after.result("client", pending["run_id"])
        assert answer["status"] == "completed"
        assert answer["answer"] == backend.answer
        assert backend.cancelled == set()
    finally:
        await after.close()


@pytest.mark.parametrize("status", ["started", "claimed"])
def test_gateway_accept_and_queue_statuses_parse_as_in_progress(status: str) -> None:
    assert parse_native_run({"run_id": "run_fixture", "status": status}).status == status


@pytest.mark.anyio
async def test_ask_slots_are_scoped_to_clients(tmp_path: Path) -> None:
    backend = Backend()
    runs = manager(tmp_path, backend)
    try:
        first = await runs.ask("first-client", "Question one", "thread")
        second = await runs.ask("second-client", "Question two", "thread")
        assert first["status"] == second["status"] == "pending"
        assert first["session_id"] != second["session_id"]
        assert (await runs.ask("first-client", "Another one", None))["reason"] == "one_active_ask"
    finally:
        await runs.close()


@dataclass
class ThreadDelivery:
    receipts: list[tuple[str, str]] = field(default_factory=list)
    reconciles: bool = True

    async def deliver(self, record: RunRecord) -> DeliveryReceipt:
        self.receipts.append((record.run_id, record.status))
        status = "delivered" if record.status == "completed" else "thread_ready"
        return DeliveryReceipt(status, reference="fixture-thread")


@pytest.mark.anyio
async def test_thread_delivery_can_post_then_update_the_same_exchange(tmp_path: Path) -> None:
    backend, delivery = Backend(), ThreadDelivery()
    runs = RunManager(
        RunStore(tmp_path / "state"),
        backend,
        RunLimits(wait_seconds=0.05, poll_seconds=0.002),
        delivery,
        delivery_mode="always",
        result_fields=ResultFields("fixture_result", "thread_url", "output"),
    )
    try:
        started = await runs.ask("client", "Question", None)
        assert started["delivery_status"] == "thread_ready"
        assert started["thread_url"] == "fixture-thread"
        assert started["next_tool"] == "fixture_result"
        backend.finished.set()
        final = await runs.result("client", started["run_id"])
        assert final["delivery_status"] == "delivered"
        assert final["output"] == backend.answer
        assert delivery.receipts == [(started["run_id"], "pending"), (started["run_id"], "completed")]
    finally:
        await runs.close()


@pytest.mark.anyio
async def test_restart_reconciles_unconfirmed_delivery_past_retention(tmp_path: Path) -> None:
    backend, delivery = Backend(), ThreadDelivery()
    now = 1_800_000_000.0
    store = RunStore(tmp_path / "state", lambda: now)
    record = store.reserve("client", "Question", None, delivery_status="pending")
    assert record is not None
    record.status, record.finished_at = "completed", now
    record.delivery_status = "unconfirmed"
    store.save(record)
    now += 86401
    runs = RunManager(store, backend, RunLimits(delivery_poll_seconds=0.002), delivery, delivery_mode="always")
    try:
        assert not runs.delivery_healthy()
        runs.resume_pending()
        async with asyncio.timeout(1):
            while (await runs.status("client", record.run_id))["delivery_status"] != "delivered":
                await asyncio.sleep(0.005)
        assert runs.delivery_healthy()
        assert delivery.receipts == [(record.run_id, "completed")]
        assert store.get(record.run_id) is not None
        now += 86401
        assert (await runs.status("client", record.run_id))["status"] == "not_found"
    finally:
        await runs.close()


@pytest.mark.anyio
async def test_restart_does_not_repeat_unconfirmed_nonreconcilable_send(tmp_path: Path) -> None:
    backend = Backend()
    store = RunStore(tmp_path / "state")
    record = store.reserve("client", "Question", None, delivery_status="pending")
    assert record is not None
    record.status, record.finished_at = "completed", store.clock()
    record.delivery_status = "sending"
    store.save(record)
    delivery = ThreadDelivery(reconciles=False)
    runs = RunManager(store, backend, RunLimits(delivery_poll_seconds=0.002), delivery)
    try:
        runs.resume_pending()
        async with asyncio.timeout(1):
            while (await runs.status("client", record.run_id))["delivery_status"] != "unconfirmed":
                await asyncio.sleep(0.005)
        assert not delivery.receipts
        assert (await runs.status("client", record.run_id))["delivery_reason"] == "delivery_receipt_unavailable"
    finally:
        await runs.close()


@pytest.mark.parametrize(
    "url",
    [
        "https://127.0.0.1:8642",
        "http://example.test:8642",
        "http://127.0.0.1",
        "http://operator@127.0.0.1:8642",
        "http://127.0.0.1:8642?other=1",
        "http://127.0.0.1:8642#other",
    ],
)
def test_gateway_rejects_unsafe_routes(url: str) -> None:
    with pytest.raises(ValueError, match="loopback HTTP"):
        loopback_gateway_url(url)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("route", "code", "expected"),
    [
        ("submit", 401, "upstream_submit_rejected"),
        ("stop", 401, "upstream_stop_rejected"),
        ("stop", 409, "runtime_outcome_unknown"),
    ],
)
async def test_permanent_rejection_releases_the_slot_and_unknown_is_resolved(
    tmp_path: Path, route: str, code: int, expected: str
) -> None:
    posts, polls, stops = 0, 0, 0
    resolved: list[dict[str, object]] = []
    sessions: list[str] = []

    def reply(request: httpx.Request) -> httpx.Response:
        nonlocal posts, polls, stops
        path = request.url.path
        if path == "/api/jobs":
            return httpx.Response(200, json={"jobs": []})
        if path == "/v1/runs":
            posts += 1
            sessions.append(json.loads(request.content)["session_id"])
            if route == "submit" and posts == 1:
                return httpx.Response(code)
            if posts == 2 and code == 409:
                assert resolved == [{"admission_id": "admission-1", "execution_generation": 4}]
            return httpx.Response(202, json={"run_id": f"native_{posts}", "status": "queued"})
        if path.endswith("/stop"):
            stops += 1
            return httpx.Response(
                code, json={"error": {"code": "unknown_execution" if code == 409 else "unauthorized"}}
            )
        if path.endswith("/resolve-unknown"):
            resolved.append(json.loads(request.content))
            return httpx.Response(200)
        if path == "/v1/runs/native_2":
            return httpx.Response(200, json={"run_id": "native_2", "status": "completed", "output": "Next answer"})
        assert path == "/v1/runs/native_1"
        polls += 1
        status = "waiting_for_approval" if polls == 1 else "unknown" if code == 409 else "running"
        return httpx.Response(
            200,
            json={"run_id": "native_1", "status": status, "admission_id": "admission-1", "execution_generation": 4},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as client:
        backend = GatewayClient(
            client, "http://127.0.0.1:8642", "fixture", origin="fixture", author=RunAuthor("fixture", "Fixture")
        )
        runs = RunManager(RunStore(tmp_path / "state"), backend, RunLimits(wait_seconds=0.15, poll_seconds=0.005))
        try:
            first = await runs.ask("client", "First question", "thread")
            assert first["status"] == "failed"
            assert first["reason"] == expected
            assert posts == 1
            assert (stops, polls) == ((1, 2) if route == "stop" else (0, 0))
            second = await runs.ask("client", "Next question", first["session_id"])
            assert second["status"] == "completed"
            assert second["answer"] == "Next answer"
            assert sessions[0] == sessions[1]
        finally:
            await runs.close()


@pytest.mark.anyio
@pytest.mark.parametrize("limit", ["off", "submit_deadline", "stop_deadline"])
async def test_gateway_outage_backs_off_and_releases_the_slot_at_the_limit(
    tmp_path: Path, limit: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend = Backend()
    now = 1_800_000_000.0
    attempts: list[float] = []
    down = True

    async def submit(record: RunRecord) -> NativeRun:
        if down and limit != "stop_deadline":
            attempts.append(now)
            raise httpx.ConnectError("Gateway offline")
        return await Backend.submit(backend, record)

    async def stop(_run_id: str) -> NativeRun:
        attempts.append(now)
        raise httpx.ConnectError("Gateway offline")

    async def wait_for_attempts(count: int) -> None:
        async with asyncio.timeout(1):
            while len(attempts) < count:
                await asyncio.sleep(0.002)

    monkeypatch.setattr(backend, "submit", submit)
    monkeypatch.setattr(backend, "stop", stop)
    runs = RunManager(
        RunStore(tmp_path / "state", lambda: now),
        backend,
        RunLimits(wait_seconds=0.05, poll_seconds=0.01),
    )
    try:
        pending = await runs.ask("client", "First question", None)
        assert pending["status"] == "pending"
        run_id = pending["run_id"]
        record = runs.store.get(run_id)
        assert record is not None
        if limit == "stop_deadline":
            now = record.deadline
        await wait_for_attempts(1)
        now += 0.005
        await asyncio.sleep(0.035)
        assert len(attempts) == 1
        now += 0.006
        await wait_for_attempts(2)
        now += 0.011
        await asyncio.sleep(0.035)
        assert len(attempts) == 2
        now += 0.01
        await wait_for_attempts(3)

        down = False
        if limit == "off":
            off = runs.store.directory / "OFF"
            off.touch()
            async with asyncio.timeout(1):
                while (stored := runs.store.get(run_id)) is not None and stored.status != "cancelled":
                    await asyncio.sleep(0.002)
            assert stored is not None and stored.reason == "connector_off"
            off.unlink()
        else:
            now = record.deadline + runs.limits.stop_grace_seconds
            final = await runs.result("client", run_id)
            assert final["status"] == "timed_out"
            assert final["reason"] == ("stop_unconfirmed" if limit == "stop_deadline" else "run_limit")
        assert len(attempts) == 3
        if limit != "stop_deadline":
            assert run_id not in backend.jobs
        backend.finished.set()
        assert (await runs.ask("client", "Next question", None))["status"] == "completed"
    finally:
        await runs.close()


@pytest.mark.anyio
@pytest.mark.parametrize("legacy_state", [False, True])
async def test_issued_session_id_survives_run_expiry_and_remains_client_scoped(
    tmp_path: Path, legacy_state: bool
) -> None:
    backend = Backend()
    backend.finished.set()
    now = 1_800_000_000.0
    state = tmp_path / "state"
    runs = RunManager(RunStore(state, lambda: now), backend)
    first = await runs.ask("owner", "First question", "thread")
    await runs.close()
    if legacy_state:
        path = state / "runs.json"
        legacy = json.loads(path.read_text())
        legacy.pop("_sessions")
        path.write_text(json.dumps(legacy))
    now += 86401
    restarted = RunManager(RunStore(state, lambda: now), backend)
    try:
        assert (await restarted.result("owner", first["run_id"]))["status"] == "not_found"
        same = await restarted.ask("owner", "Follow up", first["session_id"])
        assert same["session_id"] == first["session_id"]
        stranger = await restarted.ask("stranger", "Follow up", first["session_id"])
        assert stranger["session_id"] != first["session_id"]
    finally:
        await restarted.close()
