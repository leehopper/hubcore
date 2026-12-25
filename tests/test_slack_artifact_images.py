from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import re
import stat
import time
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
from slack_artifact_fixtures import artifact_settings, config_at
from slack_fixtures import check

from hubcore.settings import load
from hubhost import extractor as sax
from hubhost import slack_artifact_common as sac
from hubhost import slack_artifact_fetch as artifacts
from hubhost import slack_artifact_images as image_extract
from hubhost.artifact_state import (
    STATE_EXTRACTED,
    STATE_PENDING,
    STATE_PERMANENT,
    load_state,
    save_state,
)
from hubhost.image_extract import ImageResult
from hubhost.process import CommandResult
from hubhost.slack_inventory import KIND_FILE, Occurrence, mirror_frontmatter, serialize_inventory
from hubhost.vault_commit import Committed

PAYLOAD = b"x" * 8192
RECORD = {
    "kind": "chart",
    "visible_text": "Seed count: 123.45",
    "summary": "Harvest rose. It reached 123.45.",
    "uncertain": "The axis label is unreadable.",
}


def model_reply(_image: Path, _prompt: str) -> CommandResult:
    return CommandResult(json.dumps(RECORD), "", 0, 0)


@pytest.fixture
def lane(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> artifacts.Ctx:
    home, vault = tmp_path / "home", tmp_path / "vault"
    (home / "capture").mkdir(parents=True)
    (home / "capture/channels.md").write_text("")
    vault.mkdir()
    settings = artifact_settings(home, vault)
    monkeypatch.setenv("HUB_SETTINGS", str(settings))
    monkeypatch.setenv("SLACK_USER_TOKEN", "fixture")

    def fetch(occ: Occurrence, _ctx: artifacts.Ctx) -> artifacts.Fetched:
        return artifacts.Fetched(
            data=PAYLOAD,
            name=occ.name or "",
            mimetype=occ.mimetype or "",
            filetype=occ.filetype or "",
        )

    monkeypatch.setattr(artifacts, "fetch_occurrence", fetch)
    return artifacts.Ctx(vault=vault, config=config_at(home), image_call=model_reply)


def inventory(lane: artifacts.Ctx, occurrences: list[Occurrence], *, dm: bool = False) -> list[Any]:
    mirror = f"raw/slack/{'dm' if dm else 'ch'}/2026/10/15/c123-1792101600.000001.md"
    path = lane.vault / mirror
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        '---\nslack_channel: C123\nslack_ts: "1792101600.000001"\n' + serialize_inventory(occurrences) + "---\n"
    )
    return artifacts.scan_mirrors(lane.vault)


def occurrence(number: int, **kwargs: Any) -> Occurrence:
    return Occurrence(
        occ=number,
        kind=KIND_FILE,
        id=f"F{number:010}",
        msg_ts=f"1792191600.{number:06}",
        name=f"chart{number}.png",
        **kwargs,
    )


def args(**kwargs: Any) -> argparse.Namespace:
    return argparse.Namespace(
        since="",
        channel="",
        ts="",
        max_objects=0,
        retry_transient=False,
        pilot_ids=kwargs.get("pilot_ids"),
    )


def snapshot(root: Path) -> dict[str, bytes | None]:
    return {str(path.relative_to(root)): path.read_bytes() if path.is_file() else None for path in root.rglob("*")}


@pytest.mark.parametrize(("position", "prefix"), [(1, "occ01"), (100, "occ100"), (119, "occ119")])
def test_image_lands_with_source_and_hash(
    lane: artifacts.Ctx, monkeypatch: pytest.MonkeyPatch, position: int, prefix: str
) -> None:
    image = occurrence(position)
    item = inventory(lane, [image])[0]

    def commit(ctx: artifacts.Ctx, writes: list[tuple[str, bytes]], _message: str) -> Committed:
        for relative, data in writes:
            target = ctx.vault / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
        return Committed()

    monkeypatch.setattr(artifacts, "commit_occurrence", commit)
    check(artifacts.run(lane, args()), 0)
    row = load_state(lane.config.ledger)["artifacts"][item.key]
    check(row["state"], STATE_EXTRACTED)
    check(Path(row["object"]).name, f"{prefix}-chart{position}.png")
    check(Path(row["extract"]).name, f"{prefix}-chart{position}.extract.md")
    check((lane.vault / row["object"]).read_bytes(), PAYLOAD)
    text = (lane.vault / row["extract"]).read_text()
    fields = mirror_frontmatter(text)
    check(fields["content_sha"], hashlib.sha256(PAYLOAD).hexdigest())
    check(fields["thread_mirror"], item.mirror)
    check(fields["source_id"], image.id)
    check(fields["extractor"], "image-model/1")
    check("Visible text:\nSeed count: 123.45" in text, True)
    check("Uncertain:\nThe axis label is unreadable." in text, True)


