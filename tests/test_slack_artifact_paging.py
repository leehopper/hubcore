from __future__ import annotations

import hashlib
import io
import json
import os
import shlex
import sqlite3
from collections.abc import Callable
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import ClassVar
from unittest.mock import Mock
from urllib.parse import parse_qs, unquote, urlsplit

import pytest
from openpyxl import Workbook
from slack_artifact_fixtures import artifact_settings, config_at
from slack_fixtures import check, git
from test_slack_artifact_images import args, inventory, occurrence
from test_slack_artifact_images import lane as lane  # Pytest discovers imported fixtures.

from hubcore import queue, reader
from hubcore.settings import Settings, load
from hubhost import extractor as sax
from hubhost import html_markdown
from hubhost import slack_artifact_common as sac
from hubhost import slack_artifact_fetch as artifacts
from hubhost.artifact_state import (
    STATE_EXTRACTED,
    STATE_PENDING,
    STATE_PERMANENT,
    load_state,
    record_artifact,
    save_state,
)
from hubhost.cloud_urls import SURFACE_DRIVE_FILE, SURFACE_DRIVE_SHEET
from hubhost.drive import SLIDES
from hubhost.google import GoogleHTTPError
from hubhost.page_limit import READ_LIMIT_CHARS, READ_LIMIT_ESCAPED_CHARS
from hubhost.page_window import escaped_chars
from hubhost.slack_inventory import KIND_FILE, KIND_URL, Occurrence, mirror_frontmatter
from hubhost.vault_commit import Committed

FETCH_OCCURRENCE = artifacts.fetch_occurrence


def slide_share(source: str, slack_http: Callable) -> Occurrence:
    url = "https://docs.google.com/presentation/d/drive123/edit"
    if source == "external-file":
        slack_http(
            Mock(
                return_value={
                    "file": {
                        "mode": "external",
                        "url_private": "https://files.slack.com/file",
                        "external_url": url,
                    }
                }
            ),
            bearer="fixture",
        )
        return replace(occurrence(1), name="Diagram", mode="external", mimetype=SLIDES)
    if source == "drive-link":
        url = "https://drive.google.com/file/d/drive123/view"
    return Occurrence(1, KIND_URL, occurrence(1).msg_ts, url=url)


@pytest.mark.parametrize("source", ["slides-link", "external-file", "drive-link"])
def test_new_slack_slides_stay_due_quietly_until_a_visual_export_is_available(
    source: str,
    lane: artifacts.Ctx,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    slack_http: Callable,
) -> None:
    from pptx import Presentation

    initialize_vault(lane.vault)
    (lane.vault.parent / "home" / "capture/channels.md").write_text("## pin\nC123\n")
    (item,) = inventory(lane, [slide_share(source, slack_http)])
    ledger = lane.config.ledger
    monkeypatch.setattr(artifacts, "fetch_occurrence", FETCH_OCCURRENCE)
    monkeypatch.setattr(artifacts, "google_session", lambda _account: "fixture")
    monkeypatch.setattr(artifacts, "get_bytes", lambda *_args: json.dumps({"name": "Diagram", "mimeType": SLIDES}))
    available = False

    def export(url: str, _session: object, target: Path, _timeout: int) -> Path:
        mime = parse_qs(urlsplit(url).query)["mimeType"][0]
        if mime == "text/plain":
            target.write_bytes(b"Plain slide text")
        elif available and mime == "application/pdf":
            target.write_bytes(b"")
        elif available:
            deck = Presentation()
            title = deck.slides.add_slide(deck.slide_layouts[0]).shapes.title
            assert title is not None
            title.text = "Diagram"
            deck.save(str(target))
        else:
            raise GoogleHTTPError(410, url, "")
        return target

    monkeypatch.setattr(artifacts, "get_download", export)
    check(artifacts.run(lane, args()), 0)
    check(capsys.readouterr().out, "")
    failure = load_state(ledger)["artifacts"][item.key]
    check((failure["state"], failure["reason"]), (STATE_PENDING, sac.REASON_SLIDES_EXPORT))
    check(failure.get("object"), None)
    check(artifacts.run(lane, args()), 0)
    check(capsys.readouterr().out, "")

    available = True
    check(artifacts.run(lane, args()), 0)
    refreshed = load_state(ledger)["artifacts"][item.key]
    check(refreshed["state"], STATE_EXTRACTED)
    check((lane.vault / refreshed["object"]).suffix, ".pptx")
    check("Diagram" in (lane.vault / refreshed["extract"]).read_text(), True)


