"""Authenticated client for a profile's Hermes run endpoints."""

from __future__ import annotations

import re
from contextlib import suppress
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

import httpx2

from hubhost.connector.runs import NativeRun, RunRecord


def loopback_gateway_url(url: str) -> str:
    route = urlsplit(url)
    if (
        route.scheme != "http"
        or route.hostname not in {"127.0.0.1", "::1", "localhost"}
        or route.username is not None
        or route.query
        or route.fragment
        or not route.port
    ):
        raise ValueError("The gateway route must use loopback HTTP with an explicit port")
    return url.rstrip("/")


@dataclass(frozen=True)
class RunAuthor:
    id: str
    name: str
    is_bot: bool = True


def parse_native_run(value: Any) -> NativeRun:
    if not isinstance(value, dict):
        raise ValueError("Invalid upstream run response")
    run_id, status, output = value.get("run_id"), value.get("status"), value.get("output", "")
    if not isinstance(run_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", run_id):
        raise ValueError("Invalid upstream run identity")
    if (
        not isinstance(status, str)
        or status
        not in {
            "started",
            "queued",
            "claimed",
            "running",
            "waiting_for_approval",
            "waiting_for_input",
            "completed",
            "failed",
            "cancelled",
            "stopping",
            "unknown",
            "interrupted",
        }
        or not isinstance(output, str)
    ):
        raise ValueError("Invalid upstream run status")
    reason = value.get("reason")
    if not isinstance(reason, str) or not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", reason):
        reason = "upstream_failed" if status == "failed" else ""
    controls = value.get("pending_controls")
    if (
        status == "running"
        and isinstance(controls, list)
        and any(isinstance(control, dict) and control.get("kind") == "clarify" for control in controls)
    ):
        status = "waiting_for_input"
    return NativeRun(run_id, status, output, reason)


class GatewayClient:
    def __init__(
        self,
        client: httpx2.AsyncClient,
        base_url: str,
        bearer_key: str,
        *,
        origin: str,
        author: RunAuthor,
        run_prefix: str = "connector-",
        model_fields: dict[str, Any] | None = None,
    ) -> None:
        self.client = client
        self.base_url = loopback_gateway_url(base_url)
        self.headers = {"Authorization": f"Bearer {bearer_key}"}
        self.origin = origin
        self.author = author
        self.run_prefix = run_prefix
        self.model_fields = model_fields or {}

    async def health(self) -> bool:
        try:
            await self.jobs()
        except (httpx2.HTTPError, ValueError):
            return False
        return True

    async def jobs(self) -> list[dict[str, Any]]:
        reply = await self.client.get(
            self.base_url + "/api/jobs", params={"include_disabled": "true"}, headers=self.headers
        )
        reply.raise_for_status()
        payload = reply.json()
        jobs = payload.get("jobs") if isinstance(payload, dict) else None
        if not isinstance(jobs, list) or any(not isinstance(job, dict) for job in jobs):
            raise ValueError("Invalid gateway jobs response")
        return jobs

    async def submit(self, record: RunRecord) -> NativeRun:
        reply = await self.client.post(
            self.base_url + "/v1/runs",
            headers={
                **self.headers,
                "Idempotency-Key": self.run_prefix + record.run_id,
                "X-Hermes-Task-Origin": self.origin,
            },
            json={
                **self.model_fields,
                "input": record.question,
                "session_id": record.session_id,
                "author": {"id": self.author.id, "name": self.author.name, "is_bot": self.author.is_bot},
            },
        )
        reply.raise_for_status()
        return parse_native_run(reply.json())

    async def poll(self, run_id: str) -> NativeRun:
        return await self.read_run("GET", run_id)

    async def stop(self, run_id: str) -> NativeRun:
        return await self.read_run("POST", run_id, "/stop")

    async def read_run(self, method: str, run_id: str, suffix: str = "") -> NativeRun:
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", run_id):
            raise ValueError("Invalid upstream run identity")
        reply = await self.client.request(
            method,
            self.base_url + "/v1/runs/" + run_id + suffix,
            headers=self.headers,
            json={} if suffix else None,
        )
        if method == "GET" and reply.status_code == 404:
            return NativeRun(run_id, "unknown", reason="runtime_run_missing")
        reply.raise_for_status()
        payload = reply.json()
        result = parse_native_run(payload)
        if result.run_id != run_id:
            raise ValueError("Upstream run identity changed")
        if result.status == "unknown":
            await self.resolve_unknown(run_id, payload)
        return result

    async def resolve_unknown(self, run_id: str, payload: dict[str, Any]) -> None:
        admission = payload.get("admission_id")
        generation = payload.get("execution_generation")
        if not isinstance(admission, str) or not admission or type(generation) is not int:
            return
        # Hermes leaves later turns queued until the exact lost admission is acknowledged.
        with suppress(httpx2.HTTPError):
            reply = await self.client.post(
                self.base_url + "/v1/runs/" + run_id + "/resolve-unknown",
                headers=self.headers,
                json={"admission_id": admission, "execution_generation": generation},
            )
            reply.raise_for_status()
