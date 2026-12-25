from __future__ import annotations

import json
import socket
import urllib.request
from collections.abc import Mapping
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from email.message import Message
from io import BytesIO
from pathlib import Path
from typing import ClassVar
from unittest.mock import Mock
from urllib.error import HTTPError, URLError

import pytest
from slack_artifact_fixtures import artifact_settings, config_at
from slack_fixtures import check, git

from hubcore.settings import load
from hubhost import extractor, slack_artifact_fetch
from hubhost import slack_artifact_common as sac
from hubhost.artifact_state import (
    STATE_EXTRACTED,
    STATE_PENDING,
    STATE_PERMANENT,
    load_state,
    save_state,
)
from hubhost.intake_allowlist import read_allowlist
from hubhost.slack_artifact_failures import run_problems, snapshot
from hubhost.slack_inventory import KIND_FILE, KIND_URL, Occurrence, serialize_inventory
from hubhost.slack_settings import SlackSettings, read_slack_settings
from hubhost.slack_text import scrub_field

MIRROR = "raw/slack/ch/2026/10/19/cpin123-1792400000.000001.md"
MESSAGE_TS = "1792400000.000001"
REPORT = Occurrence(occ=1, kind=KIND_FILE, msg_ts=MESSAGE_TS, id="F123450", name="Q3 report", filetype="pdf")


def home_and_vault(tmp_path: Path, occurrences: tuple[Occurrence, ...] = (REPORT,)) -> tuple[Path, Path]:
    home, vault = tmp_path / "home", tmp_path / "vault"
    (home / "garden").mkdir(parents=True)
    (home / "capture").mkdir(exist_ok=True)
    artifact_settings(home, vault)
    (home / "capture/channels.md").write_text("## pin\nCPIN123  # example-topic\n## block\n")
    path = vault / MIRROR
    path.parent.mkdir(parents=True)
    path.write_text(
        f'---\nslack_channel: CPIN123\nslack_ts: "{MESSAGE_TS}"\n' + serialize_inventory(occurrences) + "---\n"
    )
    return home, vault


def config(home: Path) -> SlackSettings:
    return read_slack_settings(load(home / "hub.toml"))


def key() -> str:
    return sac.ledger_key(MIRROR, REPORT)


def fetch_context(home: Path, vault: Path, monkeypatch: pytest.MonkeyPatch, reason: str) -> slack_artifact_fetch.Ctx:
    monkeypatch.setenv("SLACK_USER_TOKEN", "fixture")
    monkeypatch.setattr(slack_artifact_fetch, "heal_kill_residue", lambda *_args: [])
    monkeypatch.setattr(
        slack_artifact_fetch,
        "fetch_occurrence",
        lambda *_args: slack_artifact_fetch.Fetched(reason=reason),
    )
    return slack_artifact_fetch.Ctx(vault=vault, config=config_at(home))


def web_fetches(monkeypatch: pytest.MonkeyPatch, dns_errors: Mapping[str, int | None]) -> Mock:
    def resolve(host: str, port: int, **_kwargs: object) -> list[tuple]:
        if host in dns_errors:
            code = dns_errors[host]
            if code is None:
                return []
            raise socket.gaierror(code, "fixture resolver error")
        return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("1.1.1.1", port))]

    class PublicPage(BytesIO):
        headers: ClassVar[dict[str, str]] = {"Content-Type": "text/plain"}

    def open_page(*_args: object, **_kwargs: object) -> BytesIO:
        return PublicPage(b"Public reference text")

    opener = Mock()
    opener.open.side_effect = open_page
    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    monkeypatch.setattr(urllib.request, "build_opener", lambda *_args: opener)
    return opener.open


def web_link(index: int, url: str) -> Occurrence:
    return Occurrence(occ=index, kind=KIND_URL, msg_ts=MESSAGE_TS, url=url)


def init_web_vault(vault: Path) -> None:
    git(vault, "init", "-q", "-b", "main")
    git(vault, "config", "user.name", "Fixture")
    git(vault, "config", "user.email", "fixture@example.org")


