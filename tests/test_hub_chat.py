from __future__ import annotations

import json
import subprocess
from collections.abc import Callable
from contextlib import closing
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from slack_fixtures import AGENT_DM, FORMER_AGENT_DM, OWNER_ID, check, config_at, git
from test_librarian import call, model, prompts

from hubcore import queue
from hubcore.settings import Settings
from hubhost import slack_fetch
from hubhost.hub_thread import read_header
from hubhost.slack_job import (
    CHAT_RAW_TREES,
    changed_between,
    changed_threads,
    chat_rows,
    load_channels,
    party_names,
)
from hubhost.slack_settings import SlackOwner

HISTORICAL_AGENT_DM_IDS = frozenset((AGENT_DM, FORMER_AGENT_DM))
PREFIX = "party-"
PAIRS = [f"{PREFIX}plot{i}-{kind}" for i in range(12) for kind in ("seeds", "beds")]
ORIGINAL_REPLY = "We decided to send the draft on Monday."
EDITED_REPLY = "We decided to send the draft on Tuesday."


def thread(vault: Path, channel: str, stamp: str, body: str, captured: str = "1") -> str:
    relative = f"raw/chat/ch/2026/01/02/{channel.lower()}-{stamp}.md"
    path = vault / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f"---\nslack_channel: {channel}\nslack_ts: '{stamp}'\ncaptured: {captured}\n---\n# Thread\n{body}",
        encoding="utf-8",
    )
    return relative


def commit(vault: Path, when: str) -> None:
    env = {
        "GIT_AUTHOR_DATE": when,
        "GIT_COMMITTER_DATE": when,
        "PATH": "/usr/bin:/bin:/opt/homebrew/bin",
    }
    subprocess.run(["git", "-C", str(vault), "add", "-A"], check=True, env=env)
    identity = ["-c", "user.name=t", "-c", "user.email=t@t"]
    subprocess.run(["git", "-C", str(vault), *identity, "commit", "-qm", "capture"], check=True, env=env)


def test_a_party_is_read_from_channel_names_without_a_list() -> None:
    names = [
        *PAIRS,
        f"{PREFIX}plot3-new-flower-beds",
        f"{PREFIX}plot3-tour",
        f"{PREFIX}seeds-other-co",
        f"{PREFIX}lonely-thing",
        "general",
    ]
    parties = party_names(names, PREFIX)
    # The kind words were never listed: they are the words that end many different names.
    check(parties[f"{PREFIX}plot3-seeds"], "plot3")
    # A project's channel and an odd one both join the party their name starts with.
    check(parties[f"{PREFIX}plot3-new-flower-beds"], "plot3")
    check(parties[f"{PREFIX}plot3-tour"], "plot3")
    check(parties[f"{PREFIX}seeds-other-co"], "other-co")
    check(parties[f"{PREFIX}lonely-thing"], "lonely-thing")
    check("general" in parties, False)


def test_rows_key_a_channel_and_never_a_direct_message(tmp_path: Path) -> None:
    directory = tmp_path / "channels.json"
    rows = [{"id": f"C{i:07d}", "name": name, "purpose": ""} for i, name in enumerate(PAIRS)]
    rows += [
        {"id": "CFERN0001", "name": "general", "purpose": "Garden  news"},
        {"id": "DPERSON01", "name": "@pat", "im": True},
    ]
    directory.write_text(json.dumps(rows), encoding="utf-8")
    channels = load_channels(directory, PREFIX)
    files = [
        thread(tmp_path, "C0000000", "1767399300.000100", "hello"),
        thread(tmp_path, "CFERN0001", "1767369600.000200", "hello"),
        thread(tmp_path, "DPERSON01", "1767369600.000300", "hello"),
        thread(tmp_path, "CUNKNOWN1", "1767369600.000400", "hello"),
    ]
    party, fernhill, direct, unknown = chat_rows(tmp_path, files, channels, ZoneInfo("America/New_York"))
    check(party["keys"], ["slack:C0000000=plot0"])
    check(party["source_id"], "slack:C0000000-1767399300.000100")
    check("date: 2026-01-02" in party["context"], True)
    check(fernhill["keys"], ["slack:CFERN0001"])
    check("about the place: Garden news" in fernhill["context"], True)
    check((direct["keys"], "direct message" in direct["context"]), ([], True))
    check((unknown["keys"], unknown["family"]), ([], "chat"))
    # The same messages give the same fingerprint, however capture renders them.
    check(len({row["fingerprint"] for row in (party, fernhill, direct, unknown)}), 1)