def test_old_slack_slides_keep_their_saved_text(
    lane: artifacts.Ctx, monkeypatch: pytest.MonkeyPatch, slack_http: Callable
) -> None:
    initialize_vault(lane.vault)
    (item,) = inventory(lane, [slide_share("slides-link", slack_http)])
    text = b"Plain slide text"
    saved = artifacts.land(item, artifacts.Fetched(data=text, name="Diagram.txt"), lane)
    ledger = lane.config.ledger
    if saved is None:
        pytest.fail("the slide should have a capture outcome")
    prior = record_artifact(ledger, item.key, saved, "2026-10-15T12:00:00Z")
    fetch = Mock()
    monkeypatch.setattr(artifacts, "fetch_occurrence", fetch)
    check(artifacts.run(lane, args()), 0)
    fetch.assert_not_called()
    check(load_state(ledger)["artifacts"][item.key], prior)
    check((lane.vault / prior["object"]).read_bytes(), text)


def test_sheet_repair_exports_all_tabs_and_rows_and_keeps_the_old_extract(
    lane: artifacts.Ctx, monkeypatch: pytest.MonkeyPatch
) -> None:
    initialize_vault(lane.vault)
    (item,) = inventory(
        lane,
        [
            replace(
                occurrence(1),
                kind=KIND_URL,
                url="https://docs.google.com/spreadsheets/d/drive123/edit",
            )
        ],
    )
    old = lane.vault / sac.artifact_dir(item.mirror) / "occ01-plan.extract.md"
    old.parent.mkdir(parents=True)
    old.write_text(
        sac.render_extract(
            {
                "type": sac.EXTRACT_TYPE,
                "slack_channel": "C123",
                "slack_ts": "1792101600.000001",
                "msg_ts": item.occ.msg_ts,
                "occ_kind": item.occ.kind,
                "source_id": item.occ.source_id,
                "name": "Plan",
                "thread_mirror": item.mirror,
                "content_sha": "a" * 64,
                "extractor": "csv-markdown/1",
                "captured": "2026-10-15T12:00:00Z",
                "filetype": "csv",
                "partial": "first worksheet only",
                "truncated": True,
            },
            "stale first-tab fact",
        )
    )
    before = old.read_bytes()
    book = Workbook()
    first = book.active
    assert first is not None
    first.title = "First"
    for sheet in (first, book.create_sheet("Second")):
        for i in range(350):
            sheet.append([f"{sheet.title}-row-{i}"])

    def export(url: str, _session: object, target: Path, _timeout: int) -> Path:
        check("spreadsheetml.sheet" in unquote(url), True)
        book.save(target)
        return target

    monkeypatch.setattr(artifacts, "google_session", lambda _account: "fixture")
    monkeypatch.setattr(
        artifacts,
        "get_bytes",
        lambda *_a, **_k: b'{"name":"Plan","mimeType":"application/vnd.google-apps.spreadsheet"}',
    )
    monkeypatch.setattr(artifacts, "get_download", export)

    fetched = artifacts.fetch_drive(SURFACE_DRIVE_SHEET, "drive123", item.occ, lane)
    repaired = artifacts.land(item, fetched, lane)
    assert repaired is not None and repaired.extract_rel is not None
    repaired_text = (lane.vault / repaired.extract_rel).read_text()
    for evidence in ("First-row-349", "Second-row-349"):
        check(evidence in repaired_text, True)
    check("stale first-tab fact" in repaired_text, False)
    check(old.read_bytes(), before)


