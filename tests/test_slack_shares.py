from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
from slack_fixtures import check

from hubhost.slack_job import Channel
from hubhost.slack_shares import file_shares

SHA_A = "a" * 64
SHA_B = "b" * 64
CHANNEL = "C0PROJCT1"
DM = "D0FRIEND1"
CHANNELS = {
    CHANNEL: Channel("project-garden-saplings", "", "channel", "garden"),
    DM: Channel("friend", "", "direct"),
}
DOC_URL = "https://docs.google.com/document/d/AbCdEf123456/edit"
NOW = datetime.fromisoformat("2026-11-14T06:00:00-05:00")


def stamp(day: str, seconds: int = 0) -> str:
    return f"{datetime.fromisoformat(day + 'T10:00:00').astimezone().timestamp() + seconds:.6f}"


def thread(vault: Path, kind: str, cid: str, ts: str, said: list[tuple[str, str, str]]) -> str:
    """A thread file as capture writes it: header, then each message's head and text."""
    day = datetime.fromtimestamp(float(ts)).astimezone()
    relative = f"raw/slack/{kind}/{day:%Y/%m/%d}/{cid.lower()}-{ts}.md"
    header = f"---\nslack_channel: {cid}\nslack_ts: '{ts}'\nauthor: {said[0][0]}\n---\n"
    blocks = [
        f"**Someone ({author}) \u2014 {datetime.fromtimestamp(float(at), UTC):%Y-%m-%dT%H:%M:%SZ}**\n\n{words}\n"
        for author, at, words in said
    ]
    (vault / relative).parent.mkdir(parents=True, exist_ok=True)
    (vault / relative).write_text(header + "\n# Slack thread\n\n" + "\n---\n\n".join(blocks))
    return relative


def extract(vault: Path, mirror: str, stem: str, **fields: object) -> str:
    kind = "dm" if "/dm/" in mirror else "ch"
    folder = Path(mirror).parent.relative_to(f"raw/slack/{kind}")
    relative = f"raw/slack-artifacts/{kind}/{folder}/{Path(mirror).stem}/{stem}.extract.md"
    header = {
        "type": "slack-artifact",
        "occ_kind": "slack_file",
        "source_id": "F0FILE",
        "name": f"{stem}.pdf",
        "thread_mirror": mirror,
        "content_sha": SHA_A,
        "extractor": "pdf-pypdf/1",
        "captured": "2026-10-01T15:00:00Z",
        "mimetype": "application/pdf",
        "object": f"{Path(relative).parent}/{stem}.pdf",
        **fields,
    }
    text = "---\n" + "".join(f"{key}: {json.dumps(value)}\n" for key, value in header.items()) + "---\nBody.\n"
    (vault / relative).parent.mkdir(parents=True, exist_ok=True)
    (vault / relative).write_text(text)
    return relative


@pytest.fixture
def vault(tmp_path: Path) -> Path:
    root = tmp_path / "vault"
    first, repost, dm = stamp("2026-10-01"), stamp("2026-10-02"), stamp("2026-10-03")
    mirror = thread(root, "ch", CHANNEL, first, [("U1", first, "Here is the plan."), ("U2", repost, "Again.")])
    dm_mirror = thread(root, "dm", DM, dm, [("U3", dm, "Private draft.")])
    common = {"slack_channel": CHANNEL}
    extract(root, mirror, "occ01-plan", msg_ts=first, **common)
    extract(root, mirror, "occ02-plan", msg_ts=repost, source_id="F0FILE2", **common)
    extract(
        root,
        mirror,
        "occ03-doc",
        msg_ts=first,
        occ_kind="url",
        source_id=DOC_URL,
        content_sha=SHA_B,
        extractor="text-passthrough/1",
        name="Plan doc",
        **common,
    )
    extract(
        root,
        mirror,
        "occ04-page",
        msg_ts=first,
        occ_kind="url",
        source_id="https://example.com/a",
        extractor="html-markdownify/2",
        **common,
    )
    extract(
        root,
        mirror,
        "occ05-shot",
        msg_ts=first,
        extractor="image-model/1",
        mimetype="image/png",
        **common,
    )
    extract(root, mirror, "occ06-long", msg_ts=first, content_sha="c" * 64, part=1, **common)
    extract(root, mirror, "occ06-long.part-0002", msg_ts=first, content_sha="c" * 64, part=2, **common)
    extract(root, dm_mirror, "occ01-draft", msg_ts=dm, slack_channel=DM, content_sha="d" * 64)
    return root