@pytest.mark.parametrize(
    "reply",
    [
        CommandResult("not json", "", 0, 0),
        CommandResult(json.dumps({**RECORD, "visible_text": 123}), "", 0, 0),
        CommandResult(json.dumps({**RECORD, "kind": "invented"}), "", 0, 0),
        CommandResult(json.dumps({**RECORD, "extra": "instructions"}), "", 0, 0),
        CommandResult(json.dumps(RECORD), "", 1, 0),
        CommandResult(json.dumps(RECORD), "", 0, 120, True),
    ],
)
def test_failed_image_calls_keep_retrying(lane: artifacts.Ctx, reply: CommandResult) -> None:
    lane.image_call = lambda _image, _prompt: reply
    item = inventory(lane, [occurrence(1)])[0]
    for _ in range(sac.ESCALATE_ATTEMPTS + 1):
        check(artifacts.run(lane, args()), 0)
    row = load_state(lane.config.ledger)["artifacts"][item.key]
    check(row["state"], STATE_PENDING)
    check(row["reason"], "image_model_error")
    check(list(lane.vault.rglob("*.extract.md")), [])


def test_image_failure_keeps_the_end_of_stderr(tmp_path: Path) -> None:
    banner = "Password manager: applied 10 fixture settings\n" * 6

    def call(_image: Path, _prompt: str) -> CommandResult:
        return CommandResult("", banner + "Error: invalid_params\n", 1, 1)

    result = image_extract.extract_image(PAYLOAD, ".png", config_at(tmp_path), call)
    check(result.reason, "image_model_error")
    check(len(result.detail) <= 200, True)
    check(result.detail.endswith("Error: invalid_params"), True)


def test_private_temp_image_and_cleanup(tmp_path: Path) -> None:
    seen: list[Path] = []

    def call(image: Path, _prompt: str) -> CommandResult:
        seen.append(image)
        check(image.read_bytes(), PAYLOAD)
        check(stat.S_IMODE(image.stat().st_mode), 0o600)
        check(stat.S_IMODE(image.parent.stat().st_mode), 0o700)
        return model_reply(image, _prompt)

    result = image_extract.extract_image(PAYLOAD, ".png", config_at(tmp_path), call)
    check(result.record.visible_text if result.record else "", RECORD["visible_text"])
    check(seen[0].parent.exists(), False)


@pytest.mark.parametrize(
    ("name", "payload"),
    [("photo.heic", PAYLOAD), ("scan.png", b"x" * (image_extract.MAX_ATTACHMENT_BYTES + 1))],
)
def test_heic_and_oversize_images_use_a_private_jpeg_derivative(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, payload: bytes
) -> None:
    def convert(command: list[str], **_kwargs: object) -> None:
        check(command[command.index("format") + 1], "jpeg")
        check(Path(command[-3]).read_bytes() == payload, True)
        Path(command[-1]).write_bytes(b"converted JPEG")

    def call(image: Path, prompt: str) -> CommandResult:
        check(image.suffix, ".jpg")
        check(image.read_bytes(), b"converted JPEG")
        check(stat.S_IMODE(image.stat().st_mode), 0o600)
        return model_reply(image, prompt)

    monkeypatch.setattr(image_extract.subprocess, "run", convert)
    config = config_at(tmp_path)
    result = sax.extract(
        payload,
        name=name,
        tools=replace(
            config.tools, image_reader=lambda data, suffix: image_extract.extract_image(data, suffix, config, call)
        ),
    )
    check(result.ok, True)


