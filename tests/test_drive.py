from __future__ import annotations

import fcntl
import hashlib
import json
import subprocess
import sys
import threading
import urllib.parse
from collections.abc import Mapping
from contextlib import nullcontext
from dataclasses import replace
from datetime import datetime, timedelta
from io import BytesIO
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from google.oauth2.credentials import Credentials
from urllib3.connection import HTTPSConnection
from urllib3.response import HTTPResponse

from hubcore import documents
from hubcore.cli import main
from hubcore.layout import subjects
from hubcore.settings import Settings, load
from hubhost import drive as hub_drive
from hubhost.artifact_state import Capture, capture_failures, record_capture_failures
from hubhost.capture_documents import ensure_ignored, render_extract
from hubhost.google import GoogleHTTPError
from hubhost.mail_job import offer_contacts
from hubhost.offers import DocumentOffer, bind_documents, offer_files

UID = "01CCCCCCCCCCCCCCCCCCCCCCCC"
DOC_ID = "1Fixture-Drive_Document0"
OLD_TEXT = b"# Plan\n\nFirst draft.\n"
NEW_TEXT = b"# Plan\n\nSecond draft, with the budget.\n"
NOW = datetime.fromisoformat("2026-11-14T06:00:00-05:00")
SHARED = "2026-10-01T09:00:00-04:00"