def test_the_owners_direct_messages_with_the_agent_are_left_to_the_sessions_family(
    tmp_path: Path,
) -> None:
    directory = tmp_path / "channels.json"
    rows = [{"id": cid, "name": "@agent", "im": True} for cid in HISTORICAL_AGENT_DM_IDS]
    directory.write_text(json.dumps([*rows, {"id": "DPERSON01", "name": "@pat", "im": True}]))
    channels = load_channels(directory, PREFIX)
    agent = [thread(tmp_path, cid, "1767369600.000100", "hello") for cid in HISTORICAL_AGENT_DM_IDS]
    person = thread(tmp_path, "DPERSON01", "1767369600.000200", "hello")
    check(
        [row["path"] for row in chat_rows(tmp_path, [*agent, person], channels, agent_dms=HISTORICAL_AGENT_DM_IDS)],
        [person],
    )


def test_an_unreadable_channel_directory_is_a_problem_not_an_empty_one(tmp_path: Path) -> None:
    for text in ("[]", "not json"):
        (tmp_path / "channels.json").write_text(text, encoding="utf-8")
        with pytest.raises(OSError, match="channel directory"):
            load_channels(tmp_path / "channels.json", PREFIX)
    with pytest.raises(OSError):
        load_channels(tmp_path / "absent.json", PREFIX)


def test_only_a_new_thread_or_one_with_a_message_added_is_offered(tmp_path: Path) -> None:
    subprocess.run(["git", "-C", str(tmp_path), "init", "-q"], check=True)
    said = "**Pat Lee (U0000001) \u2014 2026-01-02T09:00:00Z**\n\nfirst, with @Sam Roe\n"
    replied = thread(tmp_path, "C0000001", "1.1", said)
    thread(tmp_path, "C0000002", "1.2", said)
    commit(tmp_path, "2026-01-02T10:00:00")
    thread(
        tmp_path,
        "C0000001",
        "1.1",
        said + "\n---\n\n**Sam Roe (U0000002) \u2014 2026-01-03T09:00:00Z**\n\nreply\n",
        captured="2",
    )
    # Capture restamped this one's header and rendered its names anew, and nothing was said.
    renamed = said.replace("Pat Lee", "Patricia Lee [unverified profile]").replace("Roe", "Roe [unverified profile]")
    thread(tmp_path, "C0000002", "1.2", renamed, captured="2")
    added = thread(tmp_path, "C0000003", "1.3", "new\n")
    commit(tmp_path, "2026-01-05T10:00:00")
    check(changed_threads(tmp_path, ["raw/chat/ch"], date(2026, 1, 4)), sorted([replied, added]))
    # Before the vault's first commit every thread is new.
    check(len(changed_threads(tmp_path, ["raw/chat/ch"], date(2026, 1, 1))), 3)


def test_an_edit_and_reedit_are_offered_but_a_name_refresh_is_not(tmp_path: Path) -> None:
    git(tmp_path, "init", "-q")
    trees = ["raw/chat/ch"]
    head = "**Pat Lee (U1) — 2026-01-02T09:00:00Z"
    relative = thread(tmp_path, "C0000001", "1767344400.000100", f"{head}**\n\nSend Monday.\n")
    commit(tmp_path, "2026-01-02T10:00:00")
    original = git(tmp_path, "rev-parse", "HEAD")

    path = tmp_path / relative
    text = path.read_text().replace(
        f"{head}**\n\nSend Monday.",
        f"{head} · edited 2026-01-02T09:05:00.123456Z**\n\nSend Tuesday.",
    )
    path.write_text(text)
    commit(tmp_path, "2026-01-02T11:00:00")
    first_edit = git(tmp_path, "rev-parse", "HEAD")
    check(changed_between(tmp_path, trees, original), [relative])

    renamed = text.replace("Pat Lee", "Patricia Lee")
    path.write_text(renamed)
    commit(tmp_path, "2026-01-02T12:00:00")
    check(changed_between(tmp_path, trees, first_edit), [])
    name_refresh = git(tmp_path, "rev-parse", "HEAD")

    path.write_text(renamed.replace(".123456Z", ".654321Z").replace("Tuesday", "Wednesday"))
    commit(tmp_path, "2026-01-02T13:00:00")
    check(changed_between(tmp_path, trees, name_refresh), [relative])