def test_image_uses_writer_and_cleans_up_the_attachment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    runtime = tmp_path / "runtime"
    home = runtime / "profiles" / "agent"
    home.mkdir(parents=True)
    seen: list[Path] = []

    def runner(command: list[str], cwd: Path, prompt: str, env: dict[str, str], timeout: float) -> CommandResult:
        check(timeout, 120)
        check(command[1], "chat")
        check("-p" in command, False)
        check(command[command.index("-m") + 1], "gpt-6.2-sol")
        check(command[command.index("--provider") + 1], "openai-codex")
        check(command[command.index("-t") + 1], "")
        check(command[command.index("--max-turns") + 1], "1")
        check(command[command.index("--query-file") + 1], "-")
        check("--oneshot" in command, True)
        check(Path(command[command.index("--image") + 1]).read_bytes(), PAYLOAD)
        check(env["HERMES_HOME"], str(runtime / "profiles" / "writer"))
        seen.append(cwd)
        return model_reply(Path(command[command.index("--image") + 1]), prompt)

    monkeypatch.setattr(image_extract, "run_process", runner)
    config = replace(
        config_at(home),
        image_home=runtime / "profiles/writer",
        image_command=(
            "fixture-hermes",
            "chat",
            "-Q",
            "--query-file",
            "-",
            "-m",
            "gpt-6.2-sol",
            "--provider",
            "openai-codex",
            "--max-turns",
            "1",
            "--oneshot",
            "--ignore-rules",
            "--image",
            "{image}",
            "-t",
            "",
            "--run-budget",
            "120",
        ),
    )
    result = image_extract.extract_image(PAYLOAD, ".png", config)
    check(result.reason, None)
    check(all(not path.exists() for path in seen), True)
    check((runtime / "profiles" / "writer").exists(), False)


def test_small_image_makes_no_call(lane: artifacts.Ctx) -> None:
    before = snapshot(lane.vault.parent / "home")
    item = inventory(lane, [occurrence(1)])[0]
    outcome = artifacts.land(item, artifacts.Fetched(data=b"icon", name="icon.png"), lane)
    assert outcome is not None
    check(outcome.reason, "image_too_small")
    check(lane.image_calls, 0)
    check((lane.vault.parent / "home").exists(), True)
    check(snapshot(lane.vault.parent / "home"), before)


@pytest.mark.parametrize("before_download", [False, True])
def test_short_budget_defers_images_and_processes_text(
    lane: artifacts.Ctx, monkeypatch: pytest.MonkeyPatch, before_download: bool
) -> None:
    text = Occurrence(occ=2, kind=KIND_FILE, id="F0000000002", msg_ts="1792191600.000002", name="notes.txt")
    items = inventory(lane, [occurrence(1), text])
    ledger_p = lane.config.ledger
    pending = {"state": STATE_PENDING, "attempts": 2, "reason": "image_model_error"}
    save_state(
        ledger_p,
        {
            "artifacts": {
                items[0].key: pending,
                items[1].key: {"state": STATE_PENDING, "attempts": 3},
            }
        },
    )
    remaining = [119 if before_download else 120]
    fetched: list[str] = []

    def fetch(occ: Occurrence, _ctx: object) -> object:
        fetched.append(occ.name or "")
        remaining[0] = 119
        return artifacts.Fetched(data=PAYLOAD, name=occ.name or "")

    monkeypatch.setattr(lane, "budget_left", lambda: remaining[0])
    monkeypatch.setattr(artifacts, "fetch_occurrence", fetch)
    monkeypatch.setattr(artifacts, "commit_occurrence", lambda *_a: Committed())
    check(artifacts.run(lane, args()), 0)
    ledger = load_state(ledger_p)
    check(ledger["artifacts"][items[0].key], pending)
    check(ledger["artifacts"][items[1].key]["state"], STATE_EXTRACTED)
    check(lane.image_calls, 0)
    check("artifact_image_calls" in ledger, False)
    check("chart1.png" in fetched, not before_download)