def page(vault: Path, upstream: str, sha: str, *, original: str = "") -> None:
    """A document page as the core writes it: one version, one Slack share of it."""
    head = {
        "uid": UID,
        "type": "document",
        "title": "Plan",
        "upstream": upstream,
        "binding": "judged",
        "latest": sha,
        "latest_by": "first share",
    }
    lines = [
        "---",
        *(f"{key}: {json.dumps(value)}" for key, value in head.items()),
        "---",
        (
            f'- v {sha} {SHARED} label "Plan" original {json.dumps(original) if original else "none"}'
            ' text "raw/slack-artifacts/plan.extract.md"'
        ),
        f'- s {sha[:16]} {SHARED} in "raw/slack/ch/plan.md" by U0SHARER words "" id slack:C0-1-{sha[:12]}',
    ]
    (vault / "documents").mkdir(parents=True, exist_ok=True)
    (vault / "documents" / f"{UID}.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


def meta(file_id: str, mime: str, modified: str, name: str = "Plan") -> dict:
    return {
        "id": file_id,
        "name": name,
        "mimeType": mime,
        "modifiedTime": modified,
        "webViewLink": f"https://docs.google.com/document/d/{file_id}/edit",
        "owners": [{"emailAddress": "sam@fernhill.example"}],
        "lastModifyingUser": {"emailAddress": "dana@fernhill.example"},
    }


class FakeDrive:
    """Drive at the HTTP boundary: listings, one file's metadata and its export, by URL."""

    def __init__(self, files: list[dict], listed: list[dict], text: bytes) -> None:
        self.files = {item["id"]: item for item in files}
        self.listed = listed
        self.text = text
        self.urls: list[str] = []

    def listing(self, query: str) -> list[dict]:
        """The listed files a query names: opened, or newest first by the field it orders on."""
        params = urllib.parse.parse_qs(query)
        if "viewedByMeTime" in params["q"][0]:
            return [item for item in self.listed if "viewedByMeTime" in item]
        key = params["orderBy"][0].split()[0]
        return sorted((item for item in self.listed if key in item), key=lambda item: item[key], reverse=True)

    def __call__(self, url: str) -> bytes:
        self.urls.append(url)
        parsed = urllib.parse.urlparse(url)
        tail = parsed.path.removeprefix("/drive/v3/files").strip("/")
        if not tail:
            return json.dumps({"files": self.listing(parsed.query)}).encode()
        file_id, _, action = tail.partition("/")
        if file_id not in self.files:
            raise GoogleHTTPError(404, url, "")
        if action == "export" or urllib.parse.parse_qs(parsed.query).get("alt") == ["media"]:
            return self.text
        return json.dumps(self.files[file_id]).encode()


def exported(drive: FakeDrive) -> bool:
    return any("/export" in url for url in drive.urls)


def test_a_changed_known_file_gives_a_version_row_with_its_drive_upstream(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TZ", "America/Los_Angeles")
    page(tmp_path, f"gdoc:{DOC_ID}", hashlib.sha256(OLD_TEXT).hexdigest())
    drive = FakeDrive([meta(DOC_ID, hub_drive.DOC, "2026-11-10T06:00:00Z")], [], NEW_TEXT)
    now = NOW.astimezone(ZoneInfo("America/New_York"))
    result = hub_drive.drive_rows(tmp_path, drive, now, frozenset(), hub_drive.dry_writer)
    assert len(result.rows) == 1
    row = result.rows[0]
    assert row["upstream"] == f"gdoc:{DOC_ID}"
    assert row["sha"] == hashlib.sha256(NEW_TEXT).hexdigest()
    assert row["by"] == "dana@fernhill.example"
    assert row["token"].startswith(f"drive:{DOC_ID}-")
    assert row["shared_at"] == "2026-11-10T01:00:00-05:00"
    assert result.counts["changed"] == 1


def test_an_unchanged_known_file_is_neither_exported_nor_offered(tmp_path: Path) -> None:
    page(tmp_path, f"gdoc:{DOC_ID}", hashlib.sha256(OLD_TEXT).hexdigest())
    drive = FakeDrive([meta(DOC_ID, hub_drive.DOC, "2026-09-30T12:00:00Z")], [], NEW_TEXT)
    result = hub_drive.drive_rows(tmp_path, drive, NOW, frozenset(), hub_drive.dry_writer)
    assert result.rows == []
    assert not exported(drive)
    # Touched since its last share but with the same text: exported, still nothing offered.
    touched = FakeDrive([meta(DOC_ID, hub_drive.DOC, "2026-11-10T15:00:00Z")], [], OLD_TEXT)
    assert hub_drive.drive_rows(tmp_path, touched, NOW, frozenset(), hub_drive.dry_writer).rows == []


def test_an_unchanged_drive_file_joined_through_two_stubs_stays_known(tmp_path: Path) -> None:
    page(tmp_path, "gdoc:1OtherDriveDoc", hashlib.sha256(OLD_TEXT).hexdigest())
    folder = tmp_path / "documents"
    live_path = folder / f"{UID}.md"
    live = documents.parse(live_path.read_text(encoding="utf-8"), live_path)
    assert live is not None
    first = replace(live, uid=UID[:-1] + "N", upstream=f"gdoc:{DOC_ID}")
    middle = replace(live, uid=UID[:-1] + "P", upstream="")
    (folder / f"{first.uid}.md").write_text(documents.render_stub(first, middle.uid), encoding="utf-8")
    (folder / f"{middle.uid}.md").write_text(documents.render_stub(middle, live.uid), encoding="utf-8")

    item = meta(DOC_ID, hub_drive.DOC, "2026-09-30T12:00:00Z") | {"viewedByMeTime": NOW.isoformat()}
    drive = FakeDrive([item], [item], OLD_TEXT)
    result = hub_drive.drive_rows(tmp_path, drive, NOW, frozenset(), hub_drive.dry_writer)

    assert result.rows == []
    assert result.counts["unchanged"] == 1
    assert not exported(drive)


def test_known_file_metadata_reports_server_errors_but_skips_invisible_files(
    tmp_path: Path,
) -> None:
    page(tmp_path, f"gdoc:{DOC_ID}", hashlib.sha256(OLD_TEXT).hexdigest())

    def fetch(url: str, code: int) -> bytes:
        if f"/{DOC_ID}?" in url:
            raise GoogleHTTPError(code, url, "Metadata unavailable")
        return b'{"files": []}'

    for code in (403, 404, 503):
        result = hub_drive.drive_rows(
            tmp_path,
            lambda url, code=code: fetch(url, code),
            NOW,
            frozenset(),
            hub_drive.dry_writer,
        )
        assert result.problem == ""
        if code == 503:
            assert any(DOC_ID in item and "HTTP 503" in item for item in result.failed)
        else:
            assert result.failed == []


def test_a_code_file_in_the_listing_is_not_taken(tmp_path: Path) -> None:
    opened = {"viewedByMeTime": "2026-11-12T11:00:00Z"}
    code = meta("1CodeFile000000", "text/x-python", "2026-11-12T10:00:00Z", "sync.py") | opened
    doc = meta("1NewDoc0000000", hub_drive.DOC, "2026-11-12T10:00:00Z", "Seed catalog") | opened
    drive = FakeDrive([code, doc], [code, doc], NEW_TEXT)
    result = hub_drive.drive_rows(tmp_path, drive, NOW, frozenset(), hub_drive.dry_writer)
    assert [row["title"] for row in result.rows] == ["Seed catalog"]
    assert result.counts["skipped_not_authored"] == 1


def test_a_file_shared_from_outside_lands_only_once_the_owner_opens_it(tmp_path: Path) -> None:
    def shared(file_id: str, name: str, sharer: str) -> dict:
        item = meta(file_id, hub_drive.DOC, "2026-11-12T10:00:00Z", name)
        return item | {
            "sharedWithMeTime": "2026-11-12T12:00:00Z",
            "sharingUser": {"emailAddress": sharer},
        }

    inside = shared("1Inside0000000", "Team plan", "dana@fernhill.example")
    outside = shared("1Outside000000", "Unsolicited", "someone@stranger.example")
    own = frozenset({"fernhill.example"})
    drive = FakeDrive([inside, outside], [inside, outside], NEW_TEXT)
    result = hub_drive.drive_rows(tmp_path, drive, NOW, own, hub_drive.dry_writer)
    assert [row["title"] for row in result.rows] == ["Team plan"]
    assert result.counts["skipped_outside_share"] == 1
    outside["viewedByMeTime"] = "2026-11-13T09:00:00Z"
    opened = FakeDrive([inside, outside], [inside, outside], NEW_TEXT)
    titles = [row["title"] for row in hub_drive.drive_rows(tmp_path, opened, NOW, own, hub_drive.dry_writer).rows]
    assert sorted(titles) == ["Team plan", "Unsolicited"]


def git(vault: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(vault), *args], capture_output=True, text=True, check=True).stdout


def git_vault(tmp_path: Path) -> Path:
    vault = tmp_path / "vault"
    vault.mkdir()
    git(vault, "init", "-q")
    git(vault, "config", "user.email", "test@example.com")
    git(vault, "config", "user.name", "test")
    git(vault, "commit", "-q", "--allow-empty", "-m", "start")
    return vault


def opened_doc() -> dict:
    doc = meta("1NewDoc0000000", hub_drive.DOC, "2026-11-12T10:00:00Z", "Seed catalog")
    return doc | {"viewedByMeTime": "2026-11-12T11:00:00Z"}


def test_an_opened_html_upload_keeps_the_original_and_extracts_links(tmp_path: Path) -> None:
    vault, lock = git_vault(tmp_path), tmp_path / "publish.lock"
    assert ensure_ignored(vault, lock, bin_dir=None, originals=hub_drive.ORIGINALS) == ""
    item = opened_doc() | {"mimeType": "text/html", "name": "Greenhouse.html"}
    html = (
        b'<h1>Greenhouse</h1><p><a href="https://example.org/plan">Plan</a></p>'
        b'<svg viewBox="0 0 20 20"><circle cx="10" cy="10" r="5"/></svg>'
    )
    drive = FakeDrive([item], [item], html)
    result = hub_drive.drive_rows(vault, drive, NOW, frozenset(), hub_drive.locked_writer(lock, bin_dir=None))

    (row,) = result.rows
    queries = [urllib.parse.parse_qs(urllib.parse.urlparse(url).query) for url in drive.urls]
    assert any("mimeType = 'text/html'" in query.get("q", [""])[0] for query in queries)
    original = vault / row["original"]
    assert original.suffix == ".html"
    assert original.read_bytes() == html
    assert "[Plan](https://example.org/plan)" in (vault / row["extract"]).read_text()


def test_a_repeat_run_commits_nothing_and_keeps_the_original_out_of_git(tmp_path: Path) -> None:
    vault, lock = git_vault(tmp_path), tmp_path / "publish.lock"
    assert ensure_ignored(vault, lock, bin_dir=None, originals=hub_drive.ORIGINALS) == ""
    rows = []
    for _ in range(2):
        drive = FakeDrive([opened_doc()], [opened_doc()], NEW_TEXT)
        result = hub_drive.drive_rows(vault, drive, NOW, frozenset(), hub_drive.locked_writer(lock, bin_dir=None))
        rows.append(result.rows)
    assert rows[0] == rows[1]
    row = rows[0][0]
    assert git(vault, "log", "--format=%s").splitlines()[0].startswith("drive-raw: ")
    assert len(git(vault, "log", "--format=%s").splitlines()) == 3
    assert hashlib.sha256((vault / row["original"]).read_bytes()).hexdigest() == row["sha"]
    assert git(vault, "status", "--porcelain") == ""


def test_a_large_unreadable_upload_still_has_a_deliverable_original(tmp_path: Path) -> None:
    vault, lock = git_vault(tmp_path), tmp_path / "publish.lock"
    assert ensure_ignored(vault, lock, bin_dir=None, originals=hub_drive.ORIGINALS) == ""
    item = opened_doc() | {
        "mimeType": "application/pdf",
        "name": "Draft.pdf",
        "size": str(51 * 1024 * 1024),
    }
    staged = tmp_path / "download"
    staged.write_bytes(b"%PDF-1.7\nIncomplete PDF")
    drive = FakeDrive([item], [item], b"")
    result = hub_drive.drive_rows(
        vault,
        drive,
        NOW,
        frozenset(),
        hub_drive.locked_writer(lock, bin_dir=None),
        download=lambda _: staged,
    )
    (row,) = result.rows
    assert (vault / row["original"]).read_bytes() == staged.read_bytes()
    assert "Text extraction unavailable" in (vault / row["extract"]).read_text()
    assert git(vault, "ls-files", "--", row["original"]) == ""


def test_visual_only_slides_exports_create_distinct_versions(tmp_path: Path) -> None:
    from io import BytesIO

    from pypdf import PdfWriter
    from pypdf.generic import DecodedStreamObject

    item = opened_doc() | {"name": "Diagram", "mimeType": hub_drive.SLIDES}
    found = []
    for color in (b"1 0 0", b"0 0 1"):
        writer = PdfWriter()
        slide = writer.add_blank_page(200, 100)
        drawing = DecodedStreamObject()
        drawing.set_data(color + b" rg 10 10 60 30 re f")
        slide.replace_contents(drawing.flate_encode())
        pdf = BytesIO()
        writer.write(pdf)
        drive = FakeDrive([item], [item], pdf.getvalue())
        result = hub_drive.drive_rows(tmp_path, drive, NOW, frozenset(), hub_drive.dry_writer)
        (row,) = result.rows
        assert row["original"].endswith(".pdf")
        assert any("mimeType=application%2Fpdf" in url and "/export?" in url for url in drive.urls)
        found.append(row["sha"])
    assert found[0] != found[1]


def test_slides_alert_once_and_retry_even_after_the_deck_leaves_the_listing(tmp_path: Path) -> None:
    from pptx import Presentation

    item = opened_doc() | {"name": "Diagram", "mimeType": hub_drive.SLIDES}
    drive = FakeDrive([item], [item], b"")
    pending = Capture(tmp_path / "capture.sqlite", hub_drive.SLIDES_FAILURES)
    deck = tmp_path / "deck.pptx"
    presentation = Presentation()
    title = presentation.slides.add_slide(presentation.slide_layouts[0]).shapes.title
    assert title is not None
    title.text = "Diagram"
    presentation.save(str(deck))

    def download(url: str) -> bytes:
        mime = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)["mimeType"][0]
        if mime == "text/plain":
            return NEW_TEXT
        raise GoogleHTTPError(403, url, '{"error":{"errors":[{"reason":"exportSizeLimitExceeded"}]}}')

    def run(fetch_export=download) -> hub_drive.Result:
        return hub_drive.drive_rows(
            tmp_path,
            drive,
            NOW,
            frozenset(),
            hub_drive.dry_writer,
            download=fetch_export,
            pending=pending,
        )

    failed = run()
    assert failed.rows == []
    (notice,) = failed.notices
    assert "Diagram" in notice
    drive.listed.clear()
    retry = run()
    assert (retry.rows, retry.notices) == ([], [])
    assert item["id"] in capture_failures(pending.path, pending.family)
    recovered = run(lambda url: b"" if "application%2Fpdf" in url else deck.read_bytes())
    (landed,) = recovered.rows
    assert landed["original"].endswith(".pptx")
    assert recovered.slides_recovered == {item["id"]}


