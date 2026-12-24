from __future__ import annotations

import json
import subprocess
from collections.abc import Callable
from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from slack_fixtures import (
    AGENT_DM,
    AUTHOR_CACHE,
    DETECT_RULE,
    FETCHLOG_REL,
    OWNER_ID,
    USERS_CACHE,
    check,
    config_at,
    git,
    write_settings,
)
from test_slack_coverage import NOW, home_at, write_json

from hubhost import artifact_state, slack_fetch, slack_identity, slack_job
from hubhost import slack_inventory as sac
from hubhost.intake_allowlist import load_allowlist
from hubhost.slack_author_cache import SlackAuthor
from hubhost.slack_coverage import (
    RunFacts,
    channel_coverage,
    coverage_snapshot,
    coverage_warnings,
)
from hubhost.slack_settings import SlackOwner, SlackSettings
from hubhost.vault_commit import FAILED, REFUSED, Committed

EMPTY_SEARCH = {"messages": {"matches": [], "paging": {"pages": 0}}}
FLAGGED_URL = "https://example.test/fixture-flagged-link"


@pytest.fixture
def fetch_statuses(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> list[dict]:
    monkeypatch.setenv("SLACK_USER_TOKEN", "fixture")
    monkeypatch.setattr(slack_fetch, "heal_kill_residue", lambda *_args: None)
    statuses: list[dict] = []
    findings = slack_fetch.run_findings

    def record(config: SlackSettings, facts: RunFacts, scrub: Callable) -> list[str]:
        statuses.append(facts.status)
        return findings(config, facts, scrub)

    monkeypatch.setattr(slack_fetch, "run_findings", record)
    return statuses


def fresh_cache(home: Path, **fields: object) -> None:
    write_json(
        home / "cache/intake/allowlist.json",
        {"refreshed": NOW.isoformat(), "detect_rule": DETECT_RULE, **fields},
    )


def original_mirror(vault: Path, kind: str, channel: str, parent: str, *, paged: bool) -> Path:
    relative = slack_fetch.mirror_relpath(kind, channel, parent, datetime.fromtimestamp(float(parent), UTC))
    mirror = vault / relative
    mirror.parent.mkdir(parents=True, exist_ok=True)
    mirror.write_text(
        f"---\nslack_channel: {channel}\nslack_ts: '{parent}'\nreply_count: 1\n"
        f"replies_paged: {str(paged).lower()}\n---\nOriginal wording.\n"
    )
    git(vault, "init", "-q", "-b", "main")
    git(vault, "add", "--", relative)
    git(
        vault,
        "-c",
        "user.name=Fixture",
        "-c",
        "user.email=fixture@example.test",
        "commit",
        "-qm",
        "Original thread",
    )
    return mirror


def test_dm_detection_uses_the_slack_mcp_user_directory(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    slack_http: Callable,
) -> None:
    home = home_at(tmp_path)
    monkeypatch.setattr(slack_fetch, "display_name", str)
    write_json(
        home / "slack/users_cache.json",
        [{"id": "UBOT", "is_bot": True}, {"id": "UHUMAN", "is_bot": False}],
    )

    def get(api: str, **params: str) -> dict:
        if api == "users.conversations" and params["types"] == "im,mpim":
            if params.get("cursor") == "more-dms":
                return {"channels": [{"id": "DHUMAN", "user": "UHUMAN", "is_im": True}]}
            return {
                "channels": [
                    {"id": "DBOT", "user": "UBOT", "is_im": True},
                    {"id": "DSLACKBOT", "user": "USLACKBOT", "is_im": True},
                ],
                "response_metadata": {"next_cursor": "more-dms"},
            }
        if api == "users.conversations":
            return {"channels": []}
        return {"messages": [{"user": "UOWNER", "text": "Recent reply"}]}

    slack_http(get)
    client = slack_fetch.slack_client("fixture")
    cache, outcome = slack_fetch.run_detection(client, config_at(home), NOW, [], [], False)
    assert cache is not None
    check(outcome, "promoted")
    check(cache["detected_dms"], ["DHUMAN"])


@pytest.mark.parametrize("block", ["", "UFIXTURE", "DFORCED"])
def test_forced_dm_uses_channel_directory_when_detection_has_no_mapping(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], block: str
) -> None:
    home = home_at(tmp_path)
    config = config_at(home)
    (home / "capture/channels.md").write_text(f"## dm\nDFORCED # Fixture\n## block\n{block}\n")
    fresh_cache(home, dm_meta={}, detected_dms=[])
    write_json(
        config.channels_cache,
        [
            {"id": "DFORCED", "user": "UFIXTURE", "im": True, "mpim": False, "is_ext_shared": True},
            {"id": "DUNFORCED", "user": "UOTHER", "im": True},
        ],
    )

    sources = slack_fetch.capture_sources(config, load_allowlist(config), NOW, set(), config.owner)

    check(sources, [] if block else [("dm", "DFORCED")])
    check(capsys.readouterr().err, "")


@pytest.mark.usefixtures("fetch_statuses")
def test_probe_errors_survive_promotion_and_clear_on_success(
    tmp_path: Path,
    slack_http: Callable,
) -> None:
    home = home_at(tmp_path)
    failing = True

    def get(api: str, **params: str) -> dict:
        if api == "users.conversations":
            return {"channels": [{"id": "CPROBE1"}] if params["types"].startswith("public") else []}
        if failing:
            return {"ok": False, "error": "missing_scope"}
        return {"messages": [{"user": "UOWNER", "text": "update"}]}

    slack_http(get)
    client = slack_fetch.slack_client("fixture")
    cache, outcome = slack_fetch.run_detection(client, config_at(home), NOW, [], [], False)
    assert cache is not None
    check(outcome, "promoted")
    check(cache["detected"], [])
    check(cache["channel_probe_errors"], {"CPROBE1": "conversations.history: missing_scope"})
    check(channel_coverage(config_at(home), [], {})[0].state, "fetch_failing")
    failing = False
    write_json(
        home / "cache/intake/allowlist.json.draft",
        {
            "detect_rule": DETECT_RULE,
            "membership": {"CPROBE1": "channel"},
            "channel_probe": {"CPROBE1": False},
            "channel_probe_errors": cache["channel_probe_errors"],
        },
    )
    cache, outcome = slack_fetch.run_detection(client, config_at(home), NOW, [], [], False)
    assert cache is not None
    check(cache["channel_probe_errors"], {})
    check(cache["detected"], ["CPROBE1"])