@pytest.fixture
def capture_old_thread(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, slack_http: Callable) -> Callable[[str], None]:
    vault = tmp_path / "hub"
    vault.mkdir()
    git(vault, "init", "-qb", "main")
    git(vault, "config", "user.name", "Chat test")
    git(vault, "config", "user.email", "chat@example.test")
    now = datetime(2026, 1, 5, 12, tzinfo=UTC)
    sent = now - timedelta(days=5)
    reply_ts = f"{(sent + timedelta(minutes=1)).timestamp():.6f}"
    parent = {
        "ts": f"{sent.timestamp():.6f}",
        "user": "U1",
        "text": "When should we send the draft?",
        "reply_count": 1,
        "latest_reply": reply_ts,
    }
    reply: dict = {"ts": reply_ts, "user": "U2", "text": ORIGINAL_REPLY}

    def get(method: str, **params: str) -> dict:
        if method == "conversations.history":
            return {"messages": [parent] if float(params["oldest"]) <= sent.timestamp() else []}
        check(method, "conversations.replies")
        check(params["ts"], parent["ts"])
        return {"messages": [parent, reply]}

    slack_http(get)
    client = slack_fetch.slack_client("fixture")
    monkeypatch.setattr(slack_fetch, "display_name", str)
    water = {"CBEDS1": now.timestamp()}

    def capture(words: str) -> None:
        if words != reply["text"]:
            reply.update(text=words, edited={"user": "U2", "ts": f"{now.timestamp():.6f}"})
        result = slack_fetch.collect_channel(client, vault, config_at(tmp_path), "ch", "CBEDS1", water, now, False)
        check(result.complete, True)

    return capture


def test_an_older_reply_edit_is_offered_as_a_new_chat_version(
    tmp_path: Path, capture_old_thread: Callable[[str], None]
) -> None:
    vault = tmp_path / "hub"
    capture_old_thread(ORIGINAL_REPLY)
    base = git(vault, "rev-parse", "HEAD")
    threads = changed_threads(vault, CHAT_RAW_TREES, date(2026, 1, 5))
    (original,) = chat_rows(vault, threads, {})

    capture_old_thread(EDITED_REPLY)
    (edited,) = chat_rows(vault, changed_between(vault, CHAT_RAW_TREES, base), {})
    check(edited["source_id"], original["source_id"])
    check(edited["fingerprint"] == original["fingerprint"], False)
    check(EDITED_REPLY in (vault / edited["path"]).read_text(), True)
    revision = git(vault, "rev-parse", "HEAD")
    capture_old_thread(EDITED_REPLY)
    check(git(vault, "rev-parse", "HEAD"), revision)