def keep_text_slide(vault: Path, item: dict) -> tuple[Path, Path]:
    original = vault / f"originals/drive/{item['id']}/plan.txt"
    original.parent.mkdir(parents=True)
    original.write_bytes(OLD_TEXT)
    saved = vault / f"raw/drive/{item['id']}/plan.extract.md"
    saved.parent.mkdir(parents=True)
    saved.write_text(
        render_extract(
            {
                "mimetype": item["mimeType"],
                "modified": item["modifiedTime"],
                "object": original.relative_to(vault).as_posix(),
            },
            OLD_TEXT.decode(),
        )
    )
    return saved, original


@pytest.mark.parametrize("bound", [True, False])
def test_unchanged_text_slides_refresh_as_a_new_visual_version(tmp_path: Path, bound: bool) -> None:
    from io import BytesIO

    from pypdf import PdfWriter

    slide = PdfWriter()
    slide.add_blank_page(250, 150)
    pdf = BytesIO()
    slide.write(pdf)
    item = meta(DOC_ID, hub_drive.SLIDES, "2026-09-29T12:00:00Z")
    saved, original = keep_text_slide(tmp_path, item)
    before = saved.read_bytes()
    if bound:
        page(
            tmp_path,
            f"gdoc:{DOC_ID}",
            hashlib.sha256(OLD_TEXT).hexdigest(),
            original=original.relative_to(tmp_path).as_posix(),
        )
    drive = FakeDrive([item], [], pdf.getvalue())
    result = hub_drive.drive_rows(tmp_path, drive, NOW, frozenset(), hub_drive.dry_writer)
    (refreshed,) = result.rows
    assert refreshed["sha"] == hashlib.sha256(pdf.getvalue()).hexdigest()
    assert refreshed["original"].endswith(".pdf")
    if bound:
        assert datetime.fromisoformat(refreshed["shared_at"]) == datetime.fromisoformat(SHARED)
    assert (saved.read_bytes(), original.read_bytes()) == (before, OLD_TEXT)