def test_long_extract_parts_split_without_collapsing(lane: artifacts.Ctx, monkeypatch: pytest.MonkeyPatch) -> None:
    item = inventory(
        lane,
        [Occurrence(occ=1, kind=KIND_FILE, id="F12345", msg_ts="1792191600.000001", name="notes.txt")],
    )[0]
    body = ('Data with "quotes" and \\slashes\n' * 9000) + "FINAL CONTENT"
    writes = []

    def commit(_vault: Path, batch: list[tuple[str, bytes]], _message: str) -> Committed:
        writes.extend(batch)
        for rel, data in batch:
            path = lane.vault / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        return Committed()

    monkeypatch.setattr(artifacts, "commit_occurrence", commit)
    result = artifacts.land(item, artifacts.Fetched(data=body.encode(), name="notes.txt"), lane)
    assert result is not None
    check(result.reason, None)
    pages = [(rel, blob.decode()) for rel, blob in writes if rel.endswith(".extract.md")]
    check(
        all(len(text) <= READ_LIMIT_CHARS and escaped_chars(text) <= READ_LIMIT_ESCAPED_CHARS for _, text in pages),
        True,
    )
    rebuilt = "".join(text.split("---\n\n", 1)[1] for _, text in pages)
    check(rebuilt, body)


def test_render_without_dynamic_evidence_preserves_static_text(
    lane: artifacts.Ctx, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    initialize_vault(lane.vault)
    (lane.vault.parent / "home" / "capture/channels.md").write_text("## pin\nC123\n")
    upload, web = inventory(
        lane,
        [
            replace(occurrence(1), name="chart.html"),
            Occurrence(2, KIND_URL, occurrence(2).msg_ts, url="https://example.org/chart"),
        ],
    )
    data = b"<h1>Chart</h1><script>draw()</script>"
    fetched = artifacts.Fetched(data=data, name="chart.html")
    monkeypatch.setattr(artifacts, "fetch_occurrence", lambda *_args: fetched)
    monkeypatch.setattr(html_markdown, "render", lambda _data, **_kwargs: b"")
    check(artifacts.run(lane, args()), 0)
    check(capsys.readouterr().out, "")
    rows = load_state(lane.config.ledger)["artifacts"]
    deck = rows[upload.key]
    check((deck["state"], deck["reason"]), (STATE_PERMANENT, sax.REASON_HTML_DYNAMIC))
    check((lane.vault / deck["object"]).read_bytes(), data)
    check("# Chart" in (lane.vault / deck["extract"]).read_text(), True)
    page = rows[web.key]
    check((page["state"], page.get("object")), (STATE_EXTRACTED, None))
    check("Static text kept" in (lane.vault / page["extract"]).read_text(), True)
    check(artifacts.run(lane, args()), 0)
    check(capsys.readouterr().out, "")


@pytest.mark.parametrize("legacy", [None, sax.REASON_MISSING_DEP, sax.REASON_HTML_DYNAMIC])
def test_scripted_html_keeps_static_text_and_retries_incomplete_render(
    lane: artifacts.Ctx, monkeypatch: pytest.MonkeyPatch, legacy: str | None
) -> None:
    initialize_vault(lane.vault)
    (item,) = inventory(lane, [replace(occurrence(1), name="chart.html")])
    data = b"<h1>Chart</h1><script>draw()</script>"
    fetched = artifacts.Fetched(data=data, name="chart.html")
    monkeypatch.setattr(artifacts, "fetch_occurrence", lambda *_args: fetched)
    monkeypatch.setattr(html_markdown, "render", lambda _data, **_kwargs: None)
    artifacts.run(lane, args())
    ledger = lane.config.ledger
    first = load_state(ledger)["artifacts"][item.key]
    check(first["state"], STATE_PENDING)
    check(first["reason"], sax.REASON_HTML_RENDERER)
    check((lane.vault / first["object"]).read_bytes(), data)
    partial = (lane.vault / first["extract"]).read_text()
    check("HTML rendering incomplete" in partial and "# Chart" in partial, True)
    monkeypatch.setattr(artifacts, "fetch_occurrence", lambda *_args: pytest.fail("fetched again"))
    scheduled = args()
    scheduled.cron = True
    check(artifacts.run(lane, scheduled), 0)
    check(load_state(ledger)["artifacts"][item.key], first)
    replay = ["--saved-html-only"]
    if legacy:
        first["reason"] = legacy
        if legacy == sax.REASON_HTML_DYNAMIC:
            first["state"] = STATE_PERMANENT
            ids = lane.vault.parent / "home" / "replay.txt"
            ids.write_text(item.key + "\n")
            replay += ["--pilot-ids", str(ids)]
        save_state(ledger, {"artifacts": {item.key: first}})
    _, unsaved = inventory(lane, [item.occ, replace(occurrence(2), name="new.html")])
    monkeypatch.setattr(html_markdown, "render", lambda _data, **_kwargs: b"<h1>Chart</h1><p>Final label</p>")
    check(artifacts.main(replay), 0)
    rows = load_state(ledger)["artifacts"]
    check(unsaved.key in rows, False)
    second = rows[item.key]
    check(
        (second["state"], second["object"], second["extract"]),
        (STATE_EXTRACTED, first["object"], first["extract"]),
    )
    check("Final label" in (lane.vault / second["extract"]).read_text(), True)


def test_reset_respects_reason_diagnostic_and_dry_run(lane: artifacts.Ctx) -> None:
    ledger = lane.config.ledger
    permanent = {"state": STATE_PERMANENT}
    abandoned = {**permanent, "reason": sac.REASON_ABANDONED_AUTO, "cohort": "same"}
    blocked = {**permanent, "reason": sac.REASON_CONTENT_BLOCKED}
    rows = {
        "login": {**abandoned, "last_error": "Slack login page"},
        "other": {**abandoned, "last_error": "File unavailable"},
        "ruling": {**abandoned, "reason": sac.REASON_ABANDONED, "last_error": "Slack login page"},
        "undocumented": blocked,
        "documented": {**blocked, "last_error": "gitleaks flagged content: fixture-rule"},
    }
    save_state(ledger, {"artifacts": rows})
    command = ["--reset-permanent=abandoned_auto", "--diagnostic=Slack login page"]
    check(artifacts.main([*command, "--dry-run"]), 0)
    check(load_state(ledger)["artifacts"], rows)
    check(artifacts.main(command), 0)
    del rows["login"]
    check(load_state(ledger)["artifacts"], rows)
    check(artifacts.main(["--reset-permanent=content_blocked", "--diagnostic="]), 0)
    del rows["undocumented"]
    check(load_state(ledger)["artifacts"], rows)


def test_scripted_html_uses_the_renderer_environment_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    renderer = tmp_path / "environment/bin/python"
    renderer.parent.mkdir(parents=True)
    renderer.write_text(f'#!/bin/sh\n[ "$0" = {shlex.quote(str(renderer))} ] || exit 1\ncat\n')
    renderer.chmod(0o700)
    (tmp_path / "html-python").symlink_to(renderer)
    settings = artifact_settings(tmp_path)
    with settings.open("a") as stream:
        stream.write(f'\n[extract]\nrenderer_python = "{tmp_path / "html-python"}"\nbrowsers = "{tmp_path}"\n')
    result = sax.extract(b"<h1>Chart</h1><script>draw()</script>", name="chart.html", tools=config_at(tmp_path).tools)
    check(result.ok, True)
    check("Chart" in result.text, True)


def test_large_download_keeps_original_out_of_git(lane: artifacts.Ctx, monkeypatch: pytest.MonkeyPatch) -> None:
    initialize_vault(lane.vault)
    (item,) = inventory(
        lane,
        [
            Occurrence(
                occ=1,
                kind=KIND_FILE,
                id="F12345",
                msg_ts="1792191600.000001",
                name="large.html",
            )
        ],
    )
    payload = b"<!--" + b"x" * (8 * 1024 * 1024) + b"--><p>FINAL LARGE FILE CONTENT</p>"
    staged = artifacts.read_download(io.BytesIO(payload))
    assert isinstance(staged, Path)
    monkeypatch.setattr(
        artifacts,
        "fetch_occurrence",
        lambda *_args: artifacts.Fetched(data=staged, name="large.html"),
    )
    result = artifacts.process_one(item, lane)
    assert result is not None
    check(result.reason, None)
    assert result.object_rel is not None and result.extract_rel is not None
    check((lane.vault / result.object_rel).read_bytes(), payload)
    check(git(lane.vault, "check-ignore", "--", result.object_rel).strip(), result.object_rel)
    check(git(lane.vault, "ls-files", "--", result.object_rel), "")
    extract = lane.vault / result.extract_rel
    check(mirror_frontmatter(extract.read_text())["object"], result.object_rel)
    check("FINAL LARGE FILE CONTENT" in extract.read_text(), True)
    check(staged.exists(), False)


def initialize_vault(vault: Path) -> None:
    git(vault, "init", "-q", "-b", "main")
    git(vault, "config", "user.name", "Fixture")
    git(vault, "config", "user.email", "fixture@example.test")
    git(vault, "commit", "-q", "--allow-empty", "-m", "seed")


def test_new_images_ignore_both_quotas_and_old_refusals_stay_refused(
    lane: artifacts.Ctx, monkeypatch: pytest.MonkeyPatch
) -> None:
    items = inventory(lane, [occurrence(1), occurrence(2)])
    ledger_p = lane.config.ledger
    old = {"state": STATE_PERMANENT, "reason": sax.REASON_UNSUPPORTED_OCR, "attempts": 1}
    save_state(
        ledger_p,
        {
            "artifact_image_calls": {
                "day": datetime.now().astimezone().date().isoformat(),
                "calls": 120,
            },
            "artifacts": {items[0].key: old},
        },
    )
    lane.image_calls = 40
    monkeypatch.setattr(artifacts, "commit_occurrence", lambda *_args: Committed())
    check(artifacts.run(lane, args()), 0)
    ledger = load_state(ledger_p)
    check(ledger["artifacts"][items[0].key], old)
    check(ledger["artifacts"][items[1].key]["state"], STATE_EXTRACTED)


@pytest.mark.parametrize("surviving", [True, False])
def test_legacy_originals_are_recovered_from_the_share(
    lane: artifacts.Ctx,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    surviving: bool,
) -> None:
    initialize_vault(lane.vault)
    (item,) = inventory(lane, [replace(occurrence(1), name="plan.txt")])
    old, extract = sac.occurrence_paths(item.mirror, item.occ, "txt")
    data = b"Prior plan from this occurrence.\n"
    sha = hashlib.sha256(data).hexdigest()
    original = lane.vault / old
    original.parent.mkdir(parents=True)
    if surviving:
        original.write_bytes(data)
        monkeypatch.delenv("SLACK_USER_TOKEN")
    before = sac.render_extract(
        {
            "type": sac.EXTRACT_TYPE,
            "slack_channel": "C123",
            "slack_ts": "1792101600.000001",
            "msg_ts": item.occ.msg_ts,
            "occ_kind": item.occ.kind,
            "source_id": item.occ.source_id,
            "name": item.occ.name,
            "thread_mirror": item.mirror,
            "content_sha": sha,
            "extractor": "text-passthrough/1",
            "captured": "2026-10-15T12:00:00Z",
            "object": old,
        },
        data.decode(),
    )
    (lane.vault / extract).write_text(before)
    ledger = lane.config.ledger
    save_state(ledger, {"artifacts": {item.key: {"state": STATE_EXTRACTED}}})
    updated = b"New revision of the same plan.\n"

    def fetch(occ: Occurrence, _context: object) -> object:
        if surviving:
            pytest.fail("Recovery should use the exact captured bytes")
        check(occ.source_id, item.occ.source_id)
        return artifacts.Fetched(data=updated, name=occ.name or "")

    monkeypatch.setattr(artifacts, "fetch_occurrence", fetch)
    check(artifacts.run(lane, args()), 0)
    if surviving:
        check(capsys.readouterr().out, "")
    row = load_state(ledger)["artifacts"][item.key]
    check((lane.vault / row["object"]).read_bytes(), data if surviving else updated)
    check(row["content_sha"], hashlib.sha256(data if surviving else updated).hexdigest())
    if surviving:
        check(row["extract"], extract)
        check((lane.vault / extract).read_text().endswith(data.decode()), True)
    else:
        check(row["extract"] != extract, True)
        check((lane.vault / extract).read_text(), before)


class PublicPage(io.BytesIO):
    """A web server's 200 response, as urllib hands it over."""

    headers: ClassVar[dict[str, str]] = {"Content-Type": "text/plain"}


def fetch_link(monkeypatch: pytest.MonkeyPatch, page: io.BytesIO) -> artifacts.Fetched:
    opener = SimpleNamespace(open=lambda _request, timeout: page)
    monkeypatch.setattr(artifacts.urllib.request, "build_opener", lambda *_handlers: opener)
    monkeypatch.setattr(artifacts, "guard_public_url", lambda _url: None)
    return artifacts.fetch_public("https://files.example/notes.txt")


def test_a_public_link_that_sends_too_much_is_refused_for_good_and_leaves_no_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(artifacts.tempfile, "tempdir", str(tmp_path))
    monkeypatch.setattr(artifacts, "INLINE_OBJECT_BYTES", 10)
    monkeypatch.setattr(artifacts, "PUBLIC_MAX_TEXT_BYTES", 2 * 1024 * 1024)
    got = fetch_link(monkeypatch, PublicPage(b"x" * (3 * 1024 * 1024)))
    check((got.reason, got.data), (sac.REASON_OVERSIZE, None))
    check(sac.reason_class(got.reason or ""), sac.CLASS_PERMANENT)
    check(list(tmp_path.iterdir()), [])
    item = artifacts.WorkItem("", {}, Occurrence(occ=1, kind=KIND_FILE, id="F1", msg_ts="1.0", name="notes.txt"), "k")
    check(artifacts.reextract_due(None, item, {"reason": got.reason, "last_error": got.detail}), False)


def test_a_public_link_that_trickles_stops_at_the_time_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = iter(range(0, 100_000, 50))
    monkeypatch.setattr(artifacts, "_MONOTONIC", lambda: next(clock))

    class Trickle(PublicPage):
        def read1(self, size: int | None = -1, /) -> bytes:
            return b"x"

    got = fetch_link(monkeypatch, Trickle())
    check((got.reason, got.data), (sac.REASON_NETWORK, None))


def test_capture_retries_repairable_refusals_and_leaves_parked_items_alone(
    lane: artifacts.Ctx, monkeypatch: pytest.MonkeyPatch
) -> None:
    cases = {
        "large.txt": (sac.REASON_OVERSIZE, "", True),
        "large.png": (sac.REASON_OVERSIZE, "", False),
        "other-team.txt": (sac.REASON_CROSS_TEAM, "", True),
        "scan.pdf": (sax.REASON_UNSUPPORTED_OCR, "pdf carries no text layer", True),
        "chart.png": (sax.REASON_UNSUPPORTED_OCR, "image must be read visually", False),
        "parked.pdf": (sac.REASON_ABANDONED, "", False),
        "blocked.txt": (
            sac.REASON_CONTENT_BLOCKED,
            "gitleaks flagged content: fixture-rule",
            False,
        ),
    }
    items = inventory(lane, [replace(occurrence(i), name=name) for i, name in enumerate(cases, 1)])
    rows = {
        item.key: {"state": STATE_PERMANENT, "reason": reason, "last_error": error}
        for item in items
        for reason, error, _retry in (cases[item.occ.name],)
    }
    ledger = lane.config.ledger
    save_state(ledger, {"artifacts": rows})

    monkeypatch.setattr(artifacts, "process_one", lambda *_args: sac.Outcome(object_rel="originals/fixture.txt"))
    check(artifacts.run(lane, args()), 0)
    after = load_state(ledger)["artifacts"]
    for item in items:
        if cases[item.occ.name][2]:
            check(after[item.key]["state"], STATE_EXTRACTED)
        else:
            check(after[item.key], rows[item.key])
    monkeypatch.setattr(
        artifacts,
        "process_one",
        lambda *_args: pytest.fail("Retried settled artifact"),
    )
    check(artifacts.run(lane, args()), 0)


@pytest.mark.parametrize("surface", ["slack", "drive"])
def test_unsupported_video_is_refused_before_downloading(
    lane: artifacts.Ctx, monkeypatch: pytest.MonkeyPatch, surface: str, slack_http: Callable
) -> None:
    lane.token = "fixture"  # synthetic marker; network calls are mocked
    info = {
        "name": "recording.mp4",
        "mimetype": "video/mp4",
        "mimeType": "video/mp4",
        "url_private_download": "https://files.slack.com/file",
        "size": 1_000_000_000,
    }
    monkeypatch.setattr(artifacts, "google_session", lambda _account: "fixture")
    monkeypatch.setattr(artifacts, "get_bytes", lambda *_a, **_kw: json.dumps(info).encode())
    slack_http(lambda *_a, **_kw: {"file": info})
    monkeypatch.setattr(
        artifacts.urllib.request,
        "urlopen",
        lambda *_a, **_kw: pytest.fail("Unsupported video must not be downloaded"),
    )
    monkeypatch.setattr(
        artifacts,
        "get_download",
        lambda *_a, **_kw: pytest.fail("Unsupported video must not be downloaded"),
    )
    occ = Occurrence(occ=1, kind=KIND_FILE, id="F12345", msg_ts="1792191600.000001")
    result = (
        artifacts.fetch_slack_file(occ, lane)
        if surface == "slack"
        else artifacts.fetch_drive(SURFACE_DRIVE_FILE, "drive123", occ, lane)
    )
    check(result.reason, sax.REASON_UNSUPPORTED_FORMAT)


def test_refetched_page_keeps_the_earlier_bytes_and_extract(lane: artifacts.Ctx) -> None:
    initialize_vault(lane.vault)
    (item,) = inventory(
        lane,
        [
            Occurrence(
                occ=1,
                kind=KIND_URL,
                msg_ts="1792191600.000001",
                url="https://example.test/plan.txt",
            )
        ],
    )
    first, edit = (b"Original plan.\n", b"Updated plan.\n")
    earlier = artifacts.land(item, artifacts.Fetched(data=first, name="plan.txt"), lane)
    assert earlier is not None and earlier.extract_rel is not None
    check(earlier.reason, None)
    previous_extract = (lane.vault / earlier.extract_rel).read_bytes()

    updated = artifacts.land(item, artifacts.Fetched(data=edit, name="plan.txt"), lane)
    assert updated is not None and updated.extract_rel is not None
    check(updated.reason, None)
    check(earlier.object_rel, None)
    check((lane.vault / earlier.extract_rel).read_bytes(), previous_extract)
    check(updated.object_rel, None)
    check("Updated plan." in (lane.vault / updated.extract_rel).read_text(), True)
    check(
        set(git(lane.vault, "diff-tree", "--no-commit-id", "--name-only", "-r", "HEAD").splitlines()),
        {updated.extract_rel},
    )


@pytest.fixture
def artifact_reader_settings(lane: artifacts.Ctx) -> Settings:
    settings = load(Path(os.environ["HUB_SETTINGS"]))
    return replace(settings, layout=replace(settings.layout, sources="raw"))


def test_legacy_html_recapture_preserves_the_cited_version_and_queues_a_reread(
    lane: artifacts.Ctx, monkeypatch: pytest.MonkeyPatch, artifact_reader_settings: Settings
) -> None:
    initialize_vault(lane.vault)
    (item,) = inventory(lane, [Occurrence(1, KIND_URL, occurrence(1).msg_ts, url="https://example.test/plan")])
    fetched = artifacts.Fetched(data=b"<h1>Plan</h1><script>draw()</script>", name="plan.html")
    with monkeypatch.context() as legacy:
        legacy.setattr(
            artifacts,
            "_extract_occurrence",
            lambda *_: sax.ExtractResult(ok=True, text="Old label", extractor="html-markdownify/2"),
        )
        old = artifacts.land(item, fetched, lane)
    assert old is not None and old.extract_rel is not None
    settings = artifact_reader_settings
    path = settings.root / old.extract_rel
    when = datetime(2026, 10, 15, tzinfo=UTC)
    source = queue.Source("fixture:plan", queue.file_version(path), "fixture", old.extract_rel, "", when)
    record_artifact(lane.config.ledger, item.key, old, when.isoformat())
    with closing(queue.open_db(settings)) as db:
        assert queue.enqueue(db, source)
        queue.settle(db, source.source_id, source.version, "landed", "", now=when)

    monkeypatch.setattr(artifacts, "fetch_occurrence", lambda *_: fetched)
    monkeypatch.setattr(html_markdown, "render", lambda _data, **_kwargs: b"")
    with monkeypatch.context() as failed_offer:
        failed_offer.setattr(queue, "enqueue", Mock(side_effect=sqlite3.OperationalError("fixture queue unavailable")))
        assert artifacts.main([]) == 1
    assert "Static text kept" in path.read_text()
    assert load_state(lane.config.ledger)["artifacts"][item.key]["extract"] == old.extract_rel
    head = git(lane.vault, "rev-parse", "HEAD")
    monkeypatch.setattr(artifacts, "fetch_occurrence", lambda *_: pytest.fail("recapture replay fetched again"))
    assert artifacts.main([]) == 0
    assert git(lane.vault, "rev-parse", "HEAD") == head

    with closing(queue.open_db(settings, readonly=True)) as db:
        [reread] = queue.due(db, 10)
        assert reread.recapture and reread.source_id == source.source_id
        assert reread.path == source.path and reread.version == queue.file_version(path)
        assert queue.repair_versions(db, reread) == {source.version, reread.version}
        cited = reader.read(settings, db, f"{source.source_id}@{source.version}")
        assert cited.version == source.version and "Old label" in cited.text


def test_recapture_preserves_previous_extract_parts_when_the_text_shrinks(
    lane: artifacts.Ctx, monkeypatch: pytest.MonkeyPatch, artifact_reader_settings: Settings
) -> None:
    initialize_vault(lane.vault)
    (item,) = inventory(lane, [Occurrence(1, KIND_URL, occurrence(1).msg_ts, url="https://example.test/plan")])
    fetched = artifacts.Fetched(data=b"<h1>Plan</h1>", name="plan.html")
    line = "Plan detail\n"
    old_text = line * (READ_LIMIT_CHARS // len(line) + 10)
    with monkeypatch.context() as legacy:
        legacy.setattr(
            artifacts,
            "_extract_occurrence",
            lambda *_: sax.ExtractResult(ok=True, text=old_text, extractor="html-markdownify/2"),
        )
        old = artifacts.land(item, fetched, lane)
    assert old is not None and old.extract_rel is not None
    settings = artifact_reader_settings
    first = settings.root / old.extract_rel
    second = settings.root / mirror_frontmatter(first.read_text())["next_part"]
    when = datetime(2026, 10, 15, tzinfo=UTC)
    record_artifact(lane.config.ledger, item.key, old, when.isoformat())
    with closing(queue.open_db(settings)) as db:
        sources = [
            queue.Source(
                f"fixture:part{i}",
                queue.file_version(path),
                "fixture",
                path.relative_to(settings.root).as_posix(),
                "",
                when,
            )
            for i, path in enumerate((first, second), 1)
        ]
        for source in sources:
            assert queue.enqueue(db, source)
            queue.settle(db, source.source_id, source.version, "landed", "", now=when)

    monkeypatch.setattr(artifacts, "fetch_occurrence", lambda *_: fetched)
    assert artifacts.main([]) == 0
    assert not mirror_frontmatter(first.read_text()).get("next_part")
    with closing(queue.open_db(settings, readonly=True)) as db:
        [reread] = queue.due(db, 10)
        assert reread.recapture and reread.source_id == sources[0].source_id
        for source in sources:
            cited = reader.read(settings, db, f"{source.source_id}@{source.version}")
            assert cited.version == source.version and "Plan detail" in cited.text
