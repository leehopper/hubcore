from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from unittest.mock import Mock

import pytest
from slack_artifact_fixtures import config_at
from slack_fixtures import check

from hubhost import slack_artifact_common as sac
from hubhost import slack_artifact_fetch
from hubhost.cloud_urls import SURFACE_DRIVE_DOC, SURFACE_DRIVE_FILE, SURFACE_DRIVE_SHEET, SURFACE_DRIVE_SLIDE
from hubhost.slack_inventory import KIND_FILE, Occurrence


@pytest.mark.parametrize(
    ("info", "surface"),
    [
        (
            {
                "mode": "external",
                "is_external": True,
                "team": "TFERN1",
                "url_private": "https://docs.google.com/document/d/drive123/edit",
            },
            SURFACE_DRIVE_DOC,
        ),
        (
            {
                "mode": "external",
                "is_external": False,
                "team": "TORCHARD",
                "url_private": "https://docs.google.com/presentation/d/drive123/edit",
            },
            SURFACE_DRIVE_SLIDE,
        ),
        (
            {
                "mode": "hosted",
                "is_external": True,
                "team": "TFERN1",
                "external_url": "https://docs.google.com/spreadsheets/d/drive123/edit",
            },
            SURFACE_DRIVE_SHEET,
        ),
        (
            {
                "mode": "external",
                "is_external": True,
                "team": "TORCHARD",
                "external_url": "https://drive.google.com/file/d/drive123/view",
            },
            SURFACE_DRIVE_FILE,
        ),
    ],
)
def test_external_drive_file_uses_drive_route(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    slack_http: Callable,
    info: dict,
    surface: str,
) -> None:
    fetch = slack_artifact_fetch.fetch_slack_file
    slack = Mock(return_value={"file": info})
    expected = slack_artifact_fetch.Fetched(data=b"Drive document", name="notes.md", filetype="md")
    drive = Mock(return_value=expected)
    download = Mock(return_value=slack_artifact_fetch.Fetched(reason=sac.REASON_NETWORK))
    monkeypatch.setattr(slack_artifact_fetch, "fetch_drive", drive)
    monkeypatch.setattr(slack_artifact_fetch, "_download_slack", download)
    bearer = "fixture-slack-bearer"
    slack_http(slack, bearer=bearer)
    ctx = slack_artifact_fetch.Ctx(vault=tmp_path, config=config_at(tmp_path), token=bearer)
    occ = Occurrence(occ=1, kind=KIND_FILE, msg_ts="1792000000.000001", id="F12345")

    check(fetch(occ, ctx), expected)

    slack.assert_called_once_with("files.info", file=occ.id)
    drive.assert_called_once_with(surface, "drive123", occ, ctx)
    download.assert_not_called()


@pytest.mark.parametrize("mode", ["hosted", "external"])
def test_non_drive_file_keeps_slack_download(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str) -> None:
    fetch = slack_artifact_fetch.fetch_slack_file
    url = "https://files.slack.com/file"
    info = {"mode": mode, "team": "TORCHARD", "name": "notes.txt", "url_private": url}

    def slack(api: str, _headers: dict, **_params: str) -> dict:
        if api == "auth.test":
            return {"team_id": "TFERN1"}
        check(api, "files.info")
        return {"file": info}

    drive = Mock()
    download = Mock(return_value=slack_artifact_fetch.Fetched(data=b"Slack document"))
    monkeypatch.setattr(slack_artifact_fetch.sf, "_slack_get", slack)
    monkeypatch.setattr(slack_artifact_fetch, "fetch_drive", drive)
    monkeypatch.setattr(slack_artifact_fetch, "_download_slack", download)
    bearer = "fixture-slack-bearer"
    ctx = slack_artifact_fetch.Ctx(vault=tmp_path, config=config_at(tmp_path), token=bearer)
    occ = Occurrence(occ=1, kind=KIND_FILE, msg_ts="1792000000.000001", id="F12345")

    result = fetch(occ, ctx)

    check(result.data, b"Slack document")
    check(result.name, "notes.txt")
    download.assert_called_once_with(url, {"Authorization": "Bearer fixture-slack-bearer"}, False, None)
    drive.assert_not_called()
