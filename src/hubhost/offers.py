"""Offer captured sources and documents through the hub command."""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import NamedTuple

from hubhost.process import CommandResult, run_process


def _run_batch(
    binary: Path, settings: Path, step: str, rows: list[dict], timeout_seconds: float, *options: str
) -> CommandResult:
    with tempfile.TemporaryDirectory(prefix=f"hub-{step}-") as scratch:
        batch = Path(scratch) / "batch.jsonl"
        batch.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows), encoding="utf-8")
        command = [str(binary), "--settings", str(settings), step, "--batch", str(batch), *options]
        return run_process(command, settings.parent, "", os.environ, timeout_seconds)


class Offered(NamedTuple):
    problem: str = ""
    # Indexes into the offered rows of those the hub refused; empty when it failed as a whole.
    refused: list[int] = []  # noqa: RUF012  # read-only default of a NamedTuple
    # A call that timed out may have queued rows, so its outcome is unknown.
    timed_out: bool = False


def offer_detail(binary: Path, settings: Path, rows: list[dict], timeout_seconds: float = 300) -> Offered:
    """Queue the rows in one call. The core queues the rows it accepts even when it refuses others."""
    if not rows:
        return Offered()
    result = _run_batch(binary, settings, "enqueue", rows, timeout_seconds)
    if result.timed_out or result.exit_code:
        problem = " ".join((result.stdout + " " + result.stderr).split())[-200:] or f"exit {result.exit_code}"
        try:
            refused = [int(item["line"]) - 1 for item in json.loads(result.stdout)["refused"]]
        except (ValueError, KeyError, TypeError):
            refused = []
        return Offered(problem, refused, result.timed_out)
    return Offered()


def offer(binary: Path, settings: Path, rows: list[dict], timeout_seconds: float = 300) -> str:
    """Queue the rows in one call. Returns an empty string, or what went wrong."""
    return offer_detail(binary, settings, rows, timeout_seconds).problem


class DocumentOffer(NamedTuple):
    problem: str = ""
    # The core's one line of counts and refused rows; empty when nothing was offered.
    summary: str = ""
    # Zero-based positions confirmed by a completed live offer, including already-known rows.
    accepted: tuple[int, ...] = ()


def _accepted_documents(stdout: str, total: int) -> tuple[int, ...]:
    try:
        receipt = json.loads(stdout)
        refused = {item["line"] for item in receipt["refused"]}
        if receipt["offered"] == total and all(type(n) is int and 1 <= n <= total for n in refused):
            return tuple(i for i in range(total) if i + 1 not in refused)
    except (ValueError, KeyError, TypeError):
        pass
    return ()


def offer_files(
    binary: Path, settings: Path, rows: list[dict], dry_run: bool, timeout_seconds: float = 600
) -> DocumentOffer:
    """Offer the rows to `hub documents` in one call. The core lands what it accepts even when it refuses some."""
    if not rows:
        return DocumentOffer()
    options = ("--dry-run",) if dry_run else ()
    result = _run_batch(binary, settings, "documents", rows, timeout_seconds, *options)
    summary = " ".join(result.stdout.split())
    accepted = ()
    if not dry_run and not result.timed_out and result.exit_code in (0, 1):
        accepted = _accepted_documents(result.stdout, len(rows))
    if result.timed_out or result.exit_code:
        return DocumentOffer(
            " ".join(f"{summary} {result.stderr}".split())[-300:] or f"exit {result.exit_code}",
            summary,
            accepted,
        )
    return DocumentOffer("", summary, accepted)


# A binding pass may judge the whole backlog.
BIND_SECONDS = 10800


def bind_documents(binary: Path, settings: Path, timeout_seconds: float = BIND_SECONDS) -> str:
    """Run the core's bind pass; empty when it was healthy, else the line an operator should read.

    Documents the pass leaves due or refuses stay in the queue, where the next run and health see them.
    """
    command = [str(binary), "--settings", str(settings), "bind"]
    env = {**os.environ, "HUB_SETTINGS": str(settings.resolve())}
    result = run_process(command, settings.parent, "", env, timeout_seconds)
    if result.timed_out:
        return f"the bind ran past {timeout_seconds:g} seconds and was stopped; its documents stay due"
    said = " ".join(result.stdout.split())
    if result.exit_code:
        return " ".join(f"{said} {result.stderr}".split())[-300:] or f"exit {result.exit_code}"
    return said[-300:]
