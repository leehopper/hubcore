from __future__ import annotations

import fcntl
import hashlib
import json
import os
import runpy
import shutil
import subprocess
import sys
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from stat import S_IMODE
from types import SimpleNamespace

import pytest
from test_capture_vault import git

from hubcore import queue
from hubcore.scope import add_subject
from hubcore.settings import Meetings, Settings, SettingsError, load
from hubcore.topics import merge_people
from hubhost import meetings_job, wispr_fetch
from hubhost.hub_meetings import meeting_status
from hubhost.hub_thread import read_header
from hubhost.mail_keys import owner_frame
from hubhost.people import SubjectPeople

ROOT = Path(__file__).resolve().parents[1]
SAMPLE = ROOT / "tests/fixtures/wispr/sample-meeting.json"
PEOPLE = SAMPLE.with_name("sample-people.json")
WINDOW = ("--since", "2026-10-29", "--until", "2026-10-29")


def extend(path: Path, text: str) -> None:
    with path.open("a", encoding="utf-8") as stream:
        stream.write(text)


def executable(path: Path, program: str) -> None:
    path.write_text(f"#!{sys.executable}\n" + program, encoding="utf-8")
    path.chmod(0o755)


@pytest.fixture
def configured(hub: Settings, settings_path: Path, tmp_path: Path) -> Settings:
    bin_dir = tmp_path / "capture-bin"
    bin_dir.mkdir()
    executable(
        bin_dir / "gitleaks",
        """\
import json
import sys
from pathlib import Path

path = Path(sys.argv[-1])
refused = 'fixture refused text' in path.read_text()
print(json.dumps([{'File': str(path), 'RuleID': 'fixture'}] if refused else []))
sys.exit(42 if refused else 0)
""",
    )
    extend(
        settings_path,
        f"""
[meetings]
wispr_profile = "owning-gateway"
raw_tree = "raw/calls"
cursor = "_meta/local/wispr.json"
quarantine = "{tmp_path / "quarantine"}"
offer_trees = ["raw/calls", "raw/imported"]
calendar_tree = "raw/calendar"
timezone = "America/New_York"
[capture]
bin_dir = "{bin_dir}"
[mail]
own_addresses = ["avery.example@example.com"]
own_domains = ["example.com"]
""",
    )
    return load(settings_path)


def fake_hermes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    meetings: list[dict],
    *,
    error: str = "",
    error_meeting: str | None = None,
) -> Path:
    trace = tmp_path / "wispr-calls.jsonl"
    executable(
        tmp_path / "hermes",
        f"""\
import json
import sys

meetings = {meetings!r}
people = {json.loads(PEOPLE.read_text())!r}
assert sys.argv[1:5] == ['-p', 'owning-gateway', 'hub-wispr', 'call']
assert sys.argv[6] == '--args'
name, args = sys.argv[5], json.loads(sys.argv[7])
with open({str(trace)!r}, 'a') as out:
    out.write(json.dumps([name, args]) + '\\n')
error = {error!r}
error_meeting = {error_meeting!r}
if error and (error_meeting is None or args.get('meeting_id') == error_meeting):
    print(json.dumps({{'ok': False, 'code': error, 'error': 'fixture diagnostic'}}))
    sys.exit()
if name == 'search_meetings':
    offset = int(args.get('cursor', '0'))
    more = offset + 1 < len(meetings)
    result = {{'meetings': meetings[offset:offset+1], 'has_more': more}}
    if more:
        result['next_cursor'] = str(offset + 1)
elif name == 'get_meeting':
    result = next(item for item in meetings if item['id'] == args['meeting_id'])
else:
    assert name == 'get_meeting_participants_enriched'
    result = people
print(json.dumps({{'ok': True, 'result': result}}))
""",
    )
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    return trace


def config(settings: Settings) -> Meetings:
    assert settings.meetings is not None
    return settings.meetings


def capture(settings_path: Path, *args: str) -> int:
    return meetings_job.main(["--settings", str(settings_path), *args])


def committed_fixture(settings: Settings, path: str, header: str) -> None:
    file = settings.root / path
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(f"---\n{header}\n---\n\nA fixture.\n", encoding="utf-8")
    git(settings.root, "add", "--", path)
    git(settings.root, "commit", "-qm", "fixture", "--", path)