def test_missing_slack_token_leaves_pending_upload_ledger_untouched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home, vault = home_and_vault(tmp_path)
    settings = load(home / "hub.toml")
    git(vault, "init", "-q", "-b", settings.branch)
    config = config_at(home)
    token_env = "FIXTURE_SLACK_TOKEN"
    monkeypatch.delenv(config.slack.token_env, raising=False)
    monkeypatch.delenv(token_env, raising=False)
    config = replace(config, slack=replace(config.slack, token_env=token_env))
    save_state(
        config.ledger,
        {
            "artifacts": {
                key(): {
                    "state": STATE_PENDING,
                    "reason": sac.REASON_NETWORK,
                    "attempts": 2,
                    "last_error": "download failed",
                }
            }
        },
    )
    before = config.ledger.read_bytes()
    read_ledger = Mock(wraps=load_state)
    monkeypatch.setattr(slack_artifact_fetch, "load_state", read_ledger)

    result = slack_artifact_fetch.capture_slack_shares(settings, config, {}, dry_run=False)

    check(config.ledger.read_bytes(), before)
    read_ledger.assert_not_called()
    check((result.failed, result.rows, result.notices), (True, [], [f"⚠ slack-artifact-fetch: {token_env} is unset"]))


def test_dns_misses_settle_silently_when_another_web_fetch_succeeds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    fresh = web_link(1, "https://private.example/guide")
    escalated = web_link(2, "https://internal.example/guide")
    public = web_link(3, "https://public.example/guide.txt")
    no_addresses = web_link(4, "https://empty.example/guide")
    home, vault = home_and_vault(tmp_path, (fresh, escalated, public, no_addresses))
    init_web_vault(vault)
    ledger = config_at(home).ledger
    save_state(
        ledger,
        {
            "artifacts": {
                sac.ledger_key(MIRROR, escalated): {
                    "state": STATE_PENDING,
                    "reason": sac.REASON_NETWORK,
                    "attempts": sac.ESCALATE_ATTEMPTS,
                    "last_error": "dns failure: host not found",
                    "at": (datetime.now(UTC) - timedelta(days=2)).isoformat(),
                }
            }
        },
    )
    web_fetches(
        monkeypatch,
        {
            "private.example": socket.EAI_NONAME,
            "internal.example": socket.EAI_NODATA,
            "empty.example": None,
        },
    )
    ctx = slack_artifact_fetch.Ctx(vault=vault, config=config_at(home))
    args = slack_artifact_fetch.argument_parser().parse_args(["--cron"])

    check(slack_artifact_fetch.run(ctx, args), 0)
    check(ctx.notices, [])
    saved = load_state(ledger)["artifacts"]
    check(saved[sac.ledger_key(MIRROR, public)]["state"], STATE_EXTRACTED)
    for occ in (fresh, escalated, no_addresses):
        row = saved[sac.ledger_key(MIRROR, occ)]
        check((row["state"], row["reason"]), (STATE_PERMANENT, "unresolvable_host"))

    check(slack_artifact_fetch.run(ctx, args), 0)
    check(ctx.notices, [])
    check(load_state(ledger)["artifacts"], saved)