@pytest.mark.parametrize("human_user", ["U3", "U4"], ids=["cached-author", "uncached-author"])
def test_capture_and_intake_settle_only_threads_made_entirely_of_slack_notices(
    hub: Settings, settings_path: Path, slack_http: Callable, human_user: str
) -> None:
    config = replace(config_at(settings_path.parent), owner=SlackOwner(AGENT_DM, OWNER_ID))
    config.users_cache.parent.mkdir(parents=True, exist_ok=True)
    config.users_cache.write_text(json.dumps([{"id": "U2", "is_bot": True}, {"id": "U3", "is_bot": False}]))
    log = model(settings_path, "reply = dict(outcome='skip', records=[], skip_reason='Model skip')")
    stamp = "1767369600.000100"
    replied = "1767369610.000200"
    join = {"ts": stamp, "user": "U1", "text": "A person joined.", "subtype": "channel_join"}
    bot = {"ts": replied, "user": "U2", "text": "Automated reminder.", "bot_id": "B1"}
    human = bot | {"user": human_user, "text": "I approved the release.", "subtype": "thread_broadcast"}
    slackbot = bot | {"ts": "1767369620.000300", "user": "USLACKBOT"}
    app = {"ts": "1767369630.000400", "text": "App reminder.", "bot_id": "B2"}
    messages = {
        "CNOTICE1": [join | {"reply_count": 3}, bot, slackbot, app],
        "CMIXED01": [join | {"reply_count": 1}, human],
        AGENT_DM: [join],
    }
    slack_http(lambda method, **params: {"messages": messages[params["channel"]]})
    client = slack_fetch.slack_client("fixture")
    when = datetime.fromtimestamp(float(stamp), UTC)
    paths = {}
    with slack_fetch.fetch_context(config):
        for channel in messages:
            kind = "dm" if channel == AGENT_DM else "ch"
            path = slack_fetch.mirror_relpath(kind, channel, stamp, when)
            assert slack_fetch.restamp_mirror(client, hub.root, kind, channel, stamp, path, False).ok
            paths[channel] = path
    assert read_header(hub.root / paths["CNOTICE1"])["automated_notice"] is True
    assert "automated_notice" not in read_header(hub.root / paths["CMIXED01"])
    assert "automated_notice" not in read_header(hub.root / paths[AGENT_DM])
    rows = chat_rows(hub.root, paths.values(), {}, hub.timezone, agent_dms=config.agent_dm_ids)
    assert {row["path"] for row in rows} == {paths["CNOTICE1"], paths["CMIXED01"]}
    batch = settings_path.parent / "chat.jsonl"
    batch.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    assert call(settings_path, "enqueue", "--batch", str(batch)) == 0
    assert call(settings_path, "intake") == 0
    with closing(queue.open_db(hub)) as db:
        outcomes = {
            row["path"]: queue.get(db, row["source_id"], queue.file_version(hub.root / row["path"])) for row in rows
        }
    notice = outcomes[paths["CNOTICE1"]]
    mixed = outcomes[paths["CMIXED01"]]
    assert notice is not None and notice.state == "skipped" and notice.reason == queue.AUTOMATED_NOTICE
    assert mixed is not None and mixed.reason == "Model skip"
    assert all("I approved the release." in prompt for prompt in prompts(log))


def test_notice_stamp_alone_does_not_rewrite_an_existing_slack_thread(
    hub: Settings, settings_path: Path, slack_http: Callable
) -> None:
    config = config_at(settings_path.parent)
    stamp = "1767369600.000100"
    message = {"ts": stamp, "user": "U1", "text": "A person joined."}
    slack_http(lambda *_args, **_kwargs: {"messages": [message]})
    client = slack_fetch.slack_client("fixture")
    channel = "CNOTICE1"
    path = slack_fetch.mirror_relpath("ch", channel, stamp, datetime.fromtimestamp(float(stamp), UTC))
    with slack_fetch.fetch_context(config):
        assert slack_fetch.restamp_mirror(client, hub.root, "ch", channel, stamp, path, False).ok
        revision = git(hub.root, "rev-parse", "HEAD")
        message["subtype"] = "channel_join"
        outcome = slack_fetch.restamp_mirror(client, hub.root, "ch", channel, stamp, path, False)
        assert outcome.reason == slack_fetch.NOCHANGE
    assert git(hub.root, "rev-parse", "HEAD") == revision
    assert "automated_notice" not in read_header(hub.root / path)


def test_channel_capture_checks_the_author_of_bot_messages(
    hub: Settings, settings_path: Path, slack_http: Callable
) -> None:
    config = config_at(settings_path.parent)
    channel = "CNOTICE1"
    stamp = "1767369600.000100"
    human_stamp = "1767369610.000200"
    bot = {"ts": stamp, "user": "USLACKBOT", "text": "An automated reminder.", "bot_id": "B1", "subtype": "bot_message"}
    human = bot | {"ts": human_stamp, "user": "U1", "text": "I approved the release through the app."}
    slack_http(lambda *_args, **_kwargs: {"messages": [human, bot]})
    client = slack_fetch.slack_client("fixture")
    sent = datetime.fromtimestamp(float(stamp), UTC)
    with slack_fetch.fetch_context(config):
        result = slack_fetch.collect_channel(
            client, hub.root, config, "ch", channel, {}, sent + timedelta(minutes=1), False, persist_water=False
        )
    assert result.complete
    bot_path = slack_fetch.mirror_relpath("ch", channel, stamp, sent)
    human_path = slack_fetch.mirror_relpath("ch", channel, human_stamp, sent)
    assert read_header(hub.root / bot_path)["automated_notice"] is True
    assert "automated_notice" not in read_header(hub.root / human_path)