def test_fetch_records_empty_error_and_restored_tombstone(
    tmp_path: Path,
    fetch_statuses: list[dict],
    monkeypatch: pytest.MonkeyPatch,
    slack_http: Callable,
) -> None:
    home = home_at(tmp_path)
    (home / "capture/channels.md").write_text("## pin\nCEMPTY1\nCFAIL1\nCGONE1\n")
    fresh_cache(home)
    errors = {"CFAIL1": "ratelimited", "CGONE1": "channel_not_found"}

    def get(api: str, **params: str) -> dict:
        if api == "search.messages":
            return EMPTY_SEARCH
        if params.get("channel") in errors:
            return {"ok": False, "error": errors[params["channel"]]}
        return {"messages": []}

    monkeypatch.setattr(slack_fetch, "_SLEEP", lambda _delay: None)
    slack_http(get)
    before = {path.relative_to(home): path.read_bytes() for path in home.rglob("*") if path.is_file()}
    check(slack_fetch.run(tmp_path / "vault", config_at(home), True, NOW), 1)
    after = {path.relative_to(home): path.read_bytes() for path in home.rglob("*") if path.is_file()}
    check(after, before)
    check(slack_fetch.run(tmp_path / "vault", config_at(home), False, NOW), 1)
    status = fetch_statuses[-1]
    rows = coverage_snapshot(channel_coverage(config_at(home), [], status))
    check(rows["CEMPTY1"]["reason"], "no_eligible_messages")
    check(rows["CFAIL1"]["detail"], "conversations.history: ratelimited")
    check(rows["CGONE1"]["reason"], "source_gone")
    errors.clear()
    check(slack_fetch.run(tmp_path / "vault", config_at(home), False, NOW), 0)
    check(json.loads((home / "cache/intake/source-tombstones.json").read_text()), {})
    check(coverage_warnings(channel_coverage(config_at(home), [], fetch_statuses[-1]), str), [])


def test_reply_repair_treats_retired_channels_like_the_history_read(
    tmp_path: Path, fetch_statuses: list[dict], slack_http: Callable, capsys: pytest.CaptureFixture[str]
) -> None:
    home = home_at(tmp_path)
    errors = {"CDELETED1": "channel_not_found", "CARCHIVED1": "is_archived", "CLEFT1": "not_in_channel"}
    (home / "capture/channels.md").write_text("## pin\n" + "\n".join([*errors, "CBEDS1"]) + "\n")
    fresh_cache(home)
    vault = tmp_path / "vault"
    parent = f"{NOW.timestamp() - 60:.6f}"
    for channel in errors:
        original_mirror(vault, "ch", channel, parent, paged=False)
    repaired = set()

    def read(api: str, **params: str) -> dict:
        if api == "search.messages":
            return EMPTY_SEARCH
        channel = params.get("channel")
        if channel in errors:
            if api == "conversations.replies":
                repaired.add(channel)
            return {"ok": False, "error": errors[channel]}
        return {"messages": []}

    slack_http(read)
    assert slack_fetch.run(vault, config_at(home), False, NOW) == 0
    assert repaired == errors.keys()
    assert "thread refresh deferred" not in capsys.readouterr().out
    assert {cid: row["reason"] for cid, row in slack_fetch.load_tombstones(config_at(home)).items()} == errors


def test_complete_dm_reads_preserve_live_mirrors_for_skipped_parents(
    tmp_path: Path, fetch_statuses: list[dict], slack_http: Callable
) -> None:
    home = home_at(tmp_path)
    direct = "DBEDS1"
    fresh_cache(home, detected=[], detected_dms=[direct], dm_meta={direct: {"kind": "im", "user": "UWORKSPACE1"}})
    config = replace(config_at(home), owner=SlackOwner(AGENT_DM, OWNER_ID), blocked_bots=frozenset({"BBLOCKED1"}))
    vault = tmp_path / "vault"
    blocked, empty, ownerless, vanished = (f"{NOW.timestamp() - offset:.6f}" for offset in (60, 50, 40, 30))
    live = [original_mirror(vault, "dm", direct, ts, paged=True) for ts in (blocked, empty)]
    live.append(original_mirror(vault, "dm", AGENT_DM, ownerless, paged=True))
    deleted = original_mirror(vault, "dm", direct, vanished, paged=True)
    history = {
        direct: [{"ts": blocked, "bot_id": "BBLOCKED1", "text": "Bot message."}, {"ts": empty, "user": OWNER_ID}],
        AGENT_DM: [{"ts": ownerless, "user": OWNER_ID, "text": "A message without a file."}],
    }

    def read(api: str, **params: str) -> dict:
        if api == "search.messages":
            return EMPTY_SEARCH
        if api == "conversations.history":
            return {"messages": history[params["channel"]]}
        return {"messages": []}

    slack_http(read)
    held = [path.read_bytes() for path in live]

    with slack_fetch.fetch_context(config):
        assert slack_fetch.run(vault, config, False, NOW) == 0
    tombstone = slack_fetch.read_mirror_identity(deleted)
    assert tombstone and tombstone["redacted"]
    check([path.read_bytes() for path in live], held)