def test_rows_offer_each_authored_share_once_in_share_order(vault: Path) -> None:
    rows = file_shares(vault, CHANNELS, UTC, frozenset())
    check(
        [Path(row["extract"]).name for row in rows],
        [
            "occ01-plan.extract.md",
            "occ03-doc.extract.md",
            "occ06-long.extract.md",
            "occ02-plan.extract.md",
            "occ01-draft.extract.md",
        ],
    )
    upload, cloud, _long, repost, private = rows
    check(
        (upload["by"], upload["words"], upload["keys"]),
        ("U1", "Here is the plan.", [f"slack:{CHANNEL}=garden"]),
    )
    check((upload["upstream"], cloud["upstream"]), ("", "gdoc:AbCdEf123456"))
    # A repost of the same bytes is its own share, carrying its own message.
    check((repost["sha"], repost["by"], repost["words"]), (upload["sha"], "U2", "Again."))
    check(len({row["token"] for row in rows}), len(rows))
    check(upload["token"].endswith(SHA_A[:12]), True)
    check([row["sensitive"] for row in rows], [False, False, False, False, True])
    check(private["keys"], [])


def test_one_message_captured_in_two_threads_is_two_shares(vault: Path) -> None:
    first = stamp("2026-10-01")
    other = thread(vault, "ch", CHANNEL, stamp("2026-10-01", -60), [("U1", first, "Here is the plan.")])
    extract(vault, other, "occ01-plan", msg_ts=first, slack_channel=CHANNEL)
    rows = [r for r in file_shares(vault, CHANNELS, UTC, frozenset()) if r["sha"] == SHA_A]
    check(len({(row["place"], row["token"]) for row in rows}), 3)
    check(len({row["token"] for row in rows}), 3)


def test_a_head_shaped_line_inside_a_message_does_not_change_the_sharer(vault: Path) -> None:
    sent, reply = stamp("2026-10-05"), f"{float(stamp('2026-10-05', 30)) + 0.9:.6f}"
    # The pasted head is a second later, nearer the share's own time than the real message's head.
    nearer = datetime.fromtimestamp(float(reply) + 1, UTC)
    pasted = f"Look at this:\n\n**Someone (U9) \u2014 {nearer:%Y-%m-%dT%H:%M:%SZ}**\nForged."
    mirror = thread(vault, "ch", CHANNEL, sent, [("U1", sent, "Kickoff."), ("U2", reply, pasted)])
    extract(vault, mirror, "occ01-sheet", msg_ts=reply, slack_channel=CHANNEL, content_sha="e" * 64)
    row = next(r for r in file_shares(vault, CHANNELS, UTC, frozenset()) if r["sha"] == "e" * 64)
    check((row["by"], row["words"].startswith("Look at this:")), ("U2", True))


def test_a_share_with_no_message_at_its_own_time_gets_no_neighbour_s_words(vault: Path) -> None:
    sent = stamp("2026-10-06")
    mirror = thread(vault, "ch", CHANNEL, sent, [("U1", sent, "Kickoff.")])
    extract(
        vault,
        mirror,
        "occ01-late",
        msg_ts=stamp("2026-10-06", 1),
        slack_channel=CHANNEL,
        content_sha="f" * 64,
    )
    row = next(r for r in file_shares(vault, CHANNELS, UTC, frozenset()) if r["sha"] == "f" * 64)
    check((row["by"], row["words"]), ("unknown", ""))


def test_a_share_links_to_its_message_built_from_the_thread_header(vault: Path) -> None:
    base = "https://example.slack.com/archives/" + CHANNEL
    thread_file = next((vault / "raw/slack/ch").rglob("*.md"))
    parent = thread_file.stem.split("-", 1)[1]
    text = thread_file.read_text()
    thread_file.write_text(text.replace("author:", f"permalink: {base}/p{parent.replace('.', '')}\nauthor:", 1))
    upload, cloud, _long, repost, private = file_shares(vault, CHANNELS, UTC, frozenset())
    check(upload["link"], f"{base}/p{parent.replace('.', '')}")
    reply = repost["token"].split("-")[1]
    check(
        repost["link"],
        f"{base}/p{reply.replace('.', '')}?thread_ts={parent}&cid={CHANNEL}",
    )
    check((upload["address"], cloud["address"], private["link"]), ("", DOC_URL, ""))
