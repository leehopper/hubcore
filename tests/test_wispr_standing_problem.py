from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
from test_capture_vault import git
from test_wispr_fetch import LAYOUT, RETRY, SCHEDULE, ZONE, target

from hubhost.wispr_fetch import (
    CURSOR_STALE_LINE,
    FETCH_FAILED_LINE,
    SyncOptions,
    fetch_hold_notices,
    run_sync,
    standing_problem,
)


def local(day: int, hour: int, minute: int = 0) -> datetime:
    # The cursor crosses a weekend between scheduled runs.
    return datetime(2026, 11, day, hour, minute, tzinfo=ZONE)  # local-time by design


def vault_with(tmp_path: Path, state: dict) -> Path:
    path = tmp_path / LAYOUT.state
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(state))
    return tmp_path


def cursor(when: datetime) -> str:
    return when.astimezone(UTC).isoformat()


def test_cursor_counts_only_scheduled_fetches(tmp_path: Path) -> None:
    vault = vault_with(tmp_path, {"cursor": cursor(local(13, 20, 30))})
    assert standing_problem(target(vault, tmp_path / "q"), local(16, 8, 30), lambda: SCHEDULE, ZONE) == ""
    assert (
        standing_problem(target(vault, tmp_path / "q"), local(16, 8, 45), lambda: SCHEDULE, ZONE) == CURSOR_STALE_LINE
    )
    assert len(CURSOR_STALE_LINE) < 140


def test_held_meeting_line_names_the_retry_not_a_reading(tmp_path: Path) -> None:
    failure = {"version": "v", "attempts": 3, "reason": "http-404", "start": "2026-11-12T02:00:00Z"}
    state = {"cursor": cursor(local(16, 9)), "fetch_failures": {"m1": failure}}
    capture = target(vault_with(tmp_path, state), tmp_path / "q")
    line = standing_problem(capture, local(16, 9, 15), lambda: SCHEDULE, ZONE)
    assert line == f"wispr-fetch: a meeting is held after 3 failed fetches; retry: {RETRY} --since 2026-11-11"
    assert fetch_hold_notices(capture, ZONE)["m1:v"].endswith(f"{RETRY} --since 2026-11-11")
    failure["attempts"] = 2
    assert (
        standing_problem(
            target(vault_with(tmp_path / "retrying", state), tmp_path / "q"), local(16, 9, 15), lambda: SCHEDULE, ZONE
        )
    ) == ("")


def test_scheduled_failed_fetch_is_quiet_once_then_alerts_and_holds(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    sample = json.loads((Path(__file__).parent / "fixtures/wispr/sample-meeting.json").read_text())

    class Failing:
        async def call(self, name: str, arguments: dict) -> dict:
            if name == "search_meetings":
                return {"meetings": [sample], "has_more": False}
            raise ValueError(f"unexpected payload for {arguments.get('meeting_id')}")

    vault = tmp_path / "vault"
    vault.mkdir()
    git(vault, "init", "-b", "main")
    git(vault, "config", "user.name", "Fixture")
    git(vault, "config", "user.email", "fixture@example.test")
    git(vault, "commit", "--allow-empty", "-m", "base")
    now = datetime(2026, 10, 29, 20, tzinfo=UTC)
    opts = SyncOptions(now=now, detail=False)
    outputs = []
    for _ in range(3):
        rc = run_sync(Failing(), target(vault, tmp_path / "q"), opts)
        captured = capsys.readouterr()
        outputs.append((rc, captured.out, captured.err))
    assert outputs == [(0, "", ""), (1, FETCH_FAILED_LINE + "\n", ""), (0, "", "")]
    assert standing_problem(target(vault, tmp_path / "q"), now, lambda: SCHEDULE, ZONE).startswith(
        "wispr-fetch: a meeting is held"
    )
