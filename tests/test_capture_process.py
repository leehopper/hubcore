from __future__ import annotations

import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event, Lock

from hubhost.process import Cancellation, cancel_processes, run_process


def test_process_preserves_output_and_passes_a_descriptor(tmp_path: Path) -> None:
    path = tmp_path / "held"
    path.write_text("descriptor")
    with path.open() as stream:
        fd = stream.fileno()
        result = run_process(
            [
                sys.executable,
                "-c",
                f"import os, sys; print(sys.stdin.read()); print(os.read({fd}, 80).decode(), file=sys.stderr)",
            ],
            tmp_path,
            "input",
            os.environ,
            5,
            pass_fds=(fd,),
        )
    assert (result.stdout, result.stderr, result.exit_code) == ("input\n", "descriptor\n", 0)


def test_deadline_stops_child_and_keeps_both_pipes(tmp_path: Path) -> None:
    started = time.monotonic()
    result = run_process(
        [
            sys.executable,
            "-c",
            "import sys, time; print('out', flush=True); print('err', file=sys.stderr, flush=True); time.sleep(30)",
        ],
        tmp_path,
        "",
        os.environ,
        1,
    )
    assert result.timed_out and result.exit_code != 0
    assert (result.stdout, result.stderr) == ("out\n", "err\n")
    assert time.monotonic() - started < 5


def test_cancellation_stops_live_work_and_refuses_later_launches(tmp_path: Path) -> None:
    cancellation: Cancellation = (Event(), Lock(), set())
    marker = tmp_path / "started"
    command = [sys.executable, "-c", "from pathlib import Path; import time; Path('started').touch(); time.sleep(30)"]
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(run_process, command, tmp_path, "", os.environ, 10, cancellation)
        try:
            deadline = time.monotonic() + 5
            while not marker.exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            assert marker.exists()
        finally:
            cancel_processes(cancellation)
        assert future.result(timeout=5).exit_code != 0
    result = run_process([str(tmp_path / "must-not-launch")], tmp_path, "", {}, 1, cancellation)
    assert (result.exit_code, result.stderr) == (130, "cancelled")


def test_a_command_that_exits_and_leaves_its_pipes_held_still_times_out(tmp_path: Path) -> None:
    leaver = "import subprocess; print('out', flush=True); subprocess.Popen(['sleep', '40'], start_new_session=True)"
    result = run_process([sys.executable, "-c", leaver], tmp_path, "", os.environ, 1)
    assert (result.timed_out, result.stdout) == (True, "out\n")
    assert result.elapsed_seconds < 30


def test_cancelling_a_command_that_has_just_exited_is_quiet() -> None:
    # Not yet waited for, so its group still exists with nothing in it to signal.
    process = subprocess.Popen(["true"], stdout=subprocess.PIPE, start_new_session=True)
    assert process.stdout is not None and process.stdout.read() == b""
    time.sleep(0.2)
    cancel_processes((Event(), Lock(), {process.pid}))
    assert process.wait(timeout=5) == 0
