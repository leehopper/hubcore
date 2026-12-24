"""Run fixture capture end to end."""

from __future__ import annotations

import json
from collections.abc import Callable
from contextlib import closing
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path

import pytest
from slack_fixtures import AGENT_DM, FORMER_AGENT_DM, OWNER_ID, check, git, write_settings

from hubcore import queue
from hubcore.cli import main as hub_cli
from hubcore.layout import subjects, update_subject_header
from hubcore.settings import load
from hubhost import slack_fetch, slack_job
from hubhost.artifact_state import load_state, save_state
from hubhost.slack_settings import read_slack_settings
from hubhost.vault_commit import REFUSED, Committed

NOW = datetime(2026, 10, 30, 10, tzinfo=UTC)
PROJECT, WORK, REFUSAL, GONE, ERROR = "CMUSEUM1", "CBEDS01", "CREFUS1", "CGONE01", "CERROR1"
DM, GROUP, BLOCKED = "DPEOPLE1", "CGROUP1", "UBLOCKED01"
OTHER = "U000000002"


def stamp(seconds: int) -> str:
    return f"{NOW.timestamp() - seconds:.6f}"


def post(seconds: int, label: str, user: str = OTHER, **fields) -> dict:
    return {"ts": stamp(seconds), "user": user, "text": label, **fields}


class SlackFixture:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, str]] = []
        self.edited = self.deleted = False
        self.parent = post(1800, "Fixture parent", reply_count=1, latest_reply=stamp(1790))
        self.older = post(40 * 86400, "Fixture old parent", reply_count=1, latest_reply=stamp(20))
        self.file = {"id": "F000000001", "name": "fixture.txt", "mimetype": "text/plain"}
        self.directory = [
            {"id": PROJECT, "name": "project-museum-seeds", "purpose": "Fixture project"},
            {"id": WORK, "name": "garden"},
            {"id": REFUSAL, "name": "refusal"},
            {"id": GONE, "name": "retired"},
            {"id": ERROR, "name": "failing"},
            {"id": DM, "name": "Fixture DM", "im": True, "is_im": True, "user": OTHER},
            {"id": GROUP, "name": "Fixture group", "mpim": True, "is_mpim": True},
            {"id": AGENT_DM, "name": "Agent route", "im": True, "is_im": True, "user": "U000000003"},
        ]

    def get(self, api: str, **params: str) -> dict:
        cid = params.get("channel", "")
        self.calls.append((api, cid, params.get("limit", "")))
        if api == "users.conversations":
            is_dm = not params["types"].startswith("public")
            return {"channels": [row for row in self.directory if bool(row.get("im") or row.get("mpim")) == is_dm]}
        if api == "conversations.members":
            check(cid, GROUP)
            return {"members": [OTHER, BLOCKED]}
        if api == "users.info":
            return {
                "user": {
                    "id": params["user"],
                    "real_name": "Fixture Author",
                    "profile": {"email": "fixture@example.test"},
                }
            }
        if api == "search.messages":
            return {
                "messages": {
                    "matches": [{"channel": {"id": PROJECT}, "ts": stamp(20), "thread_ts": self.older["ts"]}],
                    "paging": {"pages": 1},
                }
            }
        if api == "conversations.history":
            if cid == GONE:
                return {"ok": False, "error": "channel_not_found"}
            if cid == ERROR:
                return {"ok": False, "error": "fixture_read_error"}
            histories = {
                PROJECT: [],
                WORK: [
                    self.parent,
                    post(1900, "Fixture earlier turn"),
                    post(1801, "Fixture blocked bot", bot_id="B0000000001"),
                ],
                REFUSAL: [post(2000, "Fixture refusal")],
                DM: [] if self.deleted else [post(1200, "Fixture direct message")],
                GROUP: [post(1190, "Fixture excluded group")],
                AGENT_DM: [
                    post(1180, "Fixture agent reply", "U000000003", bot_id="BAGENT"),
                    post(1170, "Fixture plain owner turn", OWNER_ID),
                    post(1160, "", OWNER_ID, files=[self.file]),
                ],
            }
            return {"messages": [row for row in histories[cid] if float(row["ts"]) >= float(params["oldest"])]}
        check(api, "conversations.replies")
        if cid == PROJECT:
            return {"messages": [self.older, post(20, "Fixture reply-only activity")]}
        if cid == REFUSAL:
            return {"messages": [post(2000, "Fixture refusal")]}
        check(cid, WORK)
        reply = post(1790, "Fixture edited reply" if self.edited else "Fixture first reply")
        if self.edited:
            reply["edited"] = {"ts": stamp(30)}
        return {"messages": [self.parent, reply]}


def _digest(blob: bytes) -> str:
    return sha256(blob).hexdigest()