def test_refused_thread_stays_due_after_the_watermark_advances(
    tmp_path: Path,
    fetch_statuses: list[dict],
    monkeypatch: pytest.MonkeyPatch,
    slack_http: Callable,
) -> None:
    home = home_at(tmp_path)
    channel = "CFROZEN1"
    (home / "capture/channels.md").write_text(f"## pin\n{channel}\n")
    fresh_cache(home)
    stamp = NOW.timestamp() - 60
    older = f"{stamp - 10 * 86400:.6f}"
    fresh = f"{stamp:.6f}"
    parent = {"ts": older, "user": "UOWNER", "text": "One decision"}

    def read(api: str, **params: str) -> dict:
        if api == "search.messages":
            return EMPTY_SEARCH
        if api == "conversations.replies":
            return {"messages": [parent]}
        if api != "conversations.history":
            return {"channels": []}
        messages = [{"ts": fresh, "user": "UOWNER", "text": "Another decision"}]
        if float(params["oldest"]) < float(older):
            messages.insert(0, parent)
        return {"messages": messages}

    slack_http(read)
    monkeypatch.setattr(slack_fetch, "display_name", str)
    fake_secret_scanner(monkeypatch)
    result = Committed(REFUSED, "scan refused the thread")
    scanned = []

    def commit(_vault, relative, *_):
        scanned.append(relative)
        return result if older in relative else Committed()

    monkeypatch.setattr(slack_fetch, "write_and_commit", commit)
    vault = tmp_path / "vault"
    check(slack_fetch.run(vault, config_at(home), False, NOW), 1)
    check(slack_fetch.load_water(config_at(home))[channel], stamp)
    scanned.clear()
    check(slack_fetch.run(vault, config_at(home), False, NOW), 0)
    check(any(older in path for path in scanned), True)
    check(fetch_statuses[-1]["state"], "ok")
    result = Committed(FAILED, "vault unavailable")
    check(slack_fetch.run(vault, config_at(home), False, NOW), 1)
    result = Committed()
    check(slack_fetch.run(vault, config_at(home), False, NOW), 0)
    scanned.clear()
    check(slack_fetch.run(vault, config_at(home), False, NOW), 0)
    check(any(older in path for path in scanned), False)


@pytest.fixture
def slack_thread(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, slack_http: Callable
) -> tuple[Path, Path, str, Callable[[dict], None]]:
    home = home_at(tmp_path)
    channel = "CBEDS1"
    (home / "capture/channels.md").write_text(f"## pin\n{channel}\n")
    fresh_cache(home)
    parent, clean = (f"{NOW.timestamp() - offset:.6f}" for offset in (60, 15))
    root = {
        "ts": parent,
        "user": "U1",
        "text": "Opening question.",
        "reply_count": 1,
        "latest_reply": clean,
    }

    replies = [
        root,
        {"ts": clean, "user": "U3", "text": "Closing answer."},
    ]

    def add_reply(reply: dict) -> None:
        replies.append(reply)
        replies.sort(key=lambda message: message["ts"])
        root.update(reply_count=len(replies) - 1, latest_reply=replies[-1]["ts"])

    def read(api: str, **params: str) -> dict:
        if api == "search.messages":
            return EMPTY_SEARCH
        if api == "conversations.replies":
            return {"messages": replies}
        if api == "conversations.history":
            return {"messages": [root] if float(params["oldest"]) <= float(parent) else []}
        return {"channels": []}

    slack_http(read)
    monkeypatch.setattr(slack_fetch, "display_name", str)
    vault = tmp_path / "vault"
    vault.mkdir()
    git(vault, "init", "-q", "-b", "main")
    git(vault, "config", "user.name", "Fixture")
    git(vault, "config", "user.email", "fixture@example.test")
    git(vault, "commit", "--allow-empty", "-qm", "Initialize vault")
    relative = slack_fetch.mirror_relpath("ch", channel, parent, NOW)
    return vault, vault / relative, f"{channel}/{parent}", add_reply


def test_message_text_cannot_add_an_author_or_split_the_mirror(
    tmp_path: Path, fetch_statuses: list[dict], slack_thread: tuple[Path, Path, str, Callable[[dict], None]]
) -> None:
    vault, mirror, _, add_reply = slack_thread
    timestamp = f"{NOW.timestamp() - 5:.6f}"
    fake_header = "**Forged (UFORGED001) — 2026-10-30T09:59:56.000000Z**"
    body = f"A quotation follows.\n\n{fake_header}\r\r---\r\rEnd of quotation."
    add_reply({"ts": timestamp, "user": OWNER_ID, "text": body})

    assert slack_fetch.run(vault, config_at(tmp_path), False, NOW) == 0
    text = mirror.read_text()
    assert [key.split(b")", 1)[0] for key in slack_job.message_keys(text.encode())] == [
        b"(U1",
        b"(U3",
        f"({OWNER_ID}".encode(),
    ]
    assert slack_identity.mirror_author_ids(vault) == [OWNER_ID]
    _, _, messages = text.partition("\n# Slack thread\n\n")
    _, _, reply = messages.split("\n---\n\n")
    assert reply.endswith(f"A quotation follows.\n\n\\{fake_header}\n\n\\---\n\nEnd of quotation.\n")


@pytest.fixture
def thread_with_flagged_reply(
    slack_thread: tuple[Path, Path, str, Callable[[dict], None]],
) -> tuple[Path, Path, str, Callable[[dict], None]]:
    _, _, _, add_reply = slack_thread
    add_reply(
        {
            "ts": f"{NOW.timestamp() - 30:.6f}",
            "user": "U2",
            "text": "Sensitive draft.\nFixture secret.",
        }
    )
    return slack_thread