def test_a_thread_is_read_with_what_was_said_just_before_in_its_place(tmp_path: Path) -> None:
    def said(when: str, words: str) -> str:
        return f"**Ann (U1) \u2014 {when}**\n\n{words}\n\n---\n\n"

    stale = thread(tmp_path, "DPERSON01", "1767200000.000100", said("2025-12-31T16:53:20Z", "last week's plan"))
    first = thread(
        tmp_path,
        "DPERSON01",
        "1767369000.000100",
        said("2026-01-02T15:50:00Z", "can you send the draft")
        + said("2026-01-02T16:30:00Z · edited 2026-01-02T16:35:00Z", "sent it just now"),
    )
    thread(
        tmp_path,
        "DOTHER001",
        "1767369500.000100",
        said("2026-01-02T15:58:20Z", "another conversation"),
    )
    reply = thread(tmp_path, "DPERSON01", "1767369600.000100", said("2026-01-02T16:00:00Z", "yes, by Friday"))
    opening, _, answer = chat_rows(tmp_path, [stale, first, reply], {})
    check("said in this place" in opening["context"], False)
    check("can you send the draft" in answer["context"], True)
    for absent in (
        "sent it just now",
        "last week's plan",
        "another conversation",
        "yes, by Friday",
    ):
        check(absent in answer["context"], False)


pytestmark = pytest.mark.usefixtures("slack_runtime")


def test_staged_mirror_from_an_interrupted_write_can_land(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    git(vault, "init", "-qb", "main")
    git(
        vault,
        "-c",
        "user.name=Fixture",
        "-c",
        "user.email=fixture@example.test",
        "commit",
        "--allow-empty",
        "-qm",
        "Init",
    )
    git(vault, "config", "user.name", "Fixture")
    git(vault, "config", "user.email", "fixture@example.test")
    stamp = "1767369600.000100"
    rel = slack_fetch.mirror_relpath("ch", "CBEDS01", stamp, datetime.fromtimestamp(float(stamp), UTC))
    path = vault / rel
    path.parent.mkdir(parents=True)
    captured = slack_fetch.render_slack_frontmatter("CBEDS01", stamp, "U1", "1")
    path.write_text(captured)
    git(vault, "add", rel)
    check(slack_fetch.heal_kill_residue(vault, False), [rel])
    later = captured.replace("captured: 1", "captured: 2")
    check(slack_fetch.write_and_commit(vault, rel, later, "recover mirror", False).ok, True)
    check(git(vault, "status", "--porcelain"), "")
    check(path.read_text(), captured)


def test_dirty_mirror_is_excluded_from_offers_and_context(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from hubcore.settings import load
    from hubhost import slack_job

    config = config_at(tmp_path)
    settings_path = tmp_path / "hub.toml"
    settings = load(settings_path)
    vault = settings.root
    vault.mkdir()
    git(vault, "init", "-qb", "main")
    config.channels_cache.parent.mkdir()
    config.channels_cache.write_text(json.dumps([{"id": "CBEDS01", "name": "beds"}]))
    stamp1, stamp2 = "1767369600.000100", "1767369601.000100"
    first = thread(vault, "CBEDS01", stamp1, "**One (U1) — 2026-01-02T16:00:00Z**\n\nFixture earlier.")
    second = thread(vault, "CBEDS01", stamp2, "**One (U1) — 2026-01-02T16:00:01Z**\n\nFixture later.")
    mine = []
    for relative in (first, second):
        current = vault / relative
        target = vault / relative.replace("raw/chat", "raw/slack")
        target.parent.mkdir(parents=True, exist_ok=True)
        current.rename(target)
        mine.append(target)
    commit(vault, "2026-01-02T20:00:00Z")
    with mine[0].open("a") as stream:
        stream.write("\nUncommitted fixture.\n")

    offered = []

    def record(_binary, _settings, rows):
        offered.extend(rows)
        return ""

    monkeypatch.setattr(slack_job, "offer", record)
    check(slack_job.offer_chat(settings, config, settings_path, now=datetime(2026, 1, 3, 12, tzinfo=UTC)), "")
    check([row["path"] for row in offered], [str(mine[1].relative_to(vault))])
    check("Fixture earlier." in offered[0]["context"] or "Uncommitted fixture." in offered[0]["context"], False)