def test_new_and_changed_drive_files_precede_a_rotating_batch_of_five_text_slides(
    tmp_path: Path,
) -> None:
    legacy = [meta(f"AOldDeck{i:03}", hub_drive.SLIDES, "2026-09-29T12:00:00Z") for i in range(7)]
    fresh = opened_doc() | {"id": "ZNewDeck0000", "mimeType": hub_drive.SLIDES}
    changed = meta("YChangedDeck0", hub_drive.SLIDES, "2026-09-29T12:00:00Z")
    for item in [*legacy, changed]:
        keep_text_slide(tmp_path, item)
    changed["modifiedTime"] = "2026-11-13T12:00:00Z"
    drive = FakeDrive([*legacy, changed, fresh], [fresh], b"")
    pending = Capture(tmp_path / "capture.sqlite", hub_drive.SLIDES_FAILURES)
    attempted = []

    def download(url: str) -> bytes:
        attempted.append(urllib.parse.urlsplit(url).path.split("/")[-2])
        raise GoogleHTTPError(503, url, "")

    seen = set()
    for now in (NOW, NOW + timedelta(days=1)):
        attempted.clear()
        hub_drive.drive_rows(
            tmp_path,
            drive,
            now,
            frozenset(),
            hub_drive.dry_writer,
            download=download,
            pending=pending,
        )
        priority, *refresh = dict.fromkeys(attempted)
        assert [priority, refresh.pop(0)] == [changed["id"], fresh["id"]]
        assert len(refresh) == 5
        seen.update(refresh)
    assert seen == {item["id"] for item in legacy}