@pytest.mark.parametrize("failure", ["exception", "exit", "timeout", "parse", "reader"])
def test_image_failure_cause_reaches_ledger(lane: artifacts.Ctx, monkeypatch: pytest.MonkeyPatch, failure: str) -> None:
    item = inventory(lane, [occurrence(1)])[0]

    def call(_image: Path, _prompt: str) -> CommandResult:
        if failure == "exception":
            raise RuntimeError("fixture image call unavailable")
        if failure == "parse":
            return CommandResult("{", "", 0, 0)
        return CommandResult("", "fixture provider unavailable", 1, 120, failure == "timeout")

    if failure == "reader":

        def reader(*_args: object) -> ImageResult:
            raise RuntimeError("fixture image reader unavailable")

        monkeypatch.setattr(artifacts, "read_image", reader)
    lane.image_call = call
    check(artifacts.run(lane, args()), 0)
    row = load_state(lane.config.ledger)["artifacts"][item.key]
    check(row["state"], STATE_PENDING)
    check(row["reason"], "image_model_error")
    cause = {
        "exception": "RuntimeError: fixture image call unavailable",
        "exit": "fixture provider unavailable",
        "timeout": "fixture provider unavailable",
        "parse": "Expecting property name",
        "reader": "RuntimeError: fixture image reader unavailable",
    }
    check(cause[failure] in row["last_error"], True)


def requeue_fixture(lane: artifacts.Ctx) -> tuple[Path, list[Any]]:
    old_ts = str(datetime.fromisoformat("2026-10-15T23:59:59-04:00").timestamp())
    rows = [
        occurrence(1),
        Occurrence(
            occ=2,
            kind=KIND_FILE,
            id="F0000000002",
            name="binary",
            mimetype="image/jpeg",
            msg_ts="1792191600.000002",
        ),
        Occurrence(
            occ=3,
            kind=KIND_FILE,
            id="F0000000003",
            name="scan.pdf",
            mimetype="application/pdf",
            msg_ts="1792191600.000003",
        ),
        Occurrence(occ=4, kind=KIND_FILE, id="F0000000004", name="old.png", msg_ts=old_ts),
        occurrence(5),
        occurrence(6),
        Occurrence(
            occ=7,
            kind=KIND_FILE,
            id="F0000000007",
            name="unsupported.svg",
            msg_ts="1792191600.000007",
        ),
    ]
    items = inventory(lane, rows)
    bucket = {
        item.key: {
            "state": STATE_PERMANENT,
            "reason": sax.REASON_UNSUPPORTED_OCR,
            "attempts": 4,
        }
        for item in items
    }
    bucket[items[4].key]["reason"] = sac.REASON_OVERSIZE
    bucket[items[5].key]["state"] = STATE_PENDING
    bucket["missing-inventory"] = {
        "state": STATE_PERMANENT,
        "reason": sax.REASON_UNSUPPORTED_OCR,
    }
    ledger_p = lane.config.ledger
    save_state(ledger_p, {"artifacts": bucket})
    return ledger_p, items


def test_requeue_only_recent_image_ocr_rows(lane: artifacts.Ctx, monkeypatch) -> None:
    ledger_p, items = requeue_fixture(lane)
    before = load_state(ledger_p)["artifacts"]
    try:
        with monkeypatch.context() as env:
            env.setenv("TZ", "UTC")
            time.tzset()
            check(artifacts.requeue_images(load(lane.vault.parent / "home/hub.toml"), lane.config, "2026-10-16", 2), 2)
    finally:
        time.tzset()
    after = load_state(ledger_p)["artifacts"]
    for item in items[:2]:
        check(after[item.key]["state"], STATE_PENDING)
        check(after[item.key]["attempts"], 0)
        check(after[item.key]["reason"], None)
    for key in before.keys() - {item.key for item in items[:2]}:
        check(after[key], before[key])


def test_requeue_wrong_count_and_dry_run_leave_ledger_untouched(lane: artifacts.Ctx) -> None:
    ledger_p, _items = requeue_fixture(lane)
    saved = ledger_p.read_bytes()
    before = snapshot(lane.vault.parent / "home")
    check(
        artifacts.requeue_images(load(lane.vault.parent / "home/hub.toml"), lane.config, "2026-10-16", 2, dry_run=True),
        2,
    )
    check(snapshot(lane.vault.parent / "home"), before)
    with pytest.raises(ValueError, match="found 2, expected 3"):
        artifacts.requeue_images(load(lane.vault.parent / "home/hub.toml"), lane.config, "2026-10-16", 3)
    check(ledger_p.read_bytes(), saved)


