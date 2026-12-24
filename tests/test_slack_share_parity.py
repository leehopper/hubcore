"""Replay literal capture and share output end to end."""

from __future__ import annotations

import json
import socket
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from io import BytesIO
from pathlib import Path
from typing import ClassVar
from urllib import request
from urllib.error import URLError

import pytest
from slack_artifact_fixtures import artifact_settings
from slack_fixtures import AGENT_DM, OWNER_ID, check, git

from hubcore import documents, retirement
from hubcore.settings import load
from hubhost import slack_artifact_fetch as artifacts
from hubhost.artifact_state import load_state
from hubhost.slack_artifact_common import REASON_FILTERED_PERSONAL, ledger_key
from hubhost.slack_artifact_settings import read_slack_artifact_settings
from hubhost.slack_inventory import KIND_FILE, KIND_URL, Occurrence, serialize_inventory
from hubhost.slack_job import load_channels
from hubhost.vault_commit import REFUSED, Committed, commit_files

CHANNEL = "CPIN123"
DM = "DPRIVATE"
SHARED_BYTES = b"Identical uploaded file bytes.\n"
CANVAS_BYTES = "# Fixture canvas\n\n- [ ] Review résumé\n"
NOW = datetime(2026, 10, 19, 12, tzinfo=UTC)
DISTINCT_EXTRACT = "raw/slack-artifacts/dm/.+?/occ01-note\\.extract\\.md"


class Response(BytesIO):
    headers: ClassVar[dict[str, str]] = {"Content-Type": "text/plain"}

    def geturl(self) -> str:
        return "https://files.slack.com/files/synthetic"


def write_mirror(vault: Path, cid: str, offset: int, *inventory: tuple[str, str]) -> tuple[str, list[Occurrence]]:
    sent = NOW - timedelta(seconds=offset)
    stamp = f"{sent.timestamp():.6f}"
    route = "dm" if cid.startswith("D") else "ch"
    path = f"raw/slack/{route}/{sent:%Y/%m/%d}/{cid.lower()}-{stamp}.md"
    records = [
        Occurrence(index, KIND_URL, stamp, url=value)
        if value.startswith("https:")
        else Occurrence(index, KIND_FILE, stamp, id=value, name=name)
        for index, (value, name) in enumerate(inventory, 1)
    ]
    target = vault / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        f"---\nslack_channel: {cid}\nslack_ts: '{stamp}'\nauthor: {OWNER_ID}\n"
        f"permalink: https://workspace.example.test/archives/{cid}/p{stamp.replace('.', '')}\n"
        + serialize_inventory(records)
        + f"---\n\n# Slack thread\n\n**Fixture ({OWNER_ID}) — {sent:%Y-%m-%dT%H:%M:%SZ}**\n\nFixture {offset}.\n"
    )
    return path, records