@pytest.mark.parametrize("unavailable", [403, 404, "trashed"])
def test_drive_stops_retrying_failed_ids_that_are_no_longer_available(tmp_path: Path, unavailable: int | str) -> None:
    pending = Capture(tmp_path / "capture.sqlite", hub_drive.SLIDES_FAILURES)
    record_capture_failures(pending.path, pending.family, {DOC_ID: "export failed"}, set())
    trashed = meta(DOC_ID, hub_drive.SLIDES, "2026-09-29T12:00:00Z") | {"trashed": True}
    drive = FakeDrive([trashed], [], b"")

    def fetch(url: str) -> bytes:
        if DOC_ID in url and isinstance(unavailable, int):
            raise GoogleHTTPError(unavailable, url, "")
        return drive(url)

    def download(url: str) -> bytes:
        pytest.fail(f"tried to export a retired deck: {url}")

    result = hub_drive.drive_rows(
        tmp_path,
        fetch,
        NOW,
        frozenset(),
        hub_drive.dry_writer,
        download=download,
        pending=pending,
    )
    assert (result.rows, result.notices) == ([], [])
    assert capture_failures(pending.path, pending.family) == {}
    drive.urls.clear()
    hub_drive.drive_rows(
        tmp_path,
        drive,
        NOW,
        frozenset(),
        hub_drive.dry_writer,
        download=download,
        pending=pending,
    )
    assert not any(DOC_ID in url for url in drive.urls)


def test_a_drive_commit_waits_while_the_hub_core_holds_its_publish_lock(tmp_path: Path) -> None:
    vault, lock = git_vault(tmp_path), tmp_path / "publish.lock"
    assert ensure_ignored(vault, lock, bin_dir=None, originals=hub_drive.ORIGINALS) == ""
    drive = FakeDrive([opened_doc()], [opened_doc()], NEW_TEXT)
    with lock.open("a+b") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        run = threading.Thread(
            target=hub_drive.drive_rows,
            args=(
                vault,
                drive,
                NOW,
                frozenset(),
                hub_drive.locked_writer(lock, bin_dir=None),
            ),
        )
        run.start()
        run.join(timeout=1.0)
        assert run.is_alive()
        assert len(git(vault, "log", "--format=%s").splitlines()) == 2
    run.join(timeout=30)
    assert git(vault, "log", "--format=%s").splitlines()[0].startswith("drive-raw: ")


@pytest.fixture
def drive_settings(settings_path: Path) -> Settings:
    with settings_path.open("a") as stream:
        stream.write(
            f"""
[drive]
credentials = {json.dumps(str(settings_path.parent / "unused.json"))}
[capture]
ledger = {json.dumps(str(settings_path.parent / "capture.sqlite"))}
make_people = true
[mail]
own_org = "fernhill"
own_domains = ["fernhill.example"]
own_addresses = ["operator@fernhill.example"]
"""
        )
    return load(settings_path)


def fake_session(monkeypatch: pytest.MonkeyPatch, drive: FakeDrive) -> None:
    monkeypatch.setattr(hub_drive, "google_session", lambda _path: nullcontext())
    monkeypatch.setattr(hub_drive, "get_bytes", lambda url, _session: drive(url))

    def download(url: str, _session: object, target: Path) -> Path:
        target.write_bytes(drive(url))
        return target

    monkeypatch.setattr(hub_drive, "get_download", download)


