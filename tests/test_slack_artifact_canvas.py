from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest
from slack_artifact_fixtures import config_at
from slack_fixtures import check

from hubhost import slack_artifact_common as sac
from hubhost import slack_artifact_fetch
from hubhost.slack_inventory import KIND_FILE, Occurrence

CANVAS_ID = "F1234ABCD"
CANVAS_TITLE = "Project plan"


def fetch_canvas(tmp_path: Path, slack_http: Callable, response: dict) -> slack_artifact_fetch.Fetched:
    credential = "fixture"

    def slack_read(api: str, **params: str) -> dict:
        if api == "files.info":
            check(params["file"], CANVAS_ID)
            return {
                "file": {
                    "name": CANVAS_TITLE,
                    "filetype": "quip",
                    "mimetype": "application/vnd.slack-docs",
                    "source_team": "T123456",
                    "url_private": f"https://files.slack.com/docs/T123456/{CANVAS_ID}",
                },
            }
        if api == "canvases.getContent":
            check(params, {"canvas_id": CANVAS_ID, "content_type": "markdown"})
            return response
        check(api, "auth.test")
        return {"team_id": "T123456"}

    slack_http(slack_read, bearer=credential)
    occurrence = Occurrence(occ=1, kind=KIND_FILE, msg_ts="1792400000.000001", id=CANVAS_ID)
    context = slack_artifact_fetch.Ctx(vault=tmp_path / "vault", config=config_at(tmp_path), token=credential)
    return slack_artifact_fetch.fetch_slack_file(occurrence, context)


def test_fetch_slack_canvas_returns_the_full_markdown_original(tmp_path: Path, slack_http: Callable) -> None:
    markdown = "# Project plan\n\n- [ ] Review résumé\n"
    fetched = fetch_canvas(tmp_path, slack_http, {"ok": True, "content": markdown})
    check(fetched.data, markdown.encode())
    check(
        (fetched.name, fetched.filetype, fetched.mimetype),
        (CANVAS_TITLE, "markdown", "text/markdown"),
    )


@pytest.mark.parametrize(
    ("error", "reason"),
    [("missing_scope", "missing_scope:canvases:read"), ("canvas_not_found", "canvas_not_visible")],
)
def test_fetch_slack_canvas_reports_actionable_failures(
    tmp_path: Path, slack_http: Callable, error: str, reason: str
) -> None:
    fetched = fetch_canvas(tmp_path, slack_http, {"ok": False, "error": error})
    check((fetched.data, fetched.reason), (None, reason))
    check(sac.reason_class(reason), sac.CLASS_PERMANENT)
