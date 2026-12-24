"""Git in the shared vault with a bounded retry while another committer holds `.git/index.lock`."""

from __future__ import annotations

import subprocess
import time
from collections.abc import Callable, MutableMapping
from pathlib import Path

Git = Callable[..., subprocess.CompletedProcess]
LOCK_RETRIES = 5
LOCK_SLEEP_SECONDS = 0.5
LOCK_BUDGET_SECONDS = 120.0


def new_budget() -> dict[str, float]:
    """Per-run accounting: seconds slept and waits started."""
    return {"slept": 0.0, "waits": 0}


def locked_out(result: subprocess.CompletedProcess) -> bool:
    return result.returncode != 0 and "index.lock" in (result.stdout or "") + (result.stderr or "")


def git_locked(
    git: Git,
    vault: Path,
    *args: str,
    budget: MutableMapping[str, float],
    sleep: Callable[[float], object] = time.sleep,
    exempt: bool = False,
) -> subprocess.CompletedProcess:
    """`git(vault, *args)`, retried only on index.lock contention; any other failure returns at once.

    Sleeps double per call (LOCK_RETRIES times) and are capped per run by LOCK_BUDGET_SECONDS, so a
    stale lock still fails visibly. `exempt` skips the run cap, for cleanup after a failed commit:
    a path left staged blocks other lanes' commits.
    """
    result = git(vault, *args)
    if not locked_out(result):
        return result
    budget["waits"] += 1
    delay = LOCK_SLEEP_SECONDS
    for _ in range(LOCK_RETRIES):
        if not exempt and budget["slept"] + delay > LOCK_BUDGET_SECONDS:
            return result
        sleep(delay)
        budget["slept"] += delay
        result = git(vault, *args)
        if not locked_out(result):
            return result
        delay *= 2
    return result