def test_drive_uses_the_configured_owner_domains(drive_settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    item = opened_doc()
    item["owners"] = [{"emailAddress": "same-garden@fernhill.example"}]
    fake_session(monkeypatch, FakeDrive([item], [item], NEW_TEXT))
    config = hub_drive.read_drive_settings(drive_settings)
    result = hub_drive.capture_drive(drive_settings, config, dry_run=True, now=NOW)
    assert result.problem == ""
    assert [row["keys"] for row in result.rows] == [[]]


def test_dry_run_pages_the_drive_listing_and_retries_a_temporary_export_failure(
    drive_settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = hub_drive.read_drive_settings(drive_settings)
    unavailable = True
    response: HTTPResponse

    def reply(body: bytes, status: int = 200) -> HTTPResponse:
        return HTTPResponse(
            body=BytesIO(body), status=status, headers={"Content-Length": str(len(body))}, preload_content=False
        )

    def get(method: str, url: str, headers: Mapping[str, str], _body: bytes | None) -> HTTPResponse:
        nonlocal unavailable
        assert (method, headers["Authorization"]) == ("GET", "Bearer fixture-access")
        target = urllib.parse.urlsplit(url)
        query = urllib.parse.parse_qs(target.query)
        if target.path.endswith("/export"):
            if unavailable:
                unavailable = False
                return reply(b"{}", 503)
            return reply(NEW_TEXT)
        if query.get("pageToken") == ["next+page"]:
            return reply(json.dumps({"files": [opened_doc()]}).encode())
        if "viewedByMeTime" in query["q"][0]:
            return reply(b'{"files":[],"nextPageToken":"next+page"}')
        return reply(b'{"files":[]}')

    def request(
        connection: HTTPSConnection,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str],
        body: bytes | None,
        **_options: object,
    ) -> None:
        nonlocal response
        response = get(method, f"https://{connection.host}{url}", headers, body)

    def credentials(path: Path, *, scopes: tuple) -> Credentials:
        assert path == config.credentials
        assert scopes == ()
        return Credentials("fixture-access")

    monkeypatch.setattr(Credentials, "from_authorized_user_file", credentials)
    monkeypatch.setenv("NO_PROXY", "*")
    monkeypatch.setattr(HTTPSConnection, "connect", lambda conn: setattr(conn, "is_verified", True))
    monkeypatch.setattr(HTTPSConnection, "request", request)
    monkeypatch.setattr(HTTPSConnection, "getresponse", lambda _conn: response)

    result = hub_drive.capture_drive(drive_settings, config, dry_run=True, now=NOW)

    assert (result.problem, result.failed) == ("", [])
    assert [row["sha"] for row in result.rows] == [hashlib.sha256(NEW_TEXT).hexdigest()]
    assert not drive_settings.root.exists()
    assert not drive_settings.state.exists()
    assert not config.ledger.exists()


def test_drive_offers_people_after_the_document_batch_creates_their_scope(
    settings_path: Path, drive_settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert main(["--settings", str(settings_path), "init"]) == 0
    item = opened_doc() | {
        "owners": [{"displayName": "Casey Field", "emailAddress": "casey.orchard@new-orchard.example"}],
        "lastModifyingUser": {"displayName": "Owner Name", "emailAddress": "owner.alias@fernhill.example"},
        "sharingUser": {"displayName": "Dana Sharer", "emailAddress": "dana.sharer@fernhill.example"},
        "sharedWithMeTime": "2026-11-12T12:00:00Z",
    }
    other = opened_doc() | {
        "id": DOC_ID,
        "owners": [{"displayName": "Another Name", "emailAddress": "operator@fernhill.example"}],
        "lastModifyingUser": {"displayName": "Name Without Email"},
    }
    refused = opened_doc() | {
        "id": "1RefusedDoc00",
        "owners": [{"displayName": "Jordan Refused", "emailAddress": "jordan.refused@fernhill.example"}],
    }
    drive = FakeDrive([item, other, refused], [item, other, refused], NEW_TEXT)
    fake_session(monkeypatch, drive)
    config = hub_drive.read_drive_settings(drive_settings)
    result = hub_drive.capture_drive(drive_settings, config, dry_run=False, now=NOW)

    assert not result.problem and not result.failed
    row = next(row for row in result.rows if row["upstream"] == f"gdoc:{item['id']}")
    assert {role: row[role] for role in ("owner", "modifier", "sharer")} == {
        "owner": {"name": "Casey Field", "email": "casey.orchard@new-orchard.example"},
        "modifier": {"name": "Owner Name", "email": "owner.alias@fernhill.example"},
        "sharer": {"name": "Dana Sharer", "email": "dana.sharer@fernhill.example"},
    }
    assert row["by"] == "dana.sharer@fernhill.example"
    assert row["keys"] == ["domain:new-orchard.example=new-orchard"]
    assert [row["keys"] for row in result.rows if row["upstream"] == f"gdoc:{DOC_ID}"] == [[]]
    fields = urllib.parse.parse_qs(urllib.parse.urlsplit(drive.urls[0]).query)["fields"][0]
    for role in ("owners", "lastModifyingUser", "sharingUser"):
        assert f"{role}(emailAddress,displayName)" in fields
    expected_header = {
        "type": "drive-file",
        "drive_file_id": item["id"],
        "name": "Seed catalog",
        "mimetype": hub_drive.DOC,
        "modified": "2026-11-12T10:00:00+00:00",
        "captured": "2026-11-14T11:00:00+00:00",
        "content_sha": row["sha"],
        "extractor": "text-passthrough/1",
        "link": item["webViewLink"],
        "object": row["original"],
    }
    assert (drive_settings.root / row["original"]).read_bytes() == NEW_TEXT
    assert (drive_settings.root / row["extract"]).read_bytes() == render_extract(
        expected_header, NEW_TEXT.decode()
    ).encode()
    assert all(
        person.type != "person" and person.scope != "new-orchard" for person in subjects(drive_settings).values()
    )
    assert result.own_addresses == frozenset({"operator@fernhill.example"})
    binary = binding_command(settings_path)
    batch = [row | {"title": ""} if row["upstream"] == f"gdoc:{refused['id']}" else row for row in result.rows]
    offered = offer_files(binary, settings_path, batch, dry_run=False)
    assert offered.problem
    assert {batch[i]["upstream"] for i in offered.accepted} == {f"gdoc:{item['id']}", f"gdoc:{DOC_ID}"}
    assert not bind_documents(binary, settings_path)
    assert hub_drive.offer_drive_people(drive_settings, result, batch, offered) == ""
    assert {
        person.title: (person.keys, person.scope)
        for person in subjects(drive_settings).values()
        if person.type == "person"
    } == {
        "Casey Field": (("email:casey.orchard@new-orchard.example",), "new-orchard"),
        "Dana Sharer": (("email:dana.sharer@fernhill.example",), "shared"),
    }


def test_unmatched_drive_contact_does_not_report_a_problem(hub: Settings) -> None:
    name, email = "Casey Field", "casey.orchard@outside.example"
    counts, problem = offer_contacts(hub, [(name, email)], dry_run=True, source="drive")
    assert (counts, problem) == ({"unmatched": 1}, "")

    row = {
        "token": f"drive:{DOC_ID}-401f1651d14c",
        "owner": {"name": "", "email": ""},
        "modifier": {"name": name, "email": email},
        "sharer": {"name": "", "email": ""},
    }
    batch = [row]
    capture = hub_drive.Result(rows=batch)
    assert hub_drive.offer_drive_people(hub, capture, batch, DocumentOffer(accepted=(0,))) == ""


def binding_command(settings_path: Path) -> Path:
    with settings_path.open("a") as stream:
        reply = {"decision": "new", "candidate": 0, "subjects": [], "description": "It describes the plan."}
        command = [sys.executable, "-c", f"print({json.dumps(reply)!r})"]
        stream.write(f"\n[librarian]\ncommand = {json.dumps(command)}\n")
    binary = settings_path.parent / "hub-command"
    binary.write_text(f"#!{sys.executable}\nfrom hubhost.cli import main\nraise SystemExit(main())\n")
    binary.chmod(0o755)
    return binary


def test_drive_rows_join_one_sorted_offer_and_bind(
    settings_path: Path, drive_settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    binary = binding_command(settings_path)
    settings = load(settings_path)
    assert main(["--settings", str(settings_path), "init"]) == 0
    item = opened_doc()
    item["owners"] = [{"emailAddress": "casey@scope-a.example"}]
    drive = FakeDrive([item], [item], NEW_TEXT)
    fake_session(monkeypatch, drive)
    config = hub_drive.read_drive_settings(settings)
    result = hub_drive.capture_drive(settings, config, dry_run=False, now=NOW)
    (row,) = result.rows

    sha = hashlib.sha256(NEW_TEXT).hexdigest()
    stem = f"{item['id']}/2026-11-12-{sha[:12]}"
    assert {k: v for k, v in row.items() if k not in ("owner", "modifier", "sharer")} == {
        "token": f"drive:{item['id']}-{sha[:12]}",
        "sha": sha,
        "shared_at": "2026-11-12T10:00:00+00:00",
        "place": f"raw/drive/{stem}.extract.md",
        "by": "dana@fernhill.example",
        "words": "",
        "title": "Seed catalog",
        "label": "Seed catalog",
        "original": f"originals/drive/{stem}.md",
        "extract": f"raw/drive/{stem}.extract.md",
        "upstream": f"gdoc:{item['id']}",
        "link": item["webViewLink"],
        "address": item["webViewLink"],
        "keys": ["domain:scope-a.example=scope-a"],
    }
    # The older Slack occurrence has the same bytes. It arrives after Drive, but must file first.
    slack = {
        "token": f"slack:D0-1-{sha[:12]}",
        "sha": sha,
        "shared_at": "2026-11-12T09:00:00+00:00",
        "place": "raw/slack/dm/plan.md",
        "by": "U0SHARER",
        "words": "Private share.",
        "title": "Slack plan",
        "label": "Slack plan",
        "extract": row["extract"],
        "sensitive": True,
    }
    rows = sorted([row, slack], key=lambda entry: datetime.fromisoformat(entry["shared_at"]))
    assert not offer_files(binary, settings_path, rows, dry_run=False).problem
    assert not bind_documents(binary, settings_path)
    (document,) = documents.scan(drive_settings).values()
    assert (document.title, document.scope, document.binding) == ("Slack plan", "scope-a", "judged")
    assert (document.upstream, document.address, document.latest) == (row["upstream"], row["link"], sha)
    assert [entry.token for entry in document.occurrences] == [slack["token"], row["token"]]
    assert document.occurrences[0].words == "Private share."
    assert document.occurrences[0].sensitive
    assert not document.occurrences[1].sensitive
    assert first_query(drive).startswith("viewedByMeTime > '2026-08-16T11:00:00+00:00'")
    drive.urls.clear()
    assert not hub_drive.capture_drive(settings, config, dry_run=True, now=NOW).rows
    assert first_query(drive).startswith("viewedByMeTime > '2026-11-07T11:00:00+00:00'")


def first_query(drive: FakeDrive) -> str:
    return urllib.parse.parse_qs(urllib.parse.urlsplit(drive.urls[0]).query)["q"][0]


@pytest.mark.usefixtures("drive_settings")
def test_drive_uses_configured_windows_trees_and_ledger(settings_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    original = settings_path.read_text()
    settings_path.write_text(
        original.replace(
            "[drive]\n",
            '[drive]\nfirst_days = 30\nlater_days = 3\nraw_tree = "capture/drive"\n'
            'originals_tree = "kept/drive [main]"\nledger_family = "slides_fixture"\n',
        ).replace("[layout]\n", '[layout]\ndocuments = "files"\n')
        + '\n[extract]\npdftotext = "/fixture/pdftotext"\n'
    )
    settings = load(settings_path)
    assert main(["--settings", str(settings_path), "init"]) == 0
    config = hub_drive.read_drive_settings(settings)
    assert config.options.tools.pdftotext == Path("/fixture/pdftotext")

    item = opened_doc()
    deck = opened_doc() | {"id": DOC_ID, "mimeType": hub_drive.SLIDES}
    drive = FakeDrive([item, deck], [item, deck], NEW_TEXT)
    fake_session(monkeypatch, drive)
    download = hub_drive.get_download

    def export(url: str, session, target: Path) -> Path:
        if f"/{DOC_ID}/export?" in url:
            raise GoogleHTTPError(403, url, "")
        return download(url, session, target)

    monkeypatch.setattr(hub_drive, "get_download", export)
    result = hub_drive.capture_drive(settings, config, dry_run=False, now=NOW)
    assert first_query(drive).startswith("viewedByMeTime > '2026-10-15T11:00:00+00:00'")
    (row,) = result.rows
    assert row["extract"].startswith("capture/drive/")
    assert row["original"].startswith("kept/drive [main]/")
    assert (settings.root / row["original"]).read_bytes() == NEW_TEXT
    assert git(settings.root, "status", "--porcelain") == ""
    assert list(capture_failures(config.ledger, "slides_fixture")) == [DOC_ID]
    assert not capture_failures(config.ledger, hub_drive.SLIDES_FAILURES)
    assert documents.offer(settings, [documents.share(settings, row)])[0].code == "document"

    drive.urls.clear()
    drive.listed.clear()
    assert not hub_drive.capture_drive(settings, config, dry_run=True, now=NOW).rows
    assert first_query(drive).startswith("viewedByMeTime > '2026-11-11T11:00:00+00:00'")


def test_a_sheet_that_only_logs_another_refresh_is_not_a_new_version(tmp_path: Path) -> None:
    from openpyxl import Workbook

    vault, lock = git_vault(tmp_path), tmp_path / "publish.lock"
    assert ensure_ignored(vault, lock, bin_dir=None, originals=hub_drive.ORIGINALS) == ""
    writer = hub_drive.locked_writer(lock, bin_dir=None)

    def capture(day: int, guests: int, *log: tuple[str, str]) -> tuple[int, int]:
        book = Workbook()
        sheet = book.create_sheet("Log")
        for row in (("Guests", guests), *log):
            sheet.append(row)
        saved = BytesIO()
        book.save(saved)
        item = meta("1Tracker0000000", hub_drive.SHEET, f"2026-11-{day}T10:00:00Z", "Tracker")
        item["viewedByMeTime"] = f"2026-11-{day}T11:00:00Z"
        result = hub_drive.drive_rows(vault, FakeDrive([item], [item], saved.getvalue()), NOW, frozenset(), writer)
        for row in result.rows:
            version(row)
        return len(result.rows), result.counts["same_text"]

    def version(row: dict) -> None:
        folder = vault / "documents"
        folder.mkdir(exist_ok=True)
        path = folder / f"{UID}.md"
        body = path.read_text().partition("\n---\n")[2] if path.exists() else ""
        head = {"uid": UID, "type": "document", "title": "Tracker", "upstream": row["upstream"], "binding": "judged"}
        head |= {"latest": row["sha"], "latest_by": "first share"}
        page = "\n".join(["---", *(f"{key}: {json.dumps(value)}" for key, value in head.items()), "---"])
        line = f'- v {row["sha"]} {row["shared_at"]} label "Tracker" original {json.dumps(row["original"])}'
        share = (
            f'- s {row["sha"][:16]} {row["shared_at"]} in {json.dumps(row["place"])} by d words "" id {row["token"]}'
        )
        path.write_text(f"{page}\n{body}{line} text {json.dumps(row['extract'])}\n{share}\n", encoding="utf-8")

    first = ("2026-11-10 04:00:01.250", "refresh Fail")
    assert capture(10, 12, first) == (1, 0)
    assert capture(11, 12, first, ("2026-11-11 04:00:02.125", "refresh Fail")) == (0, 1)
    assert capture(12, 12, ("2026-11-12 04:00:01.500", "refresh Success")) == (1, 0), "a new outcome counts"
    assert capture(13, 13, ("2026-11-13 04:00:01.500", "refresh Success")) == (1, 0), "so does a cell"
    log = (("2026-11-15 04:00:01.500", "refresh Fail"), ("2026-11-14 04:00:01.500", "refresh Success"))
    assert capture(14, 13, *log) == (1, 0)
    assert capture(15, 13, ("2026-11-15 08:00:01.500", "refresh Success"), *log) == (1, 0), "so does a new state"
    answers = [("2026-11-13 09:00:01.500", "Yes"), ("2026-11-14 09:00:01.500", "Yes")]
    assert capture(16, 13, *answers[:1]) == (1, 0)
    assert capture(17, 13, *answers) == (1, 0), "a form's answers can repeat and still be new"
