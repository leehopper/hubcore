"""Run bounded commands in their own process groups."""

from __future__ import annotations

import os
import selectors
import signal
import subprocess
import sys
import time
from codecs import getincrementaldecoder
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from threading import Event, Lock

Cancellation = tuple[Event, Lock, set[int]]


@dataclass(frozen=True)
class CommandResult:
    stdout: str
    stderr: str
    exit_code: int
    elapsed_seconds: float
    timed_out: bool = False
    start_error: str = ""


def clean(text: object, *, collapse_spaces: bool = True) -> str:
    """Free text fit for one line, without control characters."""
    shown = "".join(c if c.isprintable() else " " for c in str(text))
    return " ".join(shown.split()) if collapse_spaces else shown


def one_line(text: str) -> str:
    """Free text for a context line, cut to its length."""
    return clean(text)[:200]


def run_process(
    command: Sequence[str],
    cwd: Path,
    input_text: str,
    env: Mapping[str, str],
    timeout_seconds: float,
    cancellation: Cancellation | None = None,
    pass_fds: Sequence[int] = (),
) -> CommandResult:
    """Run to the deadline, preserving output. A command that cannot start exits 127."""
    started = time.monotonic()
    try:
        if cancellation is None:
            process = _start_process(command, cwd, env, pass_fds)
        else:
            stopped, lock, groups = cancellation
            with lock:
                if stopped.is_set():
                    return CommandResult("", "cancelled", 130, 0)
                process = _start_process(command, cwd, env, pass_fds)
                groups.add(process.pid)
    except OSError as exc:
        return CommandResult("", str(exc), 127, time.monotonic() - started, start_error=type(exc).__name__)

    try:
        try:
            stdout, stderr = process.communicate(input_text, timeout=timeout_seconds)
        except subprocess.TimeoutExpired:
            _stop_process_group(process)
            stdout, stderr = _drain(process)
            return CommandResult(stdout, stderr, process.returncode or 124, time.monotonic() - started, True)
    except BaseException:
        _stop_process_group(process)
        raise
    finally:
        if cancellation is not None:
            with cancellation[1]:
                cancellation[2].discard(process.pid)
    return CommandResult(stdout, stderr, process.returncode or 0, time.monotonic() - started)


def run_logged(
    command: Sequence[str], cwd: Path, timeout: int, stdout_limit: int, stopping: Callable[[], bool]
) -> CommandResult:
    """Send output to the caller's logs and retain a bounded prefix of stdout."""
    started = time.monotonic()
    deadline = started + timeout
    saved = bytearray()
    decode = getincrementaldecoder("utf-8")(errors="replace").decode
    if stopping():
        return CommandResult("", "", 128 + signal.SIGTERM, 0)
    try:
        process = subprocess.Popen(
            command, cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, start_new_session=True
        )
    except OSError as error:
        print(error, file=sys.stderr)
        return CommandResult("", "", 127, time.monotonic() - started, start_error=type(error).__name__)
    assert process.stdout is not None
    code = None
    with process, selectors.DefaultSelector() as events:
        events.register(process.stdout, selectors.EVENT_READ)
        try:
            while not stopping():
                if not events.get_map() and (code := process.poll()) is not None:
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                delay = min(remaining, 0.2)
                if not events.get_map():
                    time.sleep(delay)
                elif events.select(delay):
                    block = os.read(process.stdout.fileno(), 8192)
                    if block:
                        saved.extend(block[: stdout_limit - len(saved)])
                        sys.stdout.write(decode(block))
                        sys.stdout.flush()
                    else:
                        events.unregister(process.stdout)
            if code is None or stopping():
                _stop_process_group(process)
        except BaseException:
            _stop_process_group(process)
            raise
        finally:
            sys.stdout.write(decode(b"", final=True))
            sys.stdout.flush()
    interrupted = stopping()
    timed_out = code is None and not interrupted
    if interrupted:
        code = 128 + signal.SIGTERM
    elif code is None:
        code = 124
    elif code < 0:
        code = 128 - code
    stdout = saved.decode("utf-8", errors="replace")
    return CommandResult(stdout, "", code, time.monotonic() - started, timed_out)


def _start_process(
    command: Sequence[str],
    cwd: Path,
    env: Mapping[str, str],
    pass_fds: Sequence[int] = (),
) -> subprocess.Popen[str]:
    return subprocess.Popen(
        command,
        cwd=cwd,
        env=dict(env),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
        pass_fds=tuple(pass_fds),
    )


def _drain(process: subprocess.Popen[str]) -> tuple[str, str]:
    """What a stopped command wrote. A process that left its group can hold the pipes open for as long as it runs."""
    try:
        return process.communicate(timeout=5)
    except subprocess.TimeoutExpired as held:
        for pipe in (process.stdout, process.stderr):
            if pipe is not None:
                pipe.close()
        with suppress(subprocess.TimeoutExpired):
            process.wait(timeout=5)
        # Popen hands the partial output back undecoded, whatever its text setting.
        stdout, stderr = (
            part.decode(errors="replace") if isinstance(part, bytes) else part or ""
            for part in (held.stdout, held.stderr)
        )
        return stdout, stderr


def cancel_processes(cancellation: Cancellation) -> None:
    stopped, lock, groups = cancellation
    with lock:
        stopped.set()
        for group in groups:
            with suppress(ProcessLookupError, PermissionError):
                os.killpg(group, signal.SIGKILL)


def _stop_process_group(process: subprocess.Popen[str] | subprocess.Popen[bytes]) -> None:
    # macOS answers EPERM, not ESRCH, for a group whose members have all exited and wait to be reaped.
    with suppress(ProcessLookupError, PermissionError):
        os.killpg(process.pid, signal.SIGTERM)
        with suppress(subprocess.TimeoutExpired):
            process.wait(timeout=5)
        os.killpg(process.pid, signal.SIGKILL)