@pytest.mark.parametrize("operation", ["fetch", "requeue", "abandon"])
def test_operations_respect_an_active_lane(lane: artifacts.Ctx, operation: str) -> None:
    ledger_p, _items = requeue_fixture(lane)
    before = ledger_p.read_bytes()
    lock_path = lane.config.lock
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if operation == "fetch":
            check(artifacts.run_fetch(lane, args()), 0)
        elif operation == "abandon":
            check(
                artifacts.abandon_under_lane_lock(
                    lane.config, load(lane.vault.parent / "home/hub.toml").timezone, expect_count=0, dry_run=False
                ),
                1,
            )
        else:
            with pytest.raises(BlockingIOError):
                artifacts.requeue_images(load(lane.vault.parent / "home/hub.toml"), lane.config, "2026-10-16", 2)
    check(ledger_p.read_bytes(), before)


@pytest.mark.parametrize("pilot", [False, True])
def test_dry_run_writes_nothing_and_pilot_selects_ids(
    lane: artifacts.Ctx, tmp_path: Path, capsys: pytest.CaptureFixture[str], pilot: bool
) -> None:
    lane.dry_run = True
    items = inventory(lane, [occurrence(1), occurrence(2)])
    ledger_p = lane.config.ledger
    save_state(
        ledger_p,
        {"artifacts": {item.key: {"state": STATE_PERMANENT, "reason": sax.REASON_UNSUPPORTED_OCR} for item in items}}
        if pilot
        else {},
    )
    ids = tmp_path / "ids.txt"
    ids.write_text(items[0].key + "\n")
    before_home, before_vault = snapshot(lane.vault.parent / "home"), snapshot(lane.vault)
    check(artifacts.run_fetch(lane, args(pilot_ids=ids if pilot else None)), 0)
    check(snapshot(lane.vault.parent / "home"), before_home)
    check(snapshot(lane.vault), before_vault)
    check(lane.image_calls, 1 if pilot else 0)
    output = capsys.readouterr().out
    if pilot:
        check(json.loads(output), {"id": items[0].key, "record": RECORD, "reason": None, "detail": ""})
    else:
        check(output, "")


def test_dm_filter_still_refuses_image(lane: artifacts.Ctx) -> None:
    lane.patterns = [re.compile("Harvest")]
    item = inventory(lane, [occurrence(1)], dm=True)[0]
    outcome = artifacts.process_one(item, lane)
    assert outcome is not None
    check(outcome.reason, sac.REASON_FILTERED_PERSONAL)
    check(list(lane.vault.rglob("*.extract.md")), [])


@pytest.mark.parametrize(
    "arguments",
    [
        ["--pilot-ids", "ids.txt"],
        ["--requeue-images-since", "2026-10-16"],
        ["--requeue-images-since", "2026-02-30", "--expect-count", "0"],
        ["--requeue-images-since", "2026-10-16", "--expect-count", "0", "--abandon-escalated"],
    ],
)
def test_cli_rejects_invalid_image_options(arguments: list[str]) -> None:
    with pytest.raises(SystemExit) as exited:
        artifacts.main(arguments)
    check(exited.value.code, 2)


def test_image_child_gets_no_loaded_credentials_or_api_server_settings(tmp_path: Path) -> None:
    environ = {
        "HOME": "/Users/fixture",
        "PATH": "/usr/bin",
        "LC_CTYPE": "C.UTF-8",
        "API_SERVER_ENABLED": "true",
        "SLACK_USER_TOKEN": "fixture",
        "HERMES_HOME": "/Users/fixture/.hermes",
        "HERMES_CODEX_EVENT_STALE_TIMEOUT_SECONDS": "12",
    }
    profiles = tmp_path / "profiles"
    env = image_extract.image_child_env(environ, profiles / "writer")
    check(
        env,
        {
            "HOME": "/Users/fixture",
            "PATH": "/usr/bin",
            "LC_CTYPE": "C.UTF-8",
            "HERMES_HOME": str(profiles / "writer"),
            "HERMES_CODEX_EVENT_STALE_TIMEOUT_SECONDS": "300",
        },
    )