def replay(
    home: Path,
    patch: pytest.MonkeyPatch,
    slack_http: Callable,
    capsys: pytest.CaptureFixture[str],
) -> dict:
    settings_path = artifact_settings(home)
    with settings_path.open("a") as stream:
        stream.write(
            "\n[[reader.citation_rewrites]]\n"
            f"pattern = '{DISTINCT_EXTRACT}'\n"
            "replacement = 'raw/repaired/citation.md'\n"
            "\n[[reader.citation_rewrites]]\n"
            r"pattern = 'raw/slack-artifacts/(.+)/[^/]+'"
            "\n"
            r"replacement = 'raw/slack/\1.md'"
            "\n"
        )
    settings = load(settings_path)
    config = read_slack_artifact_settings(settings)
    vault = settings.root
    vault.mkdir()
    git(vault, "init", "-q", "-b", settings.branch)
    git(vault, "config", "user.name", "Fixture")
    git(vault, "config", "user.email", "fixture@example.test")
    git(vault, "commit", "-q", "--allow-empty", "-m", "seed")
    allowlist = home / "capture/channels.md"
    allowlist.parent.mkdir()
    allowlist.write_text(f"## pin\n{CHANNEL} # example\n## dm\n{DM}\n## personal-filter\nprivate phrase\n")
    config.slack.channels_cache.parent.mkdir()
    config.slack.channels_cache.write_text(
        json.dumps(
            [
                {"id": CHANNEL, "name": "example"},
                {"id": DM, "name": "fixture-private", "im": True},
            ]
        )
    )
    channels = load_channels(config.slack.channels_cache, config.slack.party_prefix)
    ch, entries = write_mirror(
        vault,
        CHANNEL,
        300,
        ("FUPLOAD", "note.txt"),
        ("FCANVAS", "Canvas"),
        ("https://unavailable.example.test/report", ""),
        ("FBLOCKED", "withheld.txt"),
    )
    private, private_entries = write_mirror(vault, DM, 200, ("FUPLOAD", "note.txt"), ("FFILTER", "filtered.txt"))
    agent, _ = write_mirror(vault, AGENT_DM, 100, ("FFILTER", "filtered.txt"))
    failure_key = ledger_key(ch, entries[2])

    patch.setenv("SLACK_USER_TOKEN", "fixture-secret")
    patch.setattr(socket, "getaddrinfo", lambda *_args, **_kwargs: [(0, 0, 0, "", ("1.1.1.1", 443))])
    web_requests = []

    class Unavailable:
        def open(self, req: request.Request, *, timeout: float) -> None:
            check(req.has_header("Authorization"), False)
            web_requests.append((req.full_url, timeout))
            raise URLError("fixture connection unavailable")

    patch.setattr(request, "build_opener", lambda *_args: Unavailable())

    def slack(api: str, **params: str) -> dict:
        if api == "canvases.getContent":
            check(params, {"canvas_id": "FCANVAS", "content_type": "markdown"})
            return {"content": CANVAS_BYTES}
        check(api, "files.info")
        file_id = params["file"]
        if file_id == "FCANVAS":
            return {"file": {"name": "Canvas", "filetype": "quip", "mimetype": artifacts.SLACK_CANVAS_MIME}}
        if file_id in {"FFILTER", "FBLOCKED"}:
            body = "private phrase" if file_id == "FFILTER" else "fixture scanner refusal"
            name = "filtered.txt" if file_id == "FFILTER" else "withheld.txt"
            return {"file": {"name": name, "mode": "snippet", "content": body}}
        check(file_id, "FUPLOAD")
        return {"file": {"name": "note.txt", "size": len(SHARED_BYTES), "url_private": Response().geturl()}}

    slack_http(slack, bearer="fixture-secret")

    def download(req: request.Request, *, timeout: float) -> Response:
        check(req.get_header("Authorization"), "Bearer fixture-secret")
        return Response(SHARED_BYTES)

    patch.setattr(request, "urlopen", download)

    def commit(*args, **kwargs) -> Committed:
        if any("withheld.txt" in rel for rel, _ in kwargs.get("originals", ())):
            return Committed(REFUSED, "fixture scanner refusal")
        return commit_files(*args, **kwargs)

    class Clock(datetime):
        current = NOW

        @classmethod
        def now(cls, tz=None) -> datetime:
            return cls.current.astimezone(tz)

    def capture(dry_run: bool) -> tuple[bool, list[dict], list[str]]:
        result = artifacts.capture_slack_shares(settings, config, channels, dry_run=dry_run)
        return result.failed, result.rows, result.notices

    patch.setattr(artifacts, "datetime", Clock)
    patch.setattr(artifacts, "commit_files", commit)
    capsys.readouterr()

    runs = []
    for day, dry_run in ((0, True), (0, False), (0, False), (0, False), (0, False), (1, False)):
        Clock.current = NOW + timedelta(days=day)
        failed, rows, notices = capture(dry_run)
        output = capsys.readouterr()
        runs.append((failed, rows, notices, output.err, load_state(config.ledger)))
        if dry_run:
            check(rows, [])
            check(config.ledger.exists(), False)
            check(config.lock.exists(), False)
            check((vault / "raw/slack-artifacts").exists(), False)
            check((vault / "originals").exists(), False)

    ledger = runs[-1][-1]["artifacts"]
    check([run[0] for run in runs], [False, False, False, True, False, False])
    check(ledger[failure_key]["attempts"], 4)
    check(len(web_requests), 5)
    check(ledger[ledger_key(private, private_entries[1])]["reason"], REASON_FILTERED_PERSONAL)
    check(ledger[ledger_key(ch, entries[3])]["reason"], "content_blocked")
    check((vault / ledger[ledger_key(ch, entries[1])]["object"]).read_bytes(), CANVAS_BYTES.encode())
    check([row["sensitive"] for row in rows], [False, False, True, False])
    uploads = [row for row in rows if row["title"] == "note.txt"]
    check([row["place"] for row in uploads], [ch, private])
    check(rows[-1]["place"], agent)
    check(len({row["token"] for row in uploads}), 2)
    check(len({row["sha"] for row in uploads}), 1)

    sources = "\n".join(f"- {row['extract']}" for row in rows)
    rewrites = retirement.citations(settings, f"---\nsources:\n{sources}\n---\n")
    check({cite.source for cite in rewrites}, {ch, agent, "raw/repaired/citation.md"})

    batch = [
        documents.Share(**{**row, "shared_at": datetime.fromisoformat(row["shared_at"]), "keys": tuple(row["keys"])})
        for row in rows
    ]
    landed = documents.offer(settings, batch)
    check([outcome.code for outcome in landed].count("refused"), 0)
    check(landed[rows.index(uploads[0])].uid, landed[rows.index(uploads[1])].uid)
    check([outcome.code for outcome in documents.offer(settings, batch)], ["known"] * len(batch))
    return {
        "runs": runs,
        "files": {
            path.relative_to(vault).as_posix(): path.read_bytes()
            for tree in ("raw/slack-artifacts", "originals/slack-artifacts")
            for path in (vault / tree).rglob("*")
            if path.is_file()
        },
        "citations": rewrites,
        "web_requests": web_requests,
    }


def test_slack_share_replay(tmp_path, monkeypatch, slack_http, capsys) -> None:
    replay(tmp_path / "core", monkeypatch, slack_http, capsys)