def test_dns_uses_this_runs_result_for_a_previously_resolved_host(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    known = web_link(1, "https://known.example/known-guide.txt")
    healthy = web_link(2, "https://healthy.example/guide.txt")
    temporary = web_link(3, "https://temporary.example/guide")
    resolver_error = web_link(4, "https://resolver-error.example/guide")
    home, vault = home_and_vault(tmp_path, (known, healthy, temporary, resolver_error))
    dns_errors = {
        "healthy.example": socket.EAI_NONAME,
        "temporary.example": socket.EAI_AGAIN,
        "resolver-error.example": socket.EAI_FAIL,
    }
    opener = web_fetches(monkeypatch, dns_errors)
    opener.side_effect = URLError("connection failed")
    args = slack_artifact_fetch.argument_parser().parse_args(["--cron"])
    ctx = slack_artifact_fetch.Ctx(vault=vault, config=config_at(home))
    check(slack_artifact_fetch.run(ctx, args), 0)
    check(ctx.notices, [])
    check(opener.called, True)

    init_web_vault(vault)
    dns_errors["known.example"] = socket.EAI_NONAME
    del dns_errors["healthy.example"]
    web_fetches(monkeypatch, dns_errors)
    check(slack_artifact_fetch.run(ctx, args), 0)
    check(ctx.notices, [])
    saved = load_state(config_at(home).ledger)["artifacts"]
    row = saved[sac.ledger_key(MIRROR, known)]
    check((row["state"], row["reason"]), (STATE_PERMANENT, "unresolvable_host"))
    check(saved[sac.ledger_key(MIRROR, healthy)]["state"], STATE_EXTRACTED)
    for occ in (temporary, resolver_error):
        row = saved[sac.ledger_key(MIRROR, occ)]
        check((row["state"], row["reason"]), (STATE_PENDING, sac.REASON_WEB_REQUEST))


def test_escalated_web_failure_stays_in_ledger_when_another_web_fetch_succeeds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    failing = web_link(1, "https://failing.example/guide")
    healthy = web_link(2, "https://healthy.example/guide.txt")
    home, vault = home_and_vault(tmp_path, (failing, healthy))
    init_web_vault(vault)
    settings = load(home / "hub.toml")
    artifact_config = config_at(home)
    monkeypatch.setenv(artifact_config.slack.token_env, "fixture")
    failure_key = sac.ledger_key(MIRROR, failing)
    healthy_key = sac.ledger_key(MIRROR, healthy)
    pending = {"state": STATE_PENDING, "reason": sac.REASON_NETWORK, "attempts": sac.ESCALATE_ATTEMPTS - 1}
    save_state(
        artifact_config.ledger,
        {"artifacts": {failure_key: pending, healthy_key: pending}},
    )
    opener = web_fetches(monkeypatch, {})
    open_page = opener.side_effect

    def open_mixed(request: urllib.request.Request, **kwargs: object) -> BytesIO:
        if request.full_url == failing.url:
            raise URLError("fixture connection timeout")
        return open_page(request, **kwargs)

    opener.side_effect = open_mixed

    result = slack_artifact_fetch.capture_slack_shares(settings, artifact_config, {}, dry_run=False)

    check((result.failed, result.notices), (False, []))
    output = capsys.readouterr()
    check(output.out, "")
    check("Restore connectivity" in output.err or "fixture connection timeout" in output.err, False)
    check([call.args[0].full_url for call in opener.call_args_list], [failing.url, healthy.url])
    saved = load_state(artifact_config.ledger)
    artifacts = saved["artifacts"]
    failure = artifacts[failure_key]
    check(artifacts[healthy_key]["state"], STATE_EXTRACTED)
    check(
        (failure["state"], failure["reason"], failure["attempts"]),
        (STATE_PENDING, sac.REASON_WEB_REQUEST, sac.ESCALATE_ATTEMPTS),
    )
    check("fixture connection timeout" in failure["last_error"], True)

    opener.reset_mock()
    result = slack_artifact_fetch.capture_slack_shares(settings, artifact_config, {}, dry_run=False)
    check((result.failed, result.notices), (False, []))
    opener.assert_not_called()


def test_dns_failures_still_alert_when_every_web_fetch_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    missing = web_link(1, "https://missing.example/guide")
    unreachable = web_link(2, "https://unreachable.example/guide")
    home, vault = home_and_vault(tmp_path, (missing, unreachable))
    opener = web_fetches(monkeypatch, {"missing.example": socket.EAI_NONAME})
    opener.side_effect = URLError("connection failed")
    args = slack_artifact_fetch.argument_parser().parse_args(["--cron"])
    ctx = slack_artifact_fetch.Ctx(vault=vault, config=config_at(home))

    for _ in range(sac.ESCALATE_ATTEMPTS - 1):
        check(slack_artifact_fetch.run(ctx, args), 0)
        check(ctx.notices, [])
    check(slack_artifact_fetch.run(ctx, args), 1)
    (line,) = ctx.notices
    check("Restore connectivity to the source." in line, True)
    saved = load_state(config_at(home).ledger)["artifacts"]
    for occ in (missing, unreachable):
        row = saved[sac.ledger_key(MIRROR, occ)]
        check((row["state"], row["reason"]), (STATE_PENDING, sac.REASON_NETWORK))


def test_pages_that_refuse_every_request_are_not_reported_as_an_outage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    refused = web_link(1, "https://refused.example/profile")
    limited = web_link(2, "https://limited.example/guide")
    home, vault = home_and_vault(tmp_path, (refused, limited))
    ctx = slack_artifact_fetch.Ctx(vault=vault, config=config_at(home))
    pending = {"state": STATE_PENDING, "reason": sac.REASON_NETWORK, "attempts": sac.ESCALATE_ATTEMPTS - 1}
    keys = [sac.ledger_key(MIRROR, link) for link in (refused, limited)]
    save_state(ctx.config.ledger, {"artifacts": dict.fromkeys(keys, pending)})
    opener = web_fetches(monkeypatch, {})
    opener.side_effect = [HTTPError("", status, "Refused", Message(), None) for status in (999, 429)]

    status = slack_artifact_fetch.run(ctx, slack_artifact_fetch.argument_parser().parse_args(["--cron"]))

    check((status, ctx.notices), (0, []))
    saved = load_state(ctx.config.ledger)["artifacts"]
    check([saved[key]["reason"] for key in keys], [sac.REASON_WEB_REQUEST, sac.REASON_RATELIMITED])


def test_public_get_method_refusal_settles_without_connectivity_alert(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    link = web_link(1, "https://example.org/interactive-endpoint")
    home, vault = home_and_vault(tmp_path, (link,))
    init_web_vault(vault)
    ctx = slack_artifact_fetch.Ctx(vault=vault, config=config_at(home))
    link_key = sac.ledger_key(MIRROR, link)
    prior = {"state": STATE_PENDING, "reason": sac.REASON_NETWORK, "attempts": sac.ESCALATE_ATTEMPTS - 1}
    save_state(ctx.config.ledger, {"artifacts": {link_key: prior}})
    opener = web_fetches(monkeypatch, {})
    opener.side_effect = HTTPError(link.url or "", 405, "Method Not Allowed", Message(), None)

    status = slack_artifact_fetch.run(ctx, slack_artifact_fetch.argument_parser().parse_args(["--cron"]))

    check(opener.call_args.args[0].get_method(), "GET")
    row = load_state(ctx.config.ledger)["artifacts"][link_key]
    check(
        (row["state"], row["reason"], row["last_error"]), (STATE_PERMANENT, sac.REASON_UNSUPPORTED_SURFACE, "HTTP 405")
    )
    check((status, ctx.notices), (0, []))


@pytest.mark.parametrize(
    ("download", "fetcher"),
    [
        (replace(REPORT, name="report.txt", filetype="txt"), "fetch_slack_file"),
        (web_link(1, "https://drive.google.com/file/d/fixture/view"), "fetch_drive"),
    ],
    ids=["slack-attachment", "drive-file"],
)
def test_all_web_timeouts_alert_even_when_a_file_download_succeeds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, download: Occurrence, fetcher: str
) -> None:
    links = (web_link(2, "https://one.example/guide"), web_link(3, "https://two.example/guide"))
    home, vault = home_and_vault(tmp_path, (download, *links))
    init_web_vault(vault)
    settings = load(home / "hub.toml")
    artifact_config = config_at(home)
    monkeypatch.setenv(artifact_config.slack.token_env, "fixture")
    fetched = slack_artifact_fetch.Fetched(data=b"Fixture file text", name="report.txt")
    monkeypatch.setattr(slack_artifact_fetch, fetcher, Mock(return_value=fetched))
    opener = web_fetches(monkeypatch, {})
    opener.side_effect = TimeoutError("fixture web timeout")
    link_keys = [sac.ledger_key(MIRROR, link) for link in links]
    pending = {"state": STATE_PENDING, "reason": sac.REASON_NETWORK, "attempts": sac.ESCALATE_ATTEMPTS - 1}
    save_state(artifact_config.ledger, {"artifacts": dict.fromkeys(link_keys, pending)})

    result = slack_artifact_fetch.capture_slack_shares(settings, artifact_config, {}, dry_run=False)

    check(opener.call_count, len(links))
    saved = load_state(artifact_config.ledger)["artifacts"]
    check(saved[sac.ledger_key(MIRROR, download)]["state"], STATE_EXTRACTED)
    check(result.failed, True)
    (line,) = result.notices
    check("2 web links not read" in line and "Restore connectivity" in line, True)
    for link_key in link_keys:
        row = saved[link_key]
        check(
            (row["state"], row["reason"], row["attempts"]),
            (STATE_PENDING, sac.REASON_NETWORK, sac.ESCALATE_ATTEMPTS),
        )


def test_fetch_records_unsupported_format_without_alerting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    movie = Occurrence(occ=1, kind=KIND_FILE, msg_ts=MESSAGE_TS, id="FVIDEO", name="demo.mp4", filetype="mp4")
    home, vault = home_and_vault(tmp_path, (movie,))
    ctx = fetch_context(home, vault, monkeypatch, extractor.REASON_UNSUPPORTED_FORMAT)
    args = slack_artifact_fetch.argument_parser().parse_args(["--cron"])

    status = slack_artifact_fetch.run(ctx, args)

    check((status, ctx.notices), (0, []))
    saved = load_state(config_at(home).ledger)["artifacts"][sac.ledger_key(MIRROR, movie)]
    check((saved["state"], saved["reason"]), (STATE_PERMANENT, extractor.REASON_UNSUPPORTED_FORMAT))


def test_fetch_reports_one_missing_scope_for_many_canvases_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    canvases = tuple(
        Occurrence(
            occ=index,
            kind=KIND_FILE,
            msg_ts=MESSAGE_TS,
            id=f"FCANVAS{index:02}",
            name=(f"Canvas {index:02} <draft> " + ("https://example.org/hidden " if index == 1 else "") + "x" * 190),
            filetype="quip",
        )
        for index in range(1, 84)
    )
    home, vault = home_and_vault(tmp_path, canvases)
    ctx = fetch_context(home, vault, monkeypatch, sac.REASON_CANVAS_SCOPE)
    args = slack_artifact_fetch.argument_parser().parse_args(["--cron"])

    check(slack_artifact_fetch.run(ctx, args), 1)
    (line,) = ctx.notices
    check(line.startswith(f"⚠ hub-files: {len(canvases)} Slack canvases not read:"), True)
    check("canvases:read" in line and "user token" in line, True)
    for index in range(1, 4):
        check(f"Canvas {index:02} (draft)" in line, True)
    check("Canvas 04" in line or "https://" in line or "x" * 170 in line, False)

    check(slack_artifact_fetch.run(ctx, args), 0)
    check(ctx.notices, [])


def test_unknown_reason_still_alerts(tmp_path: Path) -> None:
    home, vault = home_and_vault(tmp_path)
    unknown = "unclassified_capture_failure"
    failed = {"artifacts": {key(): {"state": STATE_PENDING, "reason": unknown, "attempts": 1}}}

    (line,) = run_problems({}, config(home), vault, failed, read_allowlist(config(home)), scrub_field)

    check(line.startswith("⚠ hub-files: 1 Slack file not read:"), True)
    check(unknown in line and "Q3 report" in line, True)


def test_escalated_drive_file_denials_stay_silent(tmp_path: Path) -> None:
    link = Occurrence(
        occ=2,
        kind=KIND_URL,
        msg_ts=MESSAGE_TS,
        url="https://drive.google.com/file/d/unreadable/view",
    )
    unfurl = replace(REPORT, occ=3, id="FDRIVE", name="Shared Drive file", is_external=True)
    home, vault = home_and_vault(tmp_path, (link, unfurl))
    row = {"state": STATE_PENDING, "reason": sac.REASON_AUTH, "attempts": sac.ESCALATE_ATTEMPTS}
    ledger = {"artifacts": {sac.ledger_key(MIRROR, occ): row for occ in (link, unfurl)}}

    check(run_problems({}, config(home), vault, ledger, read_allowlist(config(home)), scrub_field), [])


@pytest.mark.parametrize(
    ("reason", "attempts", "fix"),
    [
        (extractor.REASON_MISSING_DEP, 1, "Restore the credential or tool"),
        (extractor.REASON_HTML_RENDERER, 1, "Restore the Chromium renderer"),
        (sac.REASON_NETWORK, sac.ESCALATE_ATTEMPTS, "Restore connectivity"),
        (extractor.REASON_EXTRACTION, sac.ESCALATE_ATTEMPTS, "Repair the extractor"),
    ],
)
def test_capture_failure_alerts_when_its_reason_becomes_reportable(
    tmp_path: Path, reason: str, attempts: int, fix: str
) -> None:
    home, vault = home_and_vault(tmp_path)
    allow = read_allowlist(config(home))
    row = {"state": STATE_PENDING, "reason": reason, "attempts": attempts - 1}
    failed = {"artifacts": {key(): row}}
    check(run_problems({}, config(home), vault, failed, allow, scrub_field), [])
    before = snapshot(failed)

    row["attempts"] = attempts

    (line,) = run_problems(before, config(home), vault, failed, allow, scrub_field)
    check(fix in line, True)
    check(run_problems(snapshot(failed), config(home), vault, failed, allow, scrub_field), [])


@pytest.mark.parametrize("kind, cid", [("ch", "CPIN123"), ("dm", "DWATCHED")])
def test_watched_source_failures_are_reported_once(tmp_path: Path, kind: str, cid: str) -> None:
    home, vault = home_and_vault(tmp_path)
    mirror = MIRROR.replace("/ch/", f"/{kind}/").replace("cpin123", cid.lower())
    if mirror != MIRROR:
        path = vault / mirror
        path.parent.mkdir(parents=True)
        path.write_text((vault / MIRROR).read_text().replace("CPIN123", cid))
    failed_key = key().replace(MIRROR, mirror)
    failed = {"artifacts": {failed_key: {"state": STATE_PERMANENT, "reason": sac.REASON_CANVAS_SCOPE}}}
    before = snapshot({"artifacts": {}})
    (home / "capture/channels.md").write_text("## block\n")
    cache = home / "cache/intake/allowlist.json"
    cache.parent.mkdir(parents=True)
    cache.write_text(json.dumps({"detected" if kind == "ch" else "detected_dms": [cid]}))
    allow = read_allowlist(config(home))
    lines = run_problems(before, config(home), vault, failed, allow, scrub_field)
    check(any("Q3 report" in line and "canvases:read" in line for line in lines), True)
    check(run_problems(snapshot(failed), config(home), vault, failed, allow, scrub_field), [])
    row = failed["artifacts"][failed_key]
    row.update(reason=extractor.REASON_HTML_DYNAMIC, extract="raw/slack-artifacts/saved.extract.md")
    web = f"{mirror}::1792400000.000001::url::https://example.org/chart"
    failed["artifacts"][web] = row.copy()
    check(snapshot(failed), {failed_key: extractor.REASON_HTML_DYNAMIC})
    check(run_problems({}, config(home), vault, failed, allow, scrub_field), [])
    counts = sac.summarize(failed["artifacts"])
    check((counts["extracted"], counts["permanent"]), (1, 1))


def test_rate_limited_items_stay_silent_while_retrying(tmp_path: Path) -> None:
    home, vault = home_and_vault(tmp_path)
    allow = read_allowlist(config(home))
    row = {"state": STATE_PENDING, "reason": sac.REASON_RATELIMITED}
    before = snapshot({"artifacts": {key(): {**row, "attempts": 1}}})
    after = {"artifacts": {key(): {**row, "attempts": sac.ESCALATE_ATTEMPTS}}}
    check(run_problems(before, config(home), vault, after, allow, scrub_field), [])


def test_fetch_alerts_when_an_item_enters_backoff_and_retries_afterward(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    home, vault = home_and_vault(tmp_path)
    ctx = fetch_context(home, vault, monkeypatch, sac.REASON_AUTH)
    args = slack_artifact_fetch.argument_parser().parse_args(["--cron"])

    for _ in range(sac.ESCALATE_ATTEMPTS - 1):
        check(slack_artifact_fetch.run(ctx, args), 0)
        check(ctx.notices, [])
        capsys.readouterr()

    check(slack_artifact_fetch.run(ctx, args), 1)
    output = capsys.readouterr()
    (line,) = ctx.notices
    check("Q3 report" in line and "reauthorize" in line.lower(), True)
    check("Q3 report" in output.err.splitlines()[0], True)

    retried = set()

    def fetch(occ, _ctx):
        retried.add(sac.ledger_key(MIRROR, occ))
        return slack_artifact_fetch.Fetched(reason=sac.REASON_AUTH)

    monkeypatch.setattr(slack_artifact_fetch, "fetch_occurrence", fetch)
    check(slack_artifact_fetch.run(ctx, args), 0)
    check(bool(retried), False)
    check(ctx.notices, [])
    ledger = config_at(home).ledger
    state = load_state(ledger)
    state["artifacts"][key()]["at"] = (datetime.now(UTC) - timedelta(days=1)).isoformat()
    save_state(ledger, state)
    check(slack_artifact_fetch.run(ctx, args), 0)
    check(key() in retried, True)

    # A link or image that keeps failing is retried monthly, so it stays cheap and is never given up on.
    for reason, days, due in (
        (sac.REASON_AUTH, 10, False),
        (sac.REASON_AUTH, 31, True),
        (extractor.REASON_IMAGE_MODEL, 10, False),
    ):
        state = load_state(ledger)
        state["artifacts"][key()].update(
            reason=reason,
            attempts=sac.ESCALATE_ATTEMPTS + 5,
            at=(datetime.now(UTC) - timedelta(days=days)).isoformat(),
        )
        save_state(ledger, state)
        retried.clear()
        check(slack_artifact_fetch.run(ctx, args), 0)
        check(key() in retried, due)

    for reason, due in ((sac.REASON_ABANDONED, False), (sac.REASON_ABANDONED_AUTO, True)):
        state["artifacts"][key()].update(state=STATE_PERMANENT, reason=reason)
        save_state(ledger, state)
        retried.clear()
        check(slack_artifact_fetch.run(ctx, args), 0)
        check(key() in retried, due)
