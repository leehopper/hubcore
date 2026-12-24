from __future__ import annotations

import argparse
from pathlib import Path

import pytest
from slack_artifact_fixtures import artifact_settings, config_at
from slack_fixtures import check, git

from hubhost import slack_artifact_common as sac
from hubhost import slack_artifact_fetch
from hubhost.slack_inventory import KIND_URL, Occurrence, serialize_inventory


@pytest.mark.parametrize(
    ("old_path", "new_path", "old_ts", "new_ts"),
    [
        (
            "ch/2026/10/14/c0old-1791970000.000001.md",
            "ch/2026/10/15/c0new-1792050000.000001.md",
            "1791970000.000001",
            "1792050000.000001",
        ),
        (
            "ch/2026/10/15/c0new-1792050000.000001.md",
            "dm/2026/10/13/d0old-1791880000.000001.md",
            "1792050000.000001",
            "1792140000.000001",
        ),
    ],
    ids=["new-file-later-path", "fresh-reply-old-parent-across-ch-dm"],
)
def test_cap_selects_newest_untried_occurrence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    old_path: str,
    new_path: str,
    old_ts: str,
    new_ts: str,
) -> None:
    home, vault = tmp_path / "home", tmp_path / "vault"
    (home / "capture").mkdir(parents=True)
    (home / "capture/channels.md").write_text("")
    artifact_settings(home, vault)
    vault.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_VAULT", str(vault))
    monkeypatch.delenv("SLACK_USER_TOKEN", raising=False)
    git(vault, "init", "-q")
    for relative, msg_ts, name in [(old_path, old_ts, "old"), (new_path, new_ts, "new")]:
        path = vault / "raw/slack" / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        occ = Occurrence(occ=1, kind=KIND_URL, msg_ts=msg_ts, url=f"https://example.com/{name}")
        path.write_text("---\n" + serialize_inventory([occ]) + "---\n")
    run = slack_artifact_fetch.run
    attempted = []

    def fetch(occ: Occurrence, _ctx: object) -> object:
        attempted.append(occ.url)
        return slack_artifact_fetch.Fetched(reason=sac.REASON_NETWORK, detail="fixture unavailable")

    monkeypatch.setattr(slack_artifact_fetch, "fetch_occurrence", fetch)
    args = argparse.Namespace(since="", channel="", ts="", max_objects=1, retry_transient=False)
    check(run(slack_artifact_fetch.Ctx(vault=vault, config=config_at(home)), args), 0)
    check(attempted, ["https://example.com/new"])
