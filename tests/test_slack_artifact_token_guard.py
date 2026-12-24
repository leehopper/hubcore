from __future__ import annotations

import urllib.request
from io import BytesIO
from pathlib import Path
from typing import ClassVar

import pytest
from slack_artifact_fixtures import config_at
from slack_fixtures import check

from hubhost import slack_artifact_common as sac
from hubhost import slack_artifact_fetch
from hubhost.slack_inventory import KIND_FILE, Occurrence


@pytest.mark.parametrize(
    ("host", "allowed"),
    [
        ("docs.google.com", False),
        ("files.slack.com", True),
        ("downloads.slack.com", True),
        ("files.slack.com.example.com", False),
        ("notslack.com", False),
        ("slack.com", False),
    ],
)
def test_only_slack_downloads_receive_bearer(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    host: str,
    allowed: bool,
) -> None:
    requests = []
    sent = []
    real_request = urllib.request.Request

    def request(*args, **kwargs):
        built = real_request(*args, **kwargs)
        requests.append(built)
        return built

    class SlackFile(BytesIO):
        headers: ClassVar[dict[str, str]] = {"Content-Type": "text/plain"}

        def geturl(self) -> str:
            return "https://files.slack.com/file"

    def download(req, *, timeout):
        check(timeout > 0, True)
        sent.append(req)
        return SlackFile(b"fixture document")

    def slack(api, _headers, **_params):
        if api == "auth.test":
            return {"team_id": "TFERN1"}
        check(api, "files.info")
        return {"file": {"url_private": f"https://{host}/file", "name": "notes.txt"}}

    monkeypatch.setattr(urllib.request, "Request", request)
    monkeypatch.setattr(urllib.request, "urlopen", download)
    monkeypatch.setattr(slack_artifact_fetch.sf, "_slack_get", slack)
    bearer = "fixture-slack-bearer"
    ctx = slack_artifact_fetch.Ctx(vault=tmp_path, config=config_at(tmp_path), token=bearer)
    result = slack_artifact_fetch.fetch_slack_file(
        Occurrence(occ=1, kind=KIND_FILE, msg_ts="1792000000.000001", id="F12345"), ctx
    )
    check(len(requests), 1)
    check(requests[0].get_header("Authorization"), "Bearer fixture-slack-bearer" if allowed else None)
    check(bool(sent), allowed)
    if allowed:
        check(result.data, b"fixture document")
    else:
        check(result.reason, sac.REASON_UNSUPPORTED_SURFACE)
        check("non-Slack download host" in result.detail, True)
        assert result.reason is not None
        check(sac.reason_class(result.reason), sac.CLASS_PERMANENT)