def _cache_snapshot(home: Path) -> dict[str, str]:
    cache = home / "cache/intake"
    return {path.name: _digest(path.read_bytes()) for path in sorted(cache.iterdir()) if path.is_file()}


def _ledger_snapshot(path: Path) -> dict:
    ledger = load_state(path)
    if "thread_capture" in ledger:
        # Capture stamps are random ownership tokens. Compare the pending keys.
        ledger["thread_capture"] = {lane: sorted(rows) for lane, rows in ledger["thread_capture"].items()}
    return ledger


def _replay(
    home: Path,
    patch: pytest.MonkeyPatch,
    slack_http: Callable,
    capsys: pytest.CaptureFixture[str],
) -> dict:
    home.mkdir()
    vault = home / "vault"
    settings_path = write_settings(home)
    settings_path.write_text(
        settings_path.read_text()
        .replace('name = "Fixture Owner"', 'name = "Sam Rivers"')
        .replace('names = ["example"]', 'names = ["museum"]')
        .replace('detect_rule = "activity_v3_orchard"', 'detect_rule = "activity_v3_museum"')
        .replace('coverage_segments = ["orchard"]', 'coverage_segments = ["museum"]')
        + f'agent_dm_id = "{AGENT_DM}"\nowner_user_id = "{OWNER_ID}"\n'
        + f'historical_agent_dm_ids = ["{FORMER_AGENT_DM}"]\n'
        + 'blocked_bots = ["B0000000001", "B0000000002"]\n'
    )
    settings = load(settings_path)
    config = read_slack_settings(settings)
    fixture = SlackFixture()
    assert config.allowlist
    config.allowlist.parent.mkdir()
    config.allowlist.write_text(
        f"## pin\n{WORK}\n{REFUSAL}\n{GONE}\n{ERROR}\n## dm\n{DM}\n{GROUP}\n## block\n{BLOCKED}\n"
    )
    config.channels_cache.parent.mkdir()
    config.channels_cache.write_text(json.dumps(fixture.directory))
    patch.setenv("SLACK_USER_TOKEN", "fixture")
    patch.delenv("SLACK_BOT_TOKEN", raising=False)
    patch.setenv("HERMES_HOME", str(home))
    save_state(config.ledger, {})
    patch.setenv("GIT_AUTHOR_DATE", NOW.isoformat())
    patch.setenv("GIT_COMMITTER_DATE", NOW.isoformat())
    check(hub_cli(["--settings", str(settings_path), "init"]), 0)
    root = next(subject for subject in subjects(settings).values() if subject.scope == "museum")
    root.path.write_bytes(update_subject_header(root, keys=(f"slack:{WORK}",)))
    git(vault, "add", "subjects")
    git(vault, "commit", "-qm", "Fixture channel root key")
    base = git(vault, "rev-parse", "HEAD")
    slack_http(fixture.get, bearer="fixture")

    fetch, chat, argument = slack_fetch, slack_job, config
    runtime = slack_fetch.fetch_context(config)

    patch.setattr(fetch, "iso_now", lambda: NOW.strftime("%Y-%m-%dT%H:%M:%SZ"))
    withheld = True
    original_write = fetch.write_and_commit

    def write(vault: Path, rel: str, text: str, message: str, dry_run: bool) -> Committed:
        if withheld and f"/{REFUSAL.lower()}-" in rel:
            return Committed(REFUSED, "fixture refusal")
        return original_write(vault, rel, text, message, dry_run)

    patch.setattr(fetch, "write_and_commit", write)
    patch.setattr(fetch, "secret_findings", lambda *_a, **_kw: {})
    with runtime:
        # Stop after membership enumeration. A reply-only project qualifies before the budget cut.
        with pytest.MonkeyPatch.context() as interrupt:
            left = iter((float("inf"), 0.0))
            interrupt.setattr(fetch, "budget_left", lambda: next(left))
            _, outcome = fetch.run_detection(fetch.slack_client("fixture"), argument, NOW, [DM], [BLOCKED], False)
        check(outcome, "resumed")
        draft = _cache_snapshot(home)
        check(sorted(draft), ["allowlist.json.draft"])

        # The first thread commit has landed when the writer loses its next checkpoint.
        with pytest.MonkeyPatch.context() as interrupt:

            def cut(*_args) -> None:
                raise OSError("fixture interruption")

            interrupt.setattr(fetch, "save_water", cut)
            with pytest.raises(OSError, match="fixture interruption"):
                fetch.run(vault, argument, False, NOW)
        check(fetch.load_water(argument), {})
        check(git(vault, "rev-parse", "HEAD") != base, True)
        interrupted = _cache_snapshot(home)
        code = fetch.run(vault, argument, False, NOW)
        check(code, 1)
        initial_ledger = _ledger_snapshot(config.ledger)
        check(initial_ledger["thread_capture"]["slack_refusals"], [f"{REFUSAL}/{stamp(2000)}"])
        check((PROJECT in fetch.load_detect_cache(argument)["detected"]), True)
        # The group is checked for membership but never read by the collector.
        check(("conversations.members", GROUP, "200") in fixture.calls, True)
        check(("conversations.history", GROUP, "200") in fixture.calls, False)
        check(GROUP in fetch.load_water(argument), False)

        channels = chat.load_channels(config.channels_cache, config.party_prefix)

        def rows(since: str) -> list[dict]:
            files = chat.changed_between(vault, slack_job.CHAT_RAW_TREES, since)
            return chat.chat_rows(vault, files, channels, settings.timezone, agent_dms=config.agent_dm_ids)

        def offer_recent(now: datetime) -> None:
            problem = slack_job.offer_chat(settings, config, settings_path, now=now)
            check(problem, "")

        initial = rows(base)
        offer_recent(NOW)
        keys = {row["source_id"].split(":")[1].split("-")[0]: row["keys"] for row in initial}
        check(keys, {PROJECT: [f"slack:{PROJECT}=museum-seeds"], WORK: [f"slack:{WORK}"], DM: []})
        agent = list((vault / "raw/slack/dm").rglob(f"{AGENT_DM.lower()}-*.md"))
        check(len(agent), 1)
        agent_text = agent[0].read_text()
        check(f"({OWNER_ID})" in agent_text and fixture.file["id"] in agent_text, True)
        check("Fixture agent reply" in agent_text or "Fixture plain owner turn" in agent_text, False)

        before = git(vault, "rev-parse", "HEAD")
        # Queue the gateway edit, then let the scheduled recovery consume it.
        fixture.edited = True
        parent = fixture.parent["ts"]
        check(fetch.queue_edit(config, WORK, parent), 0)
        pending_edit = _ledger_snapshot(config.ledger)
        check(pending_edit["thread_capture"]["slack_replies"], [f"{WORK}/{parent}"])
        check(fetch.retry_edits(vault, argument, dry_run=False), 0)
        edit = rows(before)
        offer_recent(NOW)
        check(len(edit), 1)
        original = next(row for row in initial if row["source_id"] == edit[0]["source_id"])
        check(original["fingerprint"] != edit[0]["fingerprint"], True)

        fixture.deleted = True
        withheld = False
        before = git(vault, "rev-parse", "HEAD")
        recovered_at = NOW + timedelta(days=8)
        water = fetch.load_water(argument)
        water[REFUSAL] = recovered_at.timestamp()
        fetch.save_water(argument, water)
        check(fetch.run(vault, argument, False, recovered_at), 1)
        finished = rows(before)
        offer_recent(NOW)
        check({row["source_id"] for row in finished}, {f"slack:{DM}-{stamp(1200)}", f"slack:{REFUSAL}-{stamp(2000)}"})
        deleted = next(row for row in finished if f":{DM}-" in row["source_id"])
        check("redacted: true\n" in (vault / deleted["path"]).read_text(), True)
        files = {str(p.relative_to(vault)): _digest(p.read_bytes()) for p in (vault / "raw/slack").rglob("*.md")}
        ledger = _ledger_snapshot(config.ledger)
        check(ledger["thread_capture"], {"slack_refusals": [], "slack_replies": []})
        check(git(vault, "status", "--porcelain"), "")
        check(set(fetch.load_tombstones(argument)), {GONE})

    def row_snapshots(offers: list[dict]) -> list[dict]:
        return [{**row, "context": _digest(row["context"].encode())} for row in offers]

    with closing(queue.open_db(settings, readonly=True)) as db:
        versions = [
            tuple(row)
            for row in db.execute(
                "SELECT source_id, path, scope, fingerprint, context, keys, version "
                "FROM source_versions ORDER BY source_id, version"
            )
        ]
    check(len(versions), 7)
    by_channel = {row[0].split(":")[1].split("-")[0]: row[2] for row in versions}
    check(by_channel, {PROJECT: "museum", WORK: "museum", DM: "shared", REFUSAL: "shared"})
    output = capsys.readouterr()
    return {
        "draft": draft,
        "interrupted": interrupted,
        "cache": _cache_snapshot(home),
        "authors": _digest(config.author_cache.read_bytes()),
        "files": files,
        "queue": _digest(repr(versions).encode()),
        "offers": [row_snapshots(offers) for offers in (initial, edit, finished)],
        "ledgers": [initial_ledger, pending_edit, ledger],
        "alerts": _digest(output.out.encode()),
        "reads": fixture.calls,
    }


def test_slack_capture_replay(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, slack_http: Callable, capsys) -> None:
    _replay(tmp_path / "core", monkeypatch, slack_http, capsys)
