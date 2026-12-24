"""Run or control a hub's agent connector."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
from contextlib import suppress
from pathlib import Path

import httpx2
import uvicorn
from starlette.applications import Starlette
from starlette.types import ASGIApp

from hubhost.connector.audit import AuditEvent, AuditLog
from hubhost.connector.auth import AuthStore, OAuthProvider
from hubhost.connector.delivery import HermesDelivery
from hubhost.connector.gateway import GatewayClient, RunAuthor
from hubhost.connector.passphrase import read_passphrase, set_passphrase
from hubhost.connector.runs import ResultFields, RunManager, RunStore
from hubhost.connector.server import create_connector
from hubhost.connector.settings import ConnectorSettings, connector_settings
from hubhost.connector.state import file_lock, private_directory


def listener_config(app: ASGIApp, host: str, port: int) -> uvicorn.Config:
    return uvicorn.Config(
        app,
        host=host,
        port=port,
        log_level="error",
        access_log=False,
        # The tunnel connects from loopback and names the real caller in X-Forwarded-For.
        proxy_headers=True,
        forwarded_allow_ips="127.0.0.1,::1",
        server_header=False,
    )


async def listen(settings: ConnectorSettings, app: Starlette) -> None:
    server = uvicorn.Server(listener_config(app, settings.bind_host, settings.bind_port))
    try:
        await server.serve()
    except SystemExit:
        raise RuntimeError("HTTP service could not bind") from None
    if not server.started:
        raise RuntimeError("HTTP service did not start")


async def serve(settings: ConnectorSettings, key: str, instructions: str) -> None:
    audit = AuditLog(settings.state_dir / f"{settings.file_prefix}audit.jsonl", file_prefix=settings.slug)
    audit.record(AuditEvent(time.time(), "service", "starting", 0, 0))
    store = AuthStore(settings.state_dir, file_prefix=settings.file_prefix)
    with store.transaction():
        pass
    provider = OAuthProvider(store, settings.resource_url)
    agent = settings.agent
    if agent is None:
        await listen(settings, create_connector(settings, instructions, provider, None, audit))
        return
    async with httpx2.AsyncClient(timeout=10, trust_env=False, follow_redirects=False) as client:
        origin = f"{settings.slug}-connector"
        gateway = GatewayClient(
            client,
            agent.api_base_url,
            key,
            origin=origin,
            author=RunAuthor(origin, "Claude"),
            run_prefix=settings.file_prefix,
        )
        runs = RunManager(
            RunStore(settings.state_dir, run_prefix=settings.file_prefix, file_prefix=settings.file_prefix),
            gateway,
            delivery=HermesDelivery(agent.profile, agent.delivery_target),
            result_fields=ResultFields(f"{settings.slug}_result", delivery_reference="message_id"),
        )
        try:
            await runs.wait_for_gateway(wait_seconds=30)
            runs.resume_pending()
            await listen(settings, create_connector(settings, instructions, provider, runs, audit))
        finally:
            await runs.close()


def run_control(settings: ConnectorSettings, action: str) -> None:
    if action == "revoke-all":
        AuthStore(settings.state_dir, file_prefix=settings.file_prefix).revoke_all()
        return
    private_directory(settings.state_dir)
    path = settings.state_dir / "OFF"
    if action == "on":
        path.unlink(missing_ok=True)
    elif action == "off":
        with suppress(FileExistsError):
            path.touch(mode=0o600, exist_ok=False)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="hub-connector", description=__doc__)
    parser.add_argument("--settings", type=Path)
    parser.add_argument("--dry-run", action="store_true")
    actions = parser.add_subparsers(dest="action")
    for action in ("serve", "off", "on", "revoke-all"):
        actions.add_parser(action)
    passphrase = actions.add_parser("passphrase")
    passphrase.add_argument("operation", choices=["set"])
    args = parser.parse_args(argv)
    path = args.settings or os.environ.get("HUB_SETTINGS")
    if not path:
        parser.error("--settings or HUB_SETTINGS is required")

    reason = "settings_invalid"
    try:
        settings = connector_settings(Path(path).resolve())
        action = args.action or "serve"
        if action == "passphrase":
            reason = "passphrase_not_set"
            set_passphrase(settings.passphrase_file, dry_run=args.dry_run)
        elif args.dry_run:
            print(json.dumps({"status": "dry_run", "action": action, "resource": settings.resource_url}))
        elif action != "serve":
            reason = "control_failed"
            run_control(settings, action)
        else:
            key = ""
            if settings.agent is not None:
                reason = "api_key_unavailable"
                key = os.environ.get(settings.agent.api_key_env, "")
                if not key or not key.isascii() or not key.isprintable() or key != key.strip():
                    raise ValueError
            reason = "passphrase_unavailable"
            read_passphrase(settings.passphrase_file)
            reason = "instructions_unavailable"
            instructions = settings.instructions_file.read_text(encoding="utf-8")
            if not instructions.strip():
                raise ValueError
            reason = "connector_startup_failed"
            private_directory(settings.state_dir)
            with file_lock(settings.state_dir / "service.lock", blocking=False):
                asyncio.run(serve(settings, key, instructions))
    except (OSError, RuntimeError, TypeError, ValueError):
        print(json.dumps({"status": "error", "reason": reason}), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