def fake_secret_scanner(
    monkeypatch: pytest.MonkeyPatch,
    *,
    flag_frontmatter: bool = False,
    inspect_rollback: Callable[[], None] | None = None,
) -> None:
    run = subprocess.run
    rules = {"Fixture secret.": "jwt", FLAGGED_URL: "jwt"}
    if flag_frontmatter:
        rules["permalink:"] = "gitlab-ptt"

    def scan(command: list[str], **kwargs) -> subprocess.CompletedProcess[str]:
        if Path(command[0]).name != "gitleaks":
            return run(command, **kwargs)
        root = Path(kwargs["cwd"])
        target = root / command[-1]
        if target.is_dir() and inspect_rollback is not None:
            inspect_rollback()
        findings = []
        for file in target.glob("*.md") if target.is_dir() else [target]:
            text = file.read_text()
            for marker, rule in rules.items():
                if marker in text:
                    findings.append({"File": str(file.relative_to(root)), "RuleID": rule})
        return subprocess.CompletedProcess(command, 42 if findings else 0, json.dumps(findings), "")

    monkeypatch.setattr(subprocess, "run", scan)


@pytest.mark.usefixtures("fetch_statuses")
def test_secret_scan_withholds_only_the_flagged_reply(
    tmp_path: Path,
    thread_with_flagged_reply: tuple[Path, Path, str, Callable[[dict], None]],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    vault, mirror, key, add_reply = thread_with_flagged_reply
    rollback_checks = []

    def inspect_rollback() -> None:
        check(git(vault, "status", "--porcelain"), "")
        rollback_checks.append(True)

    fake_secret_scanner(monkeypatch, inspect_rollback=inspect_rollback)

    check(slack_fetch.run(vault, config_at(tmp_path), True, NOW), 0)
    check(rollback_checks, [])
    check(mirror.exists(), False)
    check(capsys.readouterr().out, "")

    check(slack_fetch.run(vault, config_at(tmp_path), False, NOW), 1)

    relative = mirror.relative_to(vault)
    text = git(vault, "show", f"HEAD:{relative}")
    check("Opening question." in text and "Closing answer." in text, True)
    check("**U2 (U2) — 2026-10-30T09:59:30Z**\n\nMessage withheld by the secret scan." in text, True)
    check("Sensitive draft." in text or "Fixture secret." in text or "jwt" in text, False)
    output = capsys.readouterr()
    link = next(line.removeprefix("permalink: ") for line in text.splitlines() if line.startswith("permalink: "))
    check(output.out, f"⚠ slack-fetch: 1 piece(s) newly withheld by the secret scan: {link}\n")
    check(
        [line for line in output.err.splitlines() if "withheld" in line],
        [
            f"[slack] withheld pieces in {relative} after secret scan (blocks=1 inventory_entries=0)",
        ],
    )
    result = json.loads((tmp_path / FETCHLOG_REL).read_text().splitlines()[-1])["result"]
    check(result["withheld"], 1)
    pending = artifact_state.load_state(config_at(tmp_path).ledger).get("thread_capture", {})
    check(key in pending.get("slack_refusals", {}), False)

    add_reply({"ts": f"{NOW.timestamp() - 5:.6f}", "user": "U4", "text": "One last reply."})
    check(slack_fetch.run(vault, config_at(tmp_path), False, NOW), 0)
    rewritten = git(vault, "show", f"HEAD:{relative}")
    check("One last reply." in rewritten and "Message withheld by the secret scan." in rewritten, True)
    check(capsys.readouterr().out, "")
    check(bool(rollback_checks), True)


@pytest.mark.usefixtures("fetch_statuses")
def test_secret_scan_withholds_a_link_from_the_message_and_inventory(
    tmp_path: Path,
    slack_thread: tuple[Path, Path, str, Callable[[dict], None]],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    vault, mirror, key, add_reply = slack_thread
    clean_url = "https://example.test/notes"
    add_reply(
        {
            "ts": f"{NOW.timestamp() - 30:.6f}",
            "user": "U2",
            "text": f"See <{FLAGGED_URL}> and <{clean_url}>.",
            "files": [{"id": "FNOTES", "name": "notes.txt"}],
        }
    )
    fake_secret_scanner(monkeypatch)
    channel, _, parent = key.partition("/")
    permalink = slack_fetch.permalink(channel, parent)

    check(slack_fetch.run(vault, config_at(tmp_path), False, NOW), 1)

    relative = mirror.relative_to(vault)
    text = git(vault, "show", f"HEAD:{relative}")
    fm = sac.mirror_frontmatter(text)
    check("Message withheld by the secret scan." in text, True)
    check(FLAGGED_URL in text, False)
    check((fm["reply_count"], fm["replies_paged"]), (2, True))
    check(slack_fetch.mirror_needs_reply_repair(mirror), False)
    _, inventory = sac.read_inventory(fm)
    check([item.source_id for item in inventory], ["FNOTES", clean_url])
    output = capsys.readouterr()
    check(output.out, f"⚠ slack-fetch: 2 piece(s) newly withheld by the secret scan: {permalink}\n")
    check(FLAGGED_URL in output.err or "jwt" in output.err, False)

    check(slack_fetch.run(vault, config_at(tmp_path), False, NOW), 0)
    check(git(vault, "show", f"HEAD:{relative}"), text)
    unchanged = json.loads((tmp_path / FETCHLOG_REL).read_text().splitlines()[-1])["result"]
    check((unchanged["nochange"], unchanged["commits"]), (1, 0))
    output = capsys.readouterr()
    check(output.out, "")
    check("withheld" in output.err or "secret refusal" in output.err, False)

    add_reply({"ts": f"{NOW.timestamp() - 5:.6f}", "user": "U4", "text": "One last reply."})
    check(slack_fetch.run(vault, config_at(tmp_path), False, NOW), 0)
    rewritten = git(vault, "show", f"HEAD:{relative}")
    check("One last reply." in rewritten and FLAGGED_URL not in rewritten, True)
    check(capsys.readouterr().out, "")


@pytest.mark.usefixtures("fetch_statuses")
def test_secret_scan_omits_an_inventory_only_link_and_keeps_the_message(
    tmp_path: Path,
    slack_thread: tuple[Path, Path, str, Callable[[dict], None]],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    vault, mirror, key, add_reply = slack_thread
    add_reply(
        {
            "ts": f"{NOW.timestamp() - 30:.6f}",
            "user": "U2",
            "text": "The message itself is clean.",
            "attachments": [{"from_url": FLAGGED_URL}],
        }
    )
    fake_secret_scanner(monkeypatch)

    check(slack_fetch.run(vault, config_at(tmp_path), False, NOW), 1)

    text = git(vault, "show", f"HEAD:{mirror.relative_to(vault)}")
    check("The message itself is clean." in text, True)
    check("Message withheld by the secret scan." in text or FLAGGED_URL in text, False)
    check(sac.read_inventory(sac.mirror_frontmatter(text)), (sac.ARTIFACTS_VERSION, []))
    channel, _, parent = key.partition("/")
    output = capsys.readouterr()
    check(
        output.out,
        f"⚠ slack-fetch: 1 piece(s) newly withheld by the secret scan: {slack_fetch.permalink(channel, parent)}\n",
    )
    check(FLAGGED_URL in output.err or "jwt" in output.err, False)


@pytest.mark.usefixtures("fetch_statuses")
def test_refusal_recovery_withholds_the_flagged_reply_and_settles_the_key(
    tmp_path: Path,
    thread_with_flagged_reply: tuple[Path, Path, str, Callable[[dict], None]],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    vault, mirror, key, _ = thread_with_flagged_reply
    fake_secret_scanner(monkeypatch)
    ledger = config_at(tmp_path).ledger
    artifact_state.Capture(ledger, "slack_refusals").take([key])
    recovered_at = NOW + timedelta(days=10)
    channel, _, parent = key.partition("/")
    slack_fetch.save_water(config_at(tmp_path), {channel: recovered_at.timestamp()})

    check(slack_fetch.run(vault, config_at(tmp_path), False, recovered_at), 1)

    text = git(vault, "show", f"HEAD:{mirror.relative_to(vault)}")
    check("Message withheld by the secret scan." in text and "Fixture secret." not in text, True)
    pending = artifact_state.load_state(ledger)["thread_capture"]["slack_refusals"]
    check(key in pending, False)
    link = slack_fetch.permalink(channel, parent)
    check(
        capsys.readouterr().out,
        f"⚠ slack-fetch: 1 piece(s) newly withheld by the secret scan: {link}\n",
    )


@pytest.mark.usefixtures("fetch_statuses")
def test_refusal_recovery_caps_the_withholding_alarm_at_five_threads(
    tmp_path: Path,
    slack_thread: tuple[Path, Path, str, Callable[[dict], None]],
    slack_http: Callable,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    vault, _, key, _ = slack_thread
    channel, _, _ = key.partition("/")
    parents = [f"{NOW.timestamp() - offset:.6f}" for offset in range(360, 0, -60)]

    def read(api: str, **params: str) -> dict:
        if api == "search.messages":
            return EMPTY_SEARCH
        if api == "conversations.replies":
            return {"messages": [{"ts": params["ts"], "user": "U1", "text": f"See <{FLAGGED_URL}>."}]}
        return {"messages": [], "channels": []}

    slack_http(read)
    fake_secret_scanner(monkeypatch)
    pending = artifact_state.Capture(config_at(tmp_path).ledger, "slack_refusals")
    pending.take([f"{channel}/{parent}" for parent in parents])
    recovered_at = NOW + timedelta(days=10)
    slack_fetch.save_water(config_at(tmp_path), {channel: recovered_at.timestamp()})

    check(slack_fetch.run(vault, config_at(tmp_path), False, recovered_at), 1)

    links = ", ".join(slack_fetch.permalink(channel, parent) for parent in parents[:5])
    check(
        capsys.readouterr().out,
        f"⚠ slack-fetch: 12 piece(s) newly withheld by the secret scan: {links} and 1 more\n",
    )


@pytest.mark.usefixtures("fetch_statuses")
def test_secret_scan_still_refuses_a_thread_with_flagged_frontmatter(
    tmp_path: Path,
    thread_with_flagged_reply: tuple[Path, Path, str, Callable[[dict], None]],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    vault, mirror, key, add_reply = thread_with_flagged_reply
    add_reply(
        {
            "ts": f"{NOW.timestamp() - 5:.6f}",
            "user": "U4",
            "text": "Here is the attachment.",
            "files": [{"id": "FFLAGGED", "name": "Fixture secret."}],
            "attachments": [{"from_url": FLAGGED_URL}],
        }
    )
    fake_secret_scanner(monkeypatch, flag_frontmatter=True)
    head = git(vault, "rev-parse", "HEAD")

    check(slack_fetch.run(vault, config_at(tmp_path), False, NOW), 1)

    check(mirror.exists(), False)
    check(git(vault, "rev-parse", "HEAD"), head)
    check(git(vault, "status", "--porcelain"), "")
    pending = artifact_state.load_state(config_at(tmp_path).ledger)["thread_capture"]
    check(key in pending["slack_refusals"], True)
    output = capsys.readouterr()
    relative = mirror.relative_to(vault)
    check(
        f"[slack] secret refusal {relative}: gitleaks flagged content: gitlab-ptt "
        "after withholding blocks=1 inventory_entries=2\n" in output.err,
        True,
    )
    logs = output.err + output.out
    check("Fixture secret." in logs or FLAGGED_URL in logs, False)
    check("gitlab-ptt" in output.out or "jwt" in output.out, False)

    recovered_at = NOW + timedelta(days=10)
    channel, _, _ = key.partition("/")
    slack_fetch.save_water(config_at(tmp_path), {channel: recovered_at.timestamp()})
    check(slack_fetch.run(vault, config_at(tmp_path), False, recovered_at), 0)
    deferred = capsys.readouterr()
    check(deferred.out, "")
    check(
        f"[slack] thread refusal recovery deferred {key}: gitleaks flagged content: gitlab-ptt "
        "after withholding blocks=1 inventory_entries=2\n" in deferred.err,
        True,
    )
    check("Fixture secret." in deferred.err or FLAGGED_URL in deferred.err, False)


@pytest.mark.parametrize(("kind", "channel"), [("dm", "DBEDS1"), ("ch", "CBEDS1")])
@pytest.mark.usefixtures("fetch_statuses")
def test_nightly_reconciliation_captures_old_edits_without_events(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, slack_http: Callable, kind: str, channel: str
) -> None:
    home = home_at(tmp_path)
    monkeypatch.setenv("SLACK_BOT_TOKEN", "fixture-bot")
    fresh_cache(
        home,
        detected=[channel] if kind == "ch" else [],
        detected_dms=[channel] if kind == "dm" else [],
        dm_meta={channel: {"kind": "im", "user": "U2"}} if kind == "dm" else {},
    )
    slack_fetch.save_water(config_at(home), {channel: NOW.timestamp()})
    seconds = int((NOW - timedelta(days=45)).timestamp())
    fraction = (NOW.date().toordinal() - seconds * 1_000_000) % 30
    parent = f"{seconds}.{fraction:06d}"
    vault = tmp_path / "vault"
    mirror = original_mirror(vault, kind, channel, parent, paged=True)
    edit = f"{seconds + 120}.123456"
    external, workspace = "UEXTERNAL01", "UWORKSPACE1"
    with mirror.open("a") as stream:
        stream.write(f"\n**someone ({external}) — 2026-10-01**\n")
    git(vault, "add", "--", mirror.relative_to(vault).as_posix())
    git(
        vault,
        "-c",
        "user.name=Fixture",
        "-c",
        "user.email=fixture@example.test",
        "commit",
        "-qm",
        "Add mirrored author",
    )
    with (home / "hub.toml").open("a") as stream:
        stream.write(f'owner_aliases = ["{OWNER_ID}"]\n')
    write_json(
        home / USERS_CACHE,
        [
            {"id": external, "real_name": "Old External Name"},
            {"id": workspace, "real_name": "Workspace Person"},
            {"id": OWNER_ID, "real_name": "Old Owner Name"},
        ],
    )

    def read(api: str, **params: str) -> dict:
        if api == "search.messages":
            return EMPTY_SEARCH
        if api == "users.info":
            check(params["user"], external)
            return {"user": {"id": external, "real_name": "External Person"}}
        if api != "conversations.replies":
            return {"messages": [], "channels": []}
        check((params["channel"], params["ts"]), (channel, parent))
        return {
            "messages": [
                {
                    "ts": parent,
                    "user": external,
                    "text": "Updated root",
                    "reply_count": 2,
                    "edited": {"ts": edit},
                },
                {"ts": f"{seconds + 30}.000000", "user": workspace, "text": "Original reply"},
                {
                    "ts": f"{seconds + 60}.000000",
                    "user": OWNER_ID,
                    "text": "Corrected decision",
                    "edited": {"ts": edit},
                },
            ]
        }

    slack_http(read)
    check(slack_fetch.run(vault, config_at(home), False, NOW), 0)
    text = mirror.read_text()
    for words, edited, author in (
        ("Updated root", True, f"External Person [unverified profile] ({external})"),
        ("Original reply", False, f"Workspace Person ({workspace})"),
        ("Corrected decision", True, f"Fixture Owner ({OWNER_ID})"),
    ):
        header = text.split(words, 1)[0].rstrip().splitlines()[-1]
        check(header.startswith(f"**{author} —"), True)
        check("· edited " in header, edited)
        if edited:
            check(".123456Z" in header, True)
    check(slack_fetch.load_water(config_at(home))[channel], NOW.timestamp())


@pytest.mark.parametrize(("kind", "channel", "category"), [("ch", "CBEDS1", "pin"), ("dm", "DBEDS1", "dm")])
def test_edit_refetch_versions_an_old_reply_and_obeys_capture_blocks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    slack_http: Callable,
    kind: str,
    channel: str,
    category: str,
) -> None:
    home = home_at(tmp_path)
    allow = home / "capture/channels.md"
    allow.parent.mkdir(exist_ok=True)
    parent = "1793354100.000000"
    author, replier = "UREFETCH001", "UREFETCH002"
    allow.write_text(f"## {category}\n{channel}\n")
    if kind == "dm":
        write_json(
            home / "cache/intake/allowlist.json",
            {"dm_meta": {channel: {"kind": "im", "user": author}}},
        )
    vault = tmp_path / "vault"
    mirror = original_mirror(vault, kind, channel, parent, paged=False)
    before = git(vault, "rev-parse", "HEAD")

    def get(api: str, **params: str) -> dict:
        check((api, params["channel"], params["ts"]), ("conversations.replies", channel, parent))
        return {
            "messages": [
                {"ts": parent, "user": author, "text": "Original thread", "reply_count": 1},
                {
                    "ts": "1793354160.000000",
                    "thread_ts": parent,
                    "user": replier,
                    "text": f"Corrected decision. See <@{author}>.",
                    "edited": {"ts": "1794324300.500000"},
                },
            ]
        }

    slack_http(get)
    write_json(
        home / "garden" / AUTHOR_CACHE,
        {
            author: asdict(SlackAuthor("Original Author", True, "", "TFERN01", False, "")),
            replier: asdict(SlackAuthor("Reply Author", True, "", "TFERN01", False, "")),
        },
    )
    settings = write_settings(tmp_path, vault)
    monkeypatch.setattr(slack_job, "offer_chat", lambda *_a, **_kw: "")
    monkeypatch.setenv("HUB_SETTINGS", str(settings))
    # Use the existing cron entry point with its unrelated channel scan disabled.
    monkeypatch.setattr(slack_fetch, "run", lambda *_a, **_kw: 0)
    check(slack_job.main(["--queue-edit", channel, parent]), 0)
    cron = ["--cron", "--budget-seconds", "0"]
    if kind == "dm":
        monkeypatch.delenv("SLACK_USER_TOKEN", raising=False)
        check(slack_job.main(cron), 1)
        check(git(vault, "rev-parse", "HEAD"), before)
    monkeypatch.setenv("SLACK_USER_TOKEN", "fixture")
    mode = ["--refetch-edit", channel, parent] if kind == "ch" else cron
    check(slack_job.main(mode), 0)
    text = mirror.read_text()
    check("Corrected decision. See @Original Author." in text and "· edited " in text, True)
    check(f"**Reply Author ({replier})" in text, True)
    check(f"**Original Author ({author})" in text, True)
    check("Original wording." in text, False)
    check(git(vault, "diff", "--name-only", before, "HEAD"), str(mirror.relative_to(vault)))
    slack_http(lambda *_a, **_kw: pytest.fail("Unexpected repeat or blocked Slack read"))
    check(slack_job.main(cron), 0)
    allow.write_text(f"## {category}\n{channel}\n## block\n{channel}\n")
    check(slack_fetch.refetch_edit(vault, config_at(home), channel, parent, dry_run=False), 0)


@pytest.mark.parametrize(("kind", "cid"), [("ch", "CBEDS1"), ("dm", "DBEDS1")])
@pytest.mark.usefixtures("fetch_statuses")
def test_fetch_refetches_old_parent_from_recent_search_replies(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
    cid: str,
    slack_http: Callable,
) -> None:
    home = home_at(tmp_path)
    (home / "capture/channels.md").write_text("## pin\nCBEDS1\n## block\nCBLOCKED\nDBLOCKED\n")
    write_json(
        home / "cache/intake/allowlist.json",
        {
            "detected": ["CBLOCKED"],
            "detected_dms": ["DBEDS1", "DBLOCKED"] if kind == "dm" else [],
            "refreshed": NOW.isoformat(),
            "detect_rule": DETECT_RULE,
        },
    )
    today = NOW.timestamp()
    watermark = {cid: today - 3600}
    slack_fetch.save_water(config_at(home), watermark)
    parent_date = NOW - timedelta(days=40)
    parent_ts = f"{parent_date.timestamp():.6f}"
    reply_ts = f"{today - 60:.6f}"
    parent = {"ts": parent_ts, "user": "U1", "text": "Old parent", "reply_count": 2}
    replies = [
        {"ts": f"{today - 120:.6f}", "user": "U2", "text": "Earlier reply"},
        {"ts": reply_ts, "user": "U2", "text": "Recent correction"},
    ]

    def match(cid: str, ts: str) -> dict:
        link = f"https://example.slack.com/archives/{cid}/p{ts.replace('.', '')}"
        return {"channel": {"id": cid}, "ts": ts, "permalink": f"{link}?thread_ts={parent_ts}"}

    def get(api: str, **params: object) -> dict:
        if api == "search.messages":
            matches = (
                [match("CBLOCKED", reply_ts), match("DBLOCKED", reply_ts)]
                if params["page"] == "1"
                else [match(cid, reply["ts"]) for reply in replies]
            )
            return {"messages": {"matches": matches, "paging": {"pages": 2}}}
        if api == "conversations.history":
            if params["channel"] == cid:
                check(float(str(params["oldest"])), watermark[cid] - 7 * 86400)
            return {"messages": []}
        check((api, params["channel"], params["ts"]), ("conversations.replies", cid, parent_ts))
        return {"messages": [parent, *replies]}

    mirrors: list[tuple[str, str]] = []

    def record(_vault: Path, rel: str, text: str, *_args: object) -> Committed:
        mirrors.append((rel, text))
        return Committed()

    slack_http(get)
    monkeypatch.setattr(slack_fetch, "write_and_commit", record)
    check(slack_fetch.run(tmp_path / "vault", config_at(home), False, NOW), 0)
    expected_path = slack_fetch.mirror_relpath(kind, cid, parent_ts, parent_date)
    check([rel for rel, _ in mirrors], [expected_path])
    check("Recent correction" in mirrors[0][1], True)
    check(slack_fetch.load_water(config_at(home)), watermark)


@pytest.mark.usefixtures("fetch_statuses")
def test_budget_deferral_is_logged_but_does_not_warn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, slack_http: Callable, capsys: pytest.CaptureFixture[str]
) -> None:
    home = home_at(tmp_path)
    (home / "capture/channels.md").write_text("## pin\nC1SPROUT\nC2DEFER\n")
    fresh_cache(home)

    def collect(*args, **kwargs):
        check(args[4], "C1SPROUT")
        return slack_fetch.SourceResult(budget_cut=True)

    monkeypatch.setattr(slack_fetch, "collect_channel", collect)
    slack_http(lambda api, **_params: EMPTY_SEARCH if api == "search.messages" else {"messages": []})
    assert slack_fetch.run(tmp_path / "vault", config_at(home), False, NOW) == 0
    output = capsys.readouterr()
    assert output.out == ""
    assert "run budget deferred 2 source(s)" in output.err
    last = json.loads((home / FETCHLOG_REL).read_text().splitlines()[-1])
    assert last["deferred"] == ["C2DEFER"]


def test_only_real_errors_warn_when_other_channels_wait_for_the_next_fetch(
    tmp_path: Path,
    fetch_statuses: list[dict],
    monkeypatch: pytest.MonkeyPatch,
    slack_http: Callable,
) -> None:
    home = home_at(tmp_path)
    channels = ["C1ERROR", "C2CEILING", "C3FROZEN", "C4BUDGET", "C5DEFER"]
    (home / "capture/channels.md").write_text("## pin\n" + "\n".join(channels) + "\n")
    fresh_cache(home)
    original_collect = slack_fetch.collect_channel
    result = slack_fetch.SourceResult

    def collect(*args, **kwargs):
        cid = args[4]
        if cid == "C1ERROR":
            raise RuntimeError("conversations.history: missing_scope")
        if cid == "C2CEILING":
            return result(ceiling_cut=True)
        if cid == "C3FROZEN":
            return original_collect(*args, **kwargs)
        if cid == "C4BUDGET":
            return result(budget_cut=True)
        pytest.fail(f"Deferred source was unexpectedly attempted: {cid}")

    def get(api: str, **_params: str) -> dict:
        if api == "search.messages":
            return EMPTY_SEARCH
        return {"messages": [{"ts": str(NOW.timestamp() - 60), "user": "UOWNER", "text": "update"}]}

    monkeypatch.setattr(slack_fetch, "collect_channel", collect)
    slack_http(get)
    fake_secret_scanner(monkeypatch)
    monkeypatch.setattr(slack_fetch, "write_and_commit", lambda *_args: Committed(REFUSED, "frozen mirror"))
    check(slack_fetch.run(tmp_path / "vault", config_at(home), False, NOW), 1)
    rows = channel_coverage(config_at(home), [], fetch_statuses[-1])
    check(
        {row.channel: row.state for row in rows},
        {
            "C1ERROR": "fetch_failing",
            "C2CEILING": "excluded",
            "C3FROZEN": "excluded",
            "C4BUDGET": "excluded",
            "C5DEFER": "excluded",
        },
    )
    warnings = "\n".join(coverage_warnings(rows, str))
    check("C1ERROR" in warnings and "missing_scope" in warnings, True)
    check(any(cid in warnings for cid in channels[1:]), False)


@pytest.mark.usefixtures("fetch_statuses")
def test_joined_orchard_channels_need_no_top_level_activity(
    tmp_path: Path,
    slack_http: Callable,
) -> None:
    home = home_at(tmp_path)
    joined = {
        "CNEW": "project-orchard-new-beds",
        "CEXT": "ext-garden-orchard-org",
        "CPROJECT": "orchard-project-greenhouse-seed-trays",
        "CBEDS": "bed-rows-3-5",
        "CMAP": "bed-shared-seed-shed",
    }
    probed = []

    def get(api: str, **params: str) -> dict:
        if api == "users.conversations":
            if not params["types"].startswith("public"):
                return {"channels": []}
            if params.get("cursor") == "next":
                return {"channels": [{"id": "CQUIET", "name": "orchardforum"}]}
            return {
                "channels": [{"id": cid, "name": name} for cid, name in joined.items()],
                "response_metadata": {"next_cursor": "next"},
            }
        probed.append(params["channel"])
        return {"messages": []}

    slack_http(get)
    client = slack_fetch.slack_client("fixture")
    cache, outcome = slack_fetch.run_detection(client, config_at(home), NOW, [], [], False)
    assert cache is not None
    check(outcome, "promoted")
    check(set(cache["detected"]), set(joined))
    check(probed, ["CQUIET"])


@pytest.mark.parametrize(("hours", "due"), [(3, False), (24, True)])
def test_newly_active_chats_are_looked_for_every_day(tmp_path: Path, hours: int, due: bool) -> None:
    home = home_at(tmp_path)
    fresh_cache(home, detected=[], detected_dms=[])
    config = config_at(home)
    cache = slack_fetch.load_detect_cache(config)
    assert slack_fetch.detect_is_stale(config, cache, NOW + timedelta(hours=hours)) is due


def test_old_cache_and_inactive_draft_refresh_before_fetch_and_blocks_win(
    tmp_path: Path,
    fetch_statuses: list[dict],
    slack_http: Callable,
) -> None:
    home = home_at(tmp_path)
    (home / "capture/channels.md").write_text("## pin\n## block\nCBLOCK\n")
    write_json(
        home / "cache/intake/allowlist.json",
        {
            "detect_rule": "activity_v2",
            "refreshed": NOW.isoformat(),
            "detected": [],
            "detected_dms": [],
        },
    )
    write_json(
        home / "cache/intake/allowlist.json.draft",
        {"activity_v2": True, "membership": {"CMAP": "channel"}, "channel_probe": {"CMAP": False}},
    )
    reads = {}

    def get(api: str, **params: str) -> dict:
        if api == "search.messages":
            return EMPTY_SEARCH
        if api == "users.conversations":
            return {
                "channels": [
                    {"id": "CMAP", "name": "project-orchard-map"},
                    {"id": "CBLOCK", "name": "project-orchard-closed"},
                ]
                if params["types"].startswith("public")
                else []
            }
        reads[params["channel"]] = params
        return {"messages": []}

    slack_http(get)
    check(slack_fetch.run(tmp_path / "vault", config_at(home), False, NOW), 0)
    check(
        fetch_statuses[-1]["channels"],
        {"CMAP": {"reason": "read", "error": ""}},
    )
    check("CBLOCK" in reads, False)
    check(float(reads["CMAP"]["oldest"]), NOW.timestamp() - 30 * 86400)
    check((home / "cache/intake/allowlist.json.draft").exists(), False)


pytestmark = pytest.mark.usefixtures("slack_runtime", "slack_http")