def seed_cursor(settings: Settings, state: dict) -> None:
    cursor = config(settings).cursor
    path = settings.root / cursor
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state))
    git(settings.root, "add", "--", cursor)
    git(settings.root, "commit", "-qm", "seed cursor", "--", cursor)


def test_fetch_pages_and_offer_transcripts_with_people_and_calendar(
    configured: Settings,
    settings_path: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    settings = configured
    person = add_subject(settings, "Cedar Demo", "person", "scope-a", ("email:cedar.demo@example.com",))
    outside_person = add_subject(settings, "Elm Invite", "person", "scope-a", (), org="outside")
    sample = json.loads(SAMPLE.read_text())
    sample["start"] = "2026-10-30T00:15:00Z"
    sample["modified_at"] = "2026-10-30T02:10:00Z"
    second = {**sample, "id": "00000000-0000-4000-8000-000000000012", "title": "Another meeting"}
    trace = fake_hermes(tmp_path, monkeypatch, [sample, second])
    for filename, start, email in (
        ("chosen", "2026-10-30T00:18:00Z", "guest@outside.example"),
        ("other", "2026-10-29T23:00:00Z", "guest@unrelated.example"),
    ):
        committed_fixture(
            settings,
            f"raw/calendar/{filename}.md",
            f"""\
title: Garden Planning
start: {start}
organizer:
  email: {email}
attendees:
  - email: group@group.calendar.google.com""",
        )
    committed_fixture(settings, "raw/imported/2026/10/30/next.md", "meeting_id: next\ntitle: Next day")
    capsys.readouterr()

    assert capture(settings_path, *WINDOW) == 0
    assert capsys.readouterr() == ("", "")
    with closing(queue.open_db(settings, readonly=True)) as db:
        rows = {source.source_id: source for source in queue.due(db, 10, family="meeting")}
    assert set(rows) == {f"meeting:{sample['id']}", f"meeting:{second['id']}"}
    selected = rows[f"meeting:{sample['id']}"]
    assert selected.path.startswith("raw/calls/2026/10/29/")
    assert selected.path.endswith("-transcript.md")
    assert set(selected.keys) == {outside_person, "domain:outside.example"}
    assert "Cedar Demo" in selected.context
    header = read_header(settings.root / selected.path)
    cedar = next(attendee for attendee in header["attendees"] if attendee["label"] == "Cedar Demo")
    assert (cedar["slug"], cedar["tier"]) == (person, "exact")
    assert {"name": "Dune Calendar", "email": "dune.calendar@example.com"} in header["participants"]
    note = (settings.root / selected.path).with_name(Path(selected.path).name.replace("-transcript.md", ".md"))
    assert read_header(note)["participants"] == header["participants"]
    state = json.loads((settings.root / config(settings).cursor).read_text())
    assert set(state["meetings"]) == {sample["id"], second["id"]}
    assert state["cursor"] is None
    calls = [json.loads(line) for line in trace.read_text().splitlines()]
    assert [args for name, args in calls if name == "search_meetings"] == [
        {"since": "2026-10-29T04:00:00Z", "until": "2026-10-30T04:00:00Z", "limit": 25},
        {"since": "2026-10-29T04:00:00Z", "until": "2026-10-30T04:00:00Z", "limit": 25, "cursor": "1"},
    ]
    assert capture(settings_path, "--status", "--source-id", selected.source_id) == 0
    output = capsys.readouterr().out.splitlines()
    assert len(output) == 1
    status = json.loads(output[0])
    assert status["due"] == 2
    assert status["receipts"][0]["path"] == selected.path


def test_rolling_fetch_advances_the_cursor_and_reoffer_keeps_one_version(
    configured: Settings,
    settings_path: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    yesterday = (datetime.now(UTC) - timedelta(days=1)).isoformat()
    sample = {**json.loads(SAMPLE.read_text()), "start": yesterday, "modified_at": yesterday}
    trace = fake_hermes(tmp_path, monkeypatch, [sample])
    capsys.readouterr()
    assert capture(settings_path) == 0
    cursor = json.loads((configured.root / config(configured).cursor).read_text())["cursor"]
    assert cursor is not None
    assert capture(settings_path) == 0
    assert capsys.readouterr() == ("", "")
    assert meeting_status(configured.state, [])["due"] == 1
    calls = [json.loads(line) for line in trace.read_text().splitlines()]
    last_search = calls[-1][1]
    assert calls[-1][0] == "search_meetings"
    assert datetime.fromisoformat(last_search["since"]) == datetime.fromisoformat(cursor) - timedelta(hours=48)


def test_legacy_capture_reuses_existing_files_and_holds_and_offers_recent_krisp(
    configured: Settings,
    settings_path: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    settings_path.write_text(
        settings_path.read_text()
        .replace("raw/calls", "raw/wispr")
        .replace("_meta/local/wispr.json", "_meta/state/wispr-sync.json")
        .replace(
            'offer_trees = ["raw/wispr", "raw/imported"]',
            'offer_trees = ["raw/krisp", "raw/wispr"]\nlegacy_slugs = true',
        )
    )
    settings = load(settings_path)
    person = add_subject(settings, "Elm Invite", "person", "scope-a", ("slug:elm",), org="outside")
    old = add_subject(settings, "Elm Duplicate", "person", "scope-a", ("slug:old-elm",))
    assert merge_people(settings, old, person).code == "merged"
    subject_hash = SubjectPeople(settings, owner_frame(settings)).identity_digest()
    ids = {person: person, old: person, "elm": person, "old-elm": person}
    legacy_hash = hashlib.sha256(json.dumps([subject_hash, ids], sort_keys=True).encode()).hexdigest()

    today = datetime.now(config(settings).timezone).date()
    recent = datetime.now(UTC) - timedelta(days=1)
    stamp = recent.isoformat().replace("+00:00", "Z")
    sample = {**json.loads(SAMPLE.read_text()), "start": stamp, "modified_at": stamp}
    held = {**sample, "id": "00000000-0000-4000-8000-000000000012"}
    mid = sample["id"]
    stem = f"{recent.astimezone(config(settings).timezone):%Y/%m/%d}/existing-stem"
    raw = f"raw/wispr/{stem}"
    committed_fixture(settings, f"{raw}.md", f"source: wispr\nmeeting_id: {mid}")
    transcript = settings.root / f"{raw}-transcript.md"
    committed_fixture(settings, f"{raw}-transcript.md", f"meeting_id: {mid}")
    transcript.write_bytes(transcript.read_bytes() + b"\n### Saved Speaker\n\nAlready filed words.\n")
    git(settings.root, "commit", "-qm", "saved transcript", "--", str(transcript))
    before = [(settings.root / f"{raw}.md").read_bytes(), transcript.read_bytes()]
    krisp = today - timedelta(days=7)
    earlier = krisp - timedelta(days=1)
    header = "source: krisp\nattendees:\n  - label: Elm Invite\n    slug: old-elm"
    krisp_path = f"raw/krisp/{krisp:%Y/%m/%d}/saved.md"
    committed_fixture(settings, krisp_path, f"meeting_id: krisp\n{header}")
    committed_fixture(settings, f"raw/krisp/{earlier:%Y/%m/%d}/before.md", "meeting_id: before")
    failure = {
        "version": hashlib.sha256((stamp + legacy_hash).encode()).hexdigest(),
        "attempts": 3,
        "reason": "fixture hold",
        "start": stamp,
    }
    cursor = (recent - timedelta(hours=1)).isoformat()
    seed_cursor(
        settings,
        {
            "cursor": cursor,
            "meetings": {mid: {"updated": stamp, "path": stem, "identity_hash": legacy_hash}},
            "fetch_failures": {held["id"]: failure},
        },
    )
    trace = fake_hermes(tmp_path, monkeypatch, [sample, held])

    for _ in range(2):
        assert capture(settings_path) == 1
        (line,) = capsys.readouterr().out.splitlines()
        assert line.startswith("wispr-fetch: a meeting is held after 3 failed fetches")
    calls = [json.loads(line) for line in trace.read_text().splitlines()]
    assert [name for name, _ in calls] == ["search_meetings"] * 4
    assert datetime.fromisoformat(calls[0][1]["since"]) == datetime.fromisoformat(cursor) - timedelta(hours=48)
    assert [(settings.root / f"{raw}.md").read_bytes(), transcript.read_bytes()] == before
    state = json.loads((settings.root / config(settings).cursor).read_text())
    assert state["meetings"][mid]["path"] == stem
    assert state["fetch_failures"] == {held["id"]: failure}
    with closing(queue.open_db(settings, readonly=True)) as db:
        rows = {source.source_id: source for source in queue.due(db, 10, family="meeting")}
    assert set(rows) == {f"meeting:{mid}", "meeting:krisp"}
    assert rows[f"meeting:{mid}"].path == f"{raw}-transcript.md"
    assert rows["meeting:krisp"].path == krisp_path
    assert rows["meeting:krisp"].keys == (person,)


def test_meeting_sync_tool_fetches_now_and_reads_receipts_without_fetching_again(
    configured: Settings, settings_path: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings_path.write_text(settings_path.read_text().replace("[meetings]", "[meetings]\nlegacy_slugs = true"))
    add_subject(configured, "Elm Invite", "person", "scope-a", ("slug:elm-invite",), org="outside")
    recent = (datetime.now(UTC) - timedelta(days=1)).isoformat()
    sample = {**json.loads(SAMPLE.read_text()), "start": recent, "modified_at": recent}
    trace = fake_hermes(tmp_path, monkeypatch, [sample])
    monkeypatch.setenv("HUB_SETTINGS", str(settings_path))
    monkeypatch.setenv("HUB_CORE", str(ROOT))
    monkeypatch.setitem(sys.modules, "hermes_constants", SimpleNamespace(get_hermes_home=lambda: tmp_path))
    tools = {}
    plugin = ROOT / "profile/plugins/hub-meetings/__init__.py"
    runpy.run_path(str(plugin))["register"](SimpleNamespace(register_tool=lambda **kw: tools.update({kw["name"]: kw})))
    sync = tools["meeting_sync"]["handler"]

    assert not json.loads(sync({"action": "fetch", "source_ids": ["meeting:unexpected"]}))["success"]
    assert not trace.exists()
    assert json.loads(sync({"action": "fetch"})) == {"success": True, "output": ""}
    calls = trace.read_bytes()
    source = f"meeting:{sample['id']}"
    result = json.loads(sync({"action": "status", "source_ids": [source]}))
    assert result["success"] is True
    status = json.loads(result["output"])
    assert status["due"] == 1
    (receipt,) = status["receipts"]
    assert receipt["source_id"] == source and receipt["state"] == "due"
    attendees = read_header(configured.root / receipt["path"])["attendees"]
    assert next(attendee for attendee in attendees if attendee["label"] == "Elm Invite")["slug"] == "elm-invite"
    assert trace.read_bytes() == calls
    fake_hermes(tmp_path, monkeypatch, [], error="gateway-attach-failed")
    assert json.loads(sync({"action": "fetch"})) == {
        "success": False,
        "reason": "wispr-fetch: Wispr gateway-attach-failed; fetching stopped for this run",
    }


@pytest.mark.parametrize(
    ("args", "code", "stdout"),
    [
        ((), 0, ""),
        (("--since", "2026-10-29"), 1, "wispr-fetch: another meeting fetch holds the lock\n"),
    ],
    ids=["scheduled", "manual"],
)
def test_job_with_held_fetch_lock(
    configured: Settings,
    settings_path: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    args: tuple[str, ...],
    code: int,
    stdout: str,
) -> None:
    trace = fake_hermes(tmp_path, monkeypatch, [])
    capsys.readouterr()
    with (configured.state / "meetings-fetch.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        assert capture(settings_path, *args) == code
    assert capsys.readouterr() == (stdout, "")
    assert not trace.exists()


@pytest.mark.parametrize(
    ("previous_cursor", "later_failure"),
    [(False, False), (True, False), (True, True)],
    ids=["first-fetch", "catch-up", "catch-up-partial-failure"],
)
def test_rolling_fetch_offers_new_captures_older_than_the_offer_window(
    configured: Settings,
    settings_path: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    previous_cursor: bool,
    later_failure: bool,
) -> None:
    old = datetime.now(UTC) - timedelta(days=15)
    if previous_cursor:
        seed_cursor(configured, {"cursor": (old - timedelta(days=2)).isoformat()})
    day = old.astimezone(config(configured).timezone)
    committed_fixture(
        configured, f"raw/imported/{day:%Y/%m/%d}/unrelated.md", "meeting_id: unrelated\ntitle: Unrelated"
    )
    sample = {**json.loads(SAMPLE.read_text()), "start": old.isoformat(), "modified_at": old.isoformat()}
    if later_failure:
        second = {
            **sample,
            "id": "00000000-0000-4000-8000-000000000012",
            "start": (old + timedelta(hours=1)).isoformat(),
        }
        fake_hermes(tmp_path, monkeypatch, [sample, second], error="gateway-attach-failed", error_meeting=second["id"])
    else:
        fake_hermes(tmp_path, monkeypatch, [sample])

    assert capture(settings_path) == int(later_failure)
    expected = "wispr-fetch: Wispr gateway-attach-failed; fetching stopped for this run\n" if later_failure else ""
    assert capsys.readouterr() == (expected, "")
    state = json.loads((configured.root / config(configured).cursor).read_text())
    stem = state["meetings"][sample["id"]]["path"]
    status = meeting_status(configured.state, [f"meeting:{sample['id']}"])
    assert status["due"] == 1
    assert status["receipts"][0]["path"] == f"raw/calls/{stem}-transcript.md"


def test_owner_alias_from_wispr_or_calendar_cannot_set_scope(
    configured: Settings, settings_path: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    alias = "owner@private.example"
    owner_addresses = 'own_addresses = ["avery.example@example.com"]'
    settings_path.write_text(settings_path.read_text().replace(owner_addresses, f'own_addresses = ["{alias}"]'))
    add_subject(configured, "Owner Example", "person", "scope-a", (f"email:{alias}",), org="private")
    sample = {**json.loads(SAMPLE.read_text()), "attendees": [{"name": "Owner Example", "email": alias.upper()}]}
    fake_hermes(tmp_path, monkeypatch, [sample])
    committed_fixture(
        configured,
        "raw/calendar/saved.md",
        f"title: {sample['title']}\nstart: {sample['start']}\norganizer:\n  email: {alias}",
    )

    assert capture(settings_path, *WINDOW) == 0
    with closing(queue.open_db(configured, readonly=True)) as db:
        (row,) = queue.due(db, 10, family="meeting")
    assert row.keys == ()
    assert row.scope == "shared"


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        ("gateway-attach-failed", "Wispr gateway-attach-failed"),
        ("auth-required", "Wispr authorization required. Run `hermes -p owning-gateway mcp login wispr`"),
    ],
)
def test_first_fetch_failure_is_reported_and_existing_pages_are_offered(
    configured: Settings,
    settings_path: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    code: str,
    expected: str,
) -> None:
    fake_hermes(tmp_path, monkeypatch, [], error=code)
    committed_fixture(configured, "raw/imported/2026/10/29/saved.md", "meeting_id: saved\ntitle: Saved note")
    assert capture(settings_path, "--since", "2026-10-29") == 1
    assert capsys.readouterr() == (f"wispr-fetch: {expected}; fetching stopped for this run\n", "")
    assert meeting_status(configured.state, ["meeting:saved"])["receipts"][0]["path"].endswith("saved.md")


def test_scheduled_search_alerts_on_a_repeat_and_recovery_resets_it(
    configured: Settings,
    settings_path: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    today = datetime.now(config(configured).timezone).date()
    committed_fixture(configured, f"raw/imported/{today:%Y/%m/%d}/saved.md", "meeting_id: saved")
    sequence = (
        ("gateway-attach-failed", 0, ""),
        ("gateway-attach-failed", 1, "wispr-fetch: Wispr gateway-attach-failed; fetching stopped for this run\n"),
        ("", 0, ""),
        ("gateway-attach-failed", 0, ""),
        ("", 0, ""),
        ("gateway-attach-failed", 0, ""),
    )
    for code, status, output in sequence:
        fake_hermes(tmp_path, monkeypatch, [], error=code)
        assert capture(settings_path) == status
        assert capsys.readouterr() == (output, "")
        assert meeting_status(configured.state, ["meeting:saved"])["due"] == 1


def test_scheduled_auth_failure_alerts_on_the_first_run(
    configured: Settings,
    settings_path: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_hermes(tmp_path, monkeypatch, [], error="auth-required")
    assert capture(settings_path) == 1
    assert "Wispr authorization required. Run `hermes -p owning-gateway mcp login wispr`" in capsys.readouterr().out


def test_scheduled_meeting_cursor_uses_the_launchd_row(
    configured: Settings,
    settings_path: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    extend(
        settings_path,
        """
[schedule]
label_prefix = "org.example"
profile = "example-hub"

[[schedule.jobs]]
name = "wispr"
cron = "*/15 * * * *"
command = ["hub-meetings.sh"]
credentials = false
""",
    )
    seed_cursor(configured, {"cursor": (datetime.now(UTC) - timedelta(hours=3)).isoformat()})
    fake_hermes(tmp_path, monkeypatch, [], error="gateway-attach-failed")
    assert capture(settings_path) == 1
    assert capsys.readouterr().out == f"{wispr_fetch.CURSOR_STALE_LINE}\n"


def test_scheduled_meeting_error_retries_quietly_once_then_holds(
    configured: Settings,
    settings_path: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    stamp = (datetime.now(UTC) - timedelta(hours=4)).isoformat()
    sample = {**json.loads(SAMPLE.read_text()), "start": stamp, "modified_at": stamp}
    trace = fake_hermes(tmp_path, monkeypatch, [sample], error="tool-error", error_meeting=sample["id"])
    for attempts in range(1, 5):
        assert capture(settings_path) == int(attempts > 1)
        output = capsys.readouterr().out
        if attempts == 1:
            assert output == ""
        elif attempts == 2:
            assert output == "wispr-fetch: a meeting fetch failed; it retries on the next run\n"
        else:
            (line,) = output.splitlines()
            assert "a meeting is held after 3 failed fetches" in line
    state = json.loads((configured.root / config(configured).cursor).read_text())
    assert state["fetch_failures"][sample["id"]]["attempts"] == 3
    assert trace.read_text().count('"get_meeting"') == 3


def test_fetch_and_offer_failures_each_print_one_line(
    configured: Settings,
    settings_path: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_hermes(tmp_path, monkeypatch, [], error="gateway-attach-failed")
    committed_fixture(configured, "raw/imported/2026/10/29/bad.md", "meeting_id: invalid id\ntitle: Bad id")
    assert capture(settings_path, *WINDOW) == 1
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 2
    assert "gateway-attach-failed" in lines[0]
    assert "meetings could not be queued" in lines[1]
    assert "cannot contain whitespace" in lines[1]


def test_refused_capture_is_quarantined_with_private_permissions(
    configured: Settings,
    settings_path: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    sample = {**json.loads(SAMPLE.read_text()), "summary": "fixture refused text"}
    fake_hermes(tmp_path, monkeypatch, [sample])
    assert capture(settings_path, *WINDOW) == 1
    assert capsys.readouterr() == ("wispr-fetch: quarantined=1\n", "")
    settings = config(configured)
    assert not (configured.root / settings.raw_tree).exists()
    state = json.loads((configured.root / settings.cursor).read_text())
    assert state["meetings"] == {}
    assert set(state["quarantined"]) == {sample["id"]}
    directory = settings.quarantine / sample["id"]
    assert S_IMODE(directory.stat().st_mode) == 0o700
    assert {S_IMODE(path.stat().st_mode) for path in directory.iterdir()} == {0o600}
    assert meeting_status(configured.state, [])["due"] == 0


def test_failed_quarantine_write_reports_one_problem_and_retries_after_repair(
    configured: Settings,
    settings_path: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    settings = config(configured)
    settings.quarantine.touch()
    old = (datetime.now(UTC) - timedelta(days=10)).isoformat()
    sample = {**json.loads(SAMPLE.read_text()), "summary": "fixture refused text", "start": old}
    seed_cursor(configured, {"cursor": old})
    trace = fake_hermes(tmp_path, monkeypatch, [sample])

    for _ in range(4):
        assert capture(settings_path) == 1
        assert capsys.readouterr() == ("wispr-fetch: could not write quarantine; capture will be retried\n", "")
        state = json.loads((configured.root / settings.cursor).read_text())
        assert state.get("quarantined", {}) == {}
        assert state.get("meetings", {}) == {}
        assert state.get("fetch_failures", {}) == {}
        assert datetime.fromisoformat(state["cursor"]) == datetime.fromisoformat(sample["start"])
    settings.quarantine.unlink()
    assert capture(settings_path) == 1
    assert capsys.readouterr() == ("wispr-fetch: quarantined=1\n", "")
    state = json.loads((configured.root / settings.cursor).read_text())
    assert sample["id"] in state["quarantined"]
    assert trace.read_text().count("get_meeting_participants_enriched") == 5


def snapshot(path: Path) -> dict[str, bytes]:
    return {file.relative_to(path).as_posix(): file.read_bytes() for file in path.rglob("*") if file.is_file()}


def test_profile_entry_dry_run_leaves_a_scratch_copy_unchanged(
    configured: Settings,
    settings_path: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = config(configured)
    seed_cursor(configured, {"cursor": "2026-10-28T00:00:00Z"})
    committed_fixture(configured, "raw/imported/2026/10/29/saved.md", "meeting_id: saved\ntitle: Saved")
    vault = shutil.copytree(configured.root, tmp_path / "copy-vault")
    state = shutil.copytree(configured.state, tmp_path / "copy-state")
    scratch_settings = tmp_path / "copy.toml"
    scratch_settings.write_text(
        settings_path.read_text().replace(str(configured.root), str(vault)).replace(str(configured.state), str(state))
    )
    trace = fake_hermes(tmp_path, monkeypatch, [json.loads(SAMPLE.read_text())])
    before = snapshot(vault), snapshot(state)

    result = subprocess.run(
        [str(ROOT / "profile/scripts/hub-meetings.sh"), "--settings", str(scratch_settings), "--dry-run", *WINDOW],
        env={**os.environ, "HUB_CORE": str(ROOT)},
        capture_output=True,
        text=True,
        check=False,
    )
    assert (result.returncode, result.stdout, result.stderr) == (0, "", "")
    assert (snapshot(vault), snapshot(state)) == before
    assert not settings.quarantine.exists()
    assert "get_meeting_participants_enriched" in trace.read_text()


def test_meetings_setting_defaults_to_the_wispr_paths_and_hub_timezone(settings_path: Path, tmp_path: Path) -> None:
    assert load(settings_path).meetings is None
    extend(settings_path, f'\n[meetings]\nwispr_profile = "gateway"\nquarantine = "{tmp_path / "held"}"\n')
    settings = load(settings_path)
    assert settings.meetings == Meetings(
        "gateway",
        "raw/wispr",
        "_meta/state/wispr-sync.json",
        (tmp_path / "held").resolve(),
        ("raw/wispr",),
        None,
        settings.timezone,
    )
    assert "meetings" not in settings.extra


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("wispr_profile", '"../gateway"'),
        ("raw_tree", '"/outside"'),
        ("cursor", '"../cursor.json"'),
        ("cursor", '"raw/wispr/other.json"'),
        ("cursor", '".git/other.json"'),
        ("quarantine", '"relative"'),
        ("offer_trees", '["raw/wispr", 3]'),
        ("offer_trees", "[]"),
        ("calendar_tree", '"../calendar"'),
        ("timezone", '"America/Unknown"'),
        ("legacy_slugs", '"true"'),
        ("unexpected", "true"),
    ],
)
def test_invalid_meetings_settings(settings_path: Path, tmp_path: Path, field: str, value: str) -> None:
    defaults = {"wispr_profile": '"gateway"', "quarantine": json.dumps(str(tmp_path / "quarantine"))}
    defaults[field] = value
    extend(settings_path, "\n[meetings]\n" + "".join(f"{k} = {v}\n" for k, v in defaults.items()))
    with pytest.raises(SettingsError, match=rf"meetings\.{field}"):
        load(settings_path)


def test_meetings_cursor_refuses_an_existing_directory(hub: Settings, settings_path: Path, tmp_path: Path) -> None:
    (hub.root / "_meta/state").mkdir(parents=True)
    extend(settings_path, f'\n[meetings]\nwispr_profile = "gateway"\nquarantine = "{tmp_path / "held"}"\n')
    extend(settings_path, 'cursor = "_meta/state"\n')
    with pytest.raises(SettingsError, match=r"meetings\.cursor: .*file"):
        load(settings_path)
