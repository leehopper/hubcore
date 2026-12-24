from __future__ import annotations

import hashlib
import json
import subprocess
import tomllib
from collections.abc import Mapping, Sequence
from contextlib import closing, nullcontext, redirect_stderr, redirect_stdout
from dataclasses import dataclass, field
from datetime import datetime
from io import BytesIO, StringIO
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from google.oauth2.credentials import Credentials
from test_hub import state_snapshot
from urllib3.connection import HTTPSConnection
from urllib3.response import HTTPResponse

from hubcore import queue
from hubcore.layout import subjects
from hubcore.people import Offer, Offered, offer_people
from hubcore.publish import git
from hubcore.scope import add_subject
from hubcore.settings import Settings, load
from hubhost import calendar_job, google, offers, people_pass
from hubhost.cli import main as hub_main
from hubhost.hub_thread import read_header
from hubhost.process import CommandResult

EVENT_ID = "abc123_20261117T140000Z"
FILE = f"raw/calendar/2026/11/17/{EVENT_ID}.md"
MARKER = "calendar-fixture-scan-marker"
PAT = {"email": "pat@museum.example", "displayName": "Pat Field", "responseStatus": "accepted"}
OWNER = {"email": "owner@example.com", "displayName": "Owner Name", "responseStatus": "accepted", "self": True}


def event(**changes: object) -> dict:
    return {
        "id": EVENT_ID,
        "status": "confirmed",
        "summary": "Release planning",
        "start": {"dateTime": "2026-11-17T09:00:00-05:00", "timeZone": "America/New_York"},
        "end": {"dateTime": "2026-11-17T09:30:00-05:00", "timeZone": "America/New_York"},
        "organizer": {"email": "owner@example.com"},
        "attendees": [PAT, OWNER],
        "htmlLink": "https://www.google.com/calendar/event?eid=x",
        "etag": '"1"',
        "updated": "2026-11-10T00:00:00Z",
        **changes,
    }


def occurrence(day: int, **changes: object) -> dict:
    start = {"dateTime": f"2026-11-{day:02}T09:00:00-05:00"}
    return event(
        **{
            "id": f"weekly_202611{day:02}",
            "recurringEventId": "weekly" if day < 20 else "weekly_R20261120T140000",
            "start": start,
            "end": start,
            "description": "Agenda: release status",
            **changes,
        }
    )


@dataclass
class Calendar:
    settings: Settings
    path: Path
    caps: pytest.CaptureFixture[str]
    events: tuple[dict, ...] = ()
    query: list[str] = field(default_factory=list)
    source_rows: list[dict] = field(default_factory=list)
    people: list[Offer] = field(default_factory=list)
    requests: list[str] = field(default_factory=list)
    fail_enqueue: bool = False
    fail_people: bool = False

    def run(self, *events: dict, flags: Sequence[str] = (), status: int = 0) -> str:
        self.events = events
        self.query.clear()
        self.source_rows.clear()
        self.people.clear()
        self.caps.readouterr()
        assert calendar_job.main(list(flags)) == status
        captured = self.caps.readouterr()
        assert not captured.err
        if status == 0 and "--dry-run" not in flags:
            assert not captured.out
        return captured.out

    def filed(self, relative: str = FILE, *, queued: bool = True) -> bytes:
        page = (self.settings.root / relative).read_bytes()
        source_id = f"calendar:{Path(relative).stem}"
        assert read_header(self.settings.root / relative)["source_id"] == source_id
        committed = subprocess.check_output(["git", "-C", self.settings.root, "show", f"HEAD:{relative}"])
        assert page == committed
        fingerprint = hashlib.sha256(page).hexdigest()[:16]
        with closing(queue.open_db(self.settings, readonly=True)) as db:
            receipt = queue.get(db, source_id, fingerprint)
        if queued:
            assert receipt is not None
            assert (receipt.family, receipt.path, receipt.fingerprint) == ("calendar", relative, fingerprint)
        else:
            assert receipt is None
        return page

    def offer_names(self) -> dict[str, str]:
        return {offer.name: offer.keys[0] for offer in self.people if offer.source == "calendar"}

    def seen(self) -> list[str]:
        with closing(queue.open_db(self.settings, readonly=True)) as db:
            return queue.seen_ids(db, "calendar:")


class FrozenDateTime(datetime):
    @classmethod
    def now(cls, tz=None):
        return datetime(2026, 11, 17, 12, tzinfo=tz)


@pytest.fixture
def calendar(
    settings_path: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> Calendar:
    original = settings_path.read_text(encoding="utf-8")
    settings_path.write_text(
        original.replace('timezone = "Etc/UTC"', 'timezone = "America/New_York"').replace(
            'names = ["scope-a", "scope-b"]', 'names = ["orchard", "museum"]'
        )
        + '\n[mail]\nown_org = "fernhill"\nown_domains = ["example.com"]\nown_addresses = ["owner@example.com"]\n'
        + f'\n[capture]\nmake_people = true\n\n[calendar]\ncredentials = "{tmp_path / "unused.json"}"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("HUB_SETTINGS", str(settings_path))
    monkeypatch.setattr(calendar_job, "datetime", FrozenDateTime)
    assert hub_main(["--settings", str(settings_path), "init"]) == 0
    settings = load(settings_path)
    case = Calendar(settings, settings_path, capsys)

    def google_get(url: str, _session: object, *, timeout: float) -> bytes:
        assert timeout == google.HTTP_TIMEOUT
        case.query.append(url)
        return json.dumps({"items": case.events}).encode()

    def google_session(path: Path):
        case.requests.append(str(path))
        return nullcontext(None)

    def run_core(command: Sequence[str], *_args: object) -> CommandResult:
        assert command[3] in ("seen", "enqueue")
        if command[3] == "enqueue":
            case.source_rows.extend(json.loads(line) for line in Path(command[5]).read_text().splitlines())
            if case.fail_enqueue:
                return CommandResult("", "fixture queue failure", 1, 0)
        with redirect_stdout(StringIO()) as stdout, redirect_stderr(StringIO()) as stderr:
            status = hub_main(list(command[1:]))
        return CommandResult(stdout.getvalue(), stderr.getvalue(), status, 0)

    def trace_people(settings: Settings, proposals: Sequence[Offer], **kwargs) -> list[Offered]:
        case.people.extend(proposals)
        if case.fail_people and proposals:
            return [Offered("write_failed", detail="fixture people failure")]
        return offer_people(settings, proposals, **kwargs)

    monkeypatch.setattr(calendar_job, "get_bytes", google_get)
    monkeypatch.setattr(calendar_job, "google_session", google_session)
    monkeypatch.setattr(calendar_job, "run_process", run_core)
    monkeypatch.setattr(offers, "run_process", run_core)
    monkeypatch.setattr(people_pass, "offer_people", trace_people)
    return case


def scan_rule(calendar: Calendar) -> None:
    root = calendar.settings.root
    (root / ".gitleaks.toml").write_text(
        f'[[rules]]\nid = "fixture"\ndescription = "Fixture scan"\nregex = {json.dumps(MARKER)}\n', encoding="utf-8"
    )
    git(calendar.settings, "add", ".gitleaks.toml")
    git(calendar.settings, "commit", "-m", "fixture scan rule")


def test_unchanged_event_and_move_keep_legacy_bytes_id_and_path(calendar: Calendar) -> None:
    calendar.run(event())
    before = calendar.filed()
    assert hashlib.sha256(before).hexdigest()[:16] == "b8da498a13c469dc"  # The rendered page is stable
    assert calendar.offer_names() == {"Pat Field": "email:pat@museum.example"}
    assert [p.title for p in subjects(calendar.settings).values() if p.type == "person"] == ["Pat Field"]
    head = git(calendar.settings, "rev-parse", "HEAD")
    calendar.run(event(etag='"2"', updated="2026-11-11T00:00:00Z"))
    assert calendar.filed() == before
    assert git(calendar.settings, "rev-parse", "HEAD") == head

    moved = event(start={"dateTime": "2026-11-18T14:00:00-05:00"}, end={"dateTime": "2026-11-18T14:30:00-05:00"})
    calendar.run(moved)
    assert calendar.filed() == (
        before.replace(b"2026-11-17T09:00:00-05:00", b"2026-11-18T14:00:00-05:00").replace(
            b"2026-11-17T09:30:00-05:00", b"2026-11-18T14:30:00-05:00"
        )
    )
    assert not (calendar.settings.root / "raw/calendar/2026/11/18").exists()
    assert calendar.offer_names() == {"Pat Field": "email:pat@museum.example"}
    assert calendar.seen() == [f"calendar:{EVENT_ID}"]
    assert "date: 2026-11-18" in calendar.source_rows[0]["context"]


@pytest.mark.parametrize("bare", [False, True])
def test_cancellation_keeps_filed_fields_and_carries_no_people(calendar: Calendar, bare: bool) -> None:
    original = event(description="Agenda: cutover")
    calendar.run(original)
    before = calendar.filed()
    cancelled = (
        {"id": EVENT_ID, "originalStartTime": original["start"], "status": "cancelled"}
        if bare
        else {**original, "status": "cancelled"}
    )
    calendar.run(cancelled)
    assert calendar.filed() == before.replace(b"status: confirmed", b"status: cancelled").replace(
        b"Status: confirmed", b"Status: cancelled"
    )
    assert calendar.seen() == [f"calendar:{EVENT_ID}"]
    assert not calendar.people
    head = git(calendar.settings, "rev-parse", "HEAD")
    calendar.run(cancelled)
    assert git(calendar.settings, "rev-parse", "HEAD") == head


def test_id_only_cancellations_update_held_events_and_skip_unknown_ones(calendar: Calendar) -> None:
    calendar.run(event(description="Agenda: cutover"))
    before = calendar.filed()
    held = {"id": EVENT_ID, "status": "cancelled"}
    unknown = {"id": "never-filed", "status": "cancelled"}

    calendar.run(held, unknown)
    assert calendar.filed() == before.replace(b"status: confirmed", b"status: cancelled").replace(
        b"Status: confirmed", b"Status: cancelled"
    )
    assert calendar.seen() == [f"calendar:{EVENT_ID}"]
    assert [row["source_id"] for row in calendar.source_rows] == [f"calendar:{EVENT_ID}"]
    assert not calendar.people
    assert not list(calendar.settings.root.rglob("never-filed.md"))
    head = git(calendar.settings, "rev-parse", "HEAD")
    calendar.run(held, unknown)
    assert git(calendar.settings, "rev-parse", "HEAD") == head


@pytest.mark.parametrize(
    ("change", "quote"),
    [
        ({"status": "cancelled"}, "status: cancelled"),
        ({"start": {"dateTime": "2026-11-17T14:00:00-05:00"}}, "Start: 2026-11-17T14:00:00-05:00"),
        ({"start": {"date": "2026-11-18"}}, "Start: 2026-11-18"),
    ],
)
def test_field_only_change_lands_on_first_processing(calendar: Calendar, change: dict, quote: str) -> None:
    from test_librarian import call, model, prompts, state

    from hubcore.health import check
    from hubcore.records import parse, record_files

    description = "Pat will deliver the seed checklist on Friday."
    calendar.run(event(description=description))
    log = model(
        calendar.path,
        "reply = dict(outcome='skip', skip_reason='routine scheduling', records=[]) "
        "if '===== NEW:' not in prompt else dict(outcome='records', records=["
        f"dict(subject=uid('museum'), topic='Seed sorting', date='2026-11-17', kind='status', "
        f"quote={quote!r}, statement='Seed schedule changed.')])",
    )
    assert call(calendar.path, "intake") == 0
    calendar.run(event(description=description, **change))
    before = calendar.filed()
    assert description.encode() in before
    assert call(calendar.path, "intake") == 0
    with closing(queue.open_db(calendar.settings)) as db:
        source = queue.get(db, f"calendar:{EVENT_ID}", queue.content_version(before))
        assert source is not None
        assert not queue.attention_ids(db)
        assert not {p.code for p in check(calendar.settings, db, datetime.now(source.seen_at.tzinfo))} & {
            "attention",
            "overdue",
        }
    settled = state(calendar.settings, source)
    assert (settled.state, settled.attempts) == ("landed", 0)
    assert len(prompts(log)) == 2
    assert "===== NEW:" in prompts(log)[-1]
    assert calendar.filed() == before
    records = [
        parse(line, path.parent.parent.name)
        for path in record_files(calendar.settings)
        for line in path.read_text().splitlines()
    ]
    assert any(record and record.quote == quote for record in records)
    assert call(calendar.path, "intake") == 0
    assert len(prompts(log)) == 2


def test_paginated_listing_gets_cancellations_and_the_default_window(calendar: Calendar, monkeypatch) -> None:
    urls = []

    def get(url: str, *_args, **_kwargs):
        urls.append(urlsplit(url))
        if "pageToken" not in parse_qs(urls[-1].query):
            return json.dumps({"items": [event()], "nextPageToken": "next+page"}).encode()
        return json.dumps({"items": [event(id="b", status="cancelled")]}).encode()

    monkeypatch.setattr(calendar_job, "get_bytes", get)
    calendar.run()
    first, second = (parse_qs(url.query) for url in urls)
    assert all(url.path == "/calendar/v3/calendars/primary/events" for url in urls)
    assert calendar.requests == [str(calendar.path.parent / "unused.json")]
    assert first == {
        "timeMin": ["2026-11-10T00:00:00-05:00"],
        "timeMax": ["2026-12-02T00:00:00-05:00"],
        "showDeleted": ["true"],
        "singleEvents": ["true"],
        "maxResults": ["250"],
    }
    assert second == {**first, "pageToken": ["next+page"]}
    assert calendar.seen() == [f"calendar:{EVENT_ID}", "calendar:b"]


def test_dry_run_refreshes_the_configured_account_without_writing(calendar: Calendar, monkeypatch) -> None:
    original_session = google.google_session
    original_get = google.get_bytes
    credentials = Credentials(
        "fixture-access",
        refresh_token="fixture-refresh",
        token_uri="https://oauth2.googleapis.com/token",
        client_id="fixture-client",
        client_secret="fixture-secret",
    )
    monkeypatch.setattr(calendar_job, "google_session", original_session)
    monkeypatch.setattr(calendar_job, "get_bytes", original_get)
    with calendar.path.open("a", encoding="utf-8") as stream:
        stream.write(
            'calendar_id = "team+calendar@example.com"\ndays_back = 2\ndays_ahead = 3\nraw_tree = "other/events"\n'
        )
    loads = []

    def load_credential(path, scopes):
        loads.append((path, scopes))
        return credentials

    monkeypatch.setattr(Credentials, "from_authorized_user_file", load_credential)
    sleeps: list[float] = []
    monkeypatch.setattr(google.time, "sleep", sleeps.append)
    monkeypatch.setenv("NO_PROXY", "*")
    replies = []

    def reply(status: int, body: dict, **headers: str) -> None:
        data = json.dumps(body).encode()
        replies.append(
            HTTPResponse(
                body=BytesIO(data),
                status=status,
                headers={"Content-Length": str(len(data)), **headers},
                preload_content=False,
            )
        )

    def connect(connection: HTTPSConnection) -> None:
        connection.is_verified = True

    def request(
        connection: HTTPSConnection, method: str, url: str, *, headers: Mapping[str, str], body=None, **_options
    ) -> None:
        if method == "POST":
            assert (connection.host, url) == ("oauth2.googleapis.com", "/token")
            assert body and b"refresh_token=fixture-refresh" in body
            reply(200, {"access_token": "fixture-fresh", "expires_in": 3600})
            return
        assert (method, connection.host) == ("GET", "www.googleapis.com")
        endpoint = urlsplit(url)
        assert endpoint.path == "/calendar/v3/calendars/team%2Bcalendar%40example.com/events"
        query = parse_qs(endpoint.query)
        assert query["timeMin"] == ["2026-11-15T00:00:00-05:00"]
        assert query["timeMax"] == ["2026-11-21T00:00:00-05:00"]
        if query.get("pageToken") == ["next+page"]:
            if headers["Authorization"] == "Bearer fixture-access":
                reply(401, {})
            elif not sleeps:
                assert headers["Authorization"] == "Bearer fixture-fresh"
                reply(429, {}, **{"Retry-After": "3"})
            else:
                reply(200, {"items": [event()]})
        else:
            assert headers["Authorization"] == "Bearer fixture-access"
            reply(200, {"nextPageToken": "next+page"})

    monkeypatch.setattr(HTTPSConnection, "connect", connect)
    monkeypatch.setattr(HTTPSConnection, "request", request)
    monkeypatch.setattr(HTTPSConnection, "getresponse", lambda _connection: replies.pop(0))
    head = git(calendar.settings, "rev-parse", "HEAD")
    state = state_snapshot(file for file in calendar.settings.state.iterdir() if file.is_file())
    out = calendar.run(flags=["--settings", str(calendar.path), "--dry-run"])
    assert loads == [(calendar.path.parent / "unused.json", ())]
    assert sleeps == [3]
    assert f"first written: {FILE.replace('raw/calendar', 'other/events')}" in out
    assert git(calendar.settings, "rev-parse", "HEAD") == head
    assert state_snapshot(file for file in calendar.settings.state.iterdir() if file.is_file()) == state
    assert not (calendar.settings.root / "other").exists()
    assert not calendar.people and not calendar.source_rows


def test_commits_and_withholds_a_flagged_description(calendar: Calendar) -> None:
    scan_rule(calendar)
    redacted = event(id="b", description=f"Agenda: {MARKER}")
    calendar.run(event(), redacted)
    page = calendar.filed("raw/calendar/2026/11/17/b.md")
    assert page.endswith(b"(The description is withheld: the vault's secret scan flags it.)\n")
    assert MARKER.encode() not in page
    assert git(calendar.settings, "status", "--short") == ""
    head = git(calendar.settings, "rev-parse", "HEAD")
    calendar.run(event(), redacted)
    assert git(calendar.settings, "rev-parse", "HEAD") == head
    calendar.run(event(location="Room 6"), redacted)
    assert git(calendar.settings, "log", "-1", "--format=%s") == "calendar-raw: 1 events"


def test_refused_header_keeps_old_bytes_and_never_supplies_evidence(calendar: Calendar) -> None:
    scan_rule(calendar)
    calendar.run(event())
    before = calendar.filed()
    refused = event(summary=MARKER, attendees=[OWNER, {**PAT, "email": "new@museum.example"}])
    new = {**refused, "id": "refused"}
    out = calendar.run(refused, new, event(id="other"), status=1)
    assert out.count("the secret scan flags its header") == 2
    assert calendar.filed() == before
    assert not (calendar.settings.root / "raw/calendar/2026/11/17/refused.md").exists()
    assert calendar.seen() == [f"calendar:{EVENT_ID}", "calendar:other"]
    assert calendar.offer_names() == {"Pat Field": "email:pat@museum.example"}
    assert calendar.filed("raw/calendar/2026/11/17/other.md") == before.replace(EVENT_ID.encode(), b"other")

    # With no successful occurrence in the listing, even the old held header supplies no people.
    calendar.run(refused, status=1)
    assert not calendar.people
    assert calendar.filed() == before


def test_offers_outside_party_keys_and_filters_owner_and_calendar_resources(calendar: Calendar) -> None:
    calendar.run(
        event(
            summary="Orchard plant review",
            organizer={"email": "c_abc@group.calendar.google.com", "displayName": "Group Calendar"},
            attendees=[
                PAT,
                {"email": "kim@orchard.example", "displayName": "Kim Lee", "responseStatus": "accepted"},
                {**OWNER, "email": "unconfigured@example.com", "displayName": "Owner Alias"},
                {"email": "owner@example.com", "displayName": "Personal Mail"},
                {"email": "other@example.com", "displayName": "Owner Name"},
                {"email": "singer.fixture@gmail.com", "responseStatus": "accepted"},
                {"email": "c_room@resource.calendar.google.com", "displayName": "Room Calendar", "resource": True},
            ],
        ),
    )
    calendar.filed()
    (row,) = calendar.source_rows
    assert sorted(row["keys"]) == [
        "domain:museum.example=museum",
        "domain:orchard.example=orchard",
        "name:orchard=orchard",
    ]
    assert row["context"] == (
        "kind: calendar event\ndate: 2026-11-17\ncaptured: 2026-11-17\ntitle: Orchard plant review\nstatus: confirmed"
    )
    assert calendar.offer_names() == {"Pat Field": "email:pat@museum.example", "Kim Lee": "email:kim@orchard.example"}
    assert {p.title for p in subjects(calendar.settings).values() if p.type == "person"} == {"Pat Field", "Kim Lee"}


def test_flagged_calendar_room_is_filed_but_never_offered_as_a_person(calendar: Calendar) -> None:
    room = {"email": "FERNS@example.com", "displayName": "Fern House", "responseStatus": "accepted"}
    listed = event(attendees=[OWNER, PAT, {**room, "resource": True}])

    calendar.run(listed)
    page = calendar.filed()
    assert b"- Fern House <FERNS@example.com>\n" in page
    assert b"resource:" not in page
    assert calendar.offer_names() == {"Pat Field": "email:pat@museum.example"}
    assert {p.title for p in subjects(calendar.settings).values() if p.type == "person"} == {"Pat Field"}

    calendar.run(listed)
    assert calendar.filed() == page
    assert calendar.offer_names() == {"Pat Field": "email:pat@museum.example"}

    # The live resource flag does not affect the stored version or its fingerprint.
    calendar.run(event(attendees=[OWNER, PAT, room]))
    assert calendar.filed() == page


def test_location_and_out_of_office_file_without_queue_offers(calendar: Calendar) -> None:
    calendar.run(
        event(id="wl", eventType="workingLocation"),
        event(id="ooo", eventType="outOfOffice"),
        event(id="cx", status="cancelled"),
    )
    calendar.filed("raw/calendar/2026/11/17/wl.md", queued=False)
    calendar.filed("raw/calendar/2026/11/17/ooo.md", queued=False)
    calendar.filed("raw/calendar/2026/11/17/cx.md")
    assert calendar.seen() == ["calendar:cx"]


def test_series_suppression_keeps_the_changed_attendee_on_a_repeat(calendar: Calendar) -> None:
    replacement = {"email": "robin@museum.example", "displayName": "Robin Field"}
    calendar.run(
        occurrence(17, attendees=[OWNER, replacement]),
        occurrence(10),
        occurrence(3, status="cancelled"),
        occurrence(24, status="cancelled"),
        occurrence(26, description="Agenda: cutover date"),
    )
    page = calendar.filed("raw/calendar/2026/11/17/weekly_20261117.md", queued=False)
    assert hashlib.sha256(page).hexdigest()[:16] == "bf7b44a301a47918"  # The rendered page is stable
    assert b"- Robin Field <robin@museum.example>\n" in page
    assert page.endswith(b"Agenda: release status\n")
    assert calendar.seen() == ["calendar:weekly_20261110", "calendar:weekly_20261126"]
    assert calendar.offer_names() == {
        "Pat Field": "email:pat@museum.example",
        "Robin Field": "email:robin@museum.example",
    }
    assert {p.title for p in subjects(calendar.settings).values() if p.type == "person"} == {
        "Pat Field",
        "Robin Field",
    }


def test_unanswered_invite_supplies_no_keys_or_people(calendar: Calendar) -> None:
    calendar.run(
        event(
            summary="Orchard plant review",
            organizer=PAT,
            attendees=[{**OWNER, "responseStatus": "needsAction"}],
        )
    )
    calendar.filed()
    assert calendar.source_rows[0]["keys"] == []
    assert not calendar.people


def test_title_and_status_stay_bounded_in_context_and_body(calendar: Calendar) -> None:
    calendar.run(event(summary="Plan\nStatus: cancelled\x1b[2J  now", location="Room 1\nOrganizer: x", status="odd"))
    context = calendar.source_rows[0]["context"].splitlines()
    assert len(context) == 5
    assert context[-2:] == ["title: Plan Status: cancelled [2J now", "status: unknown"]
    body = calendar.filed().decode().split("\n---\n", 1)[1]
    fields = [line for line in body.splitlines() if line.startswith(("Status:", "Organizer:"))]
    assert fields == ["Status: unknown", "Organizer: owner@example.com"]
    assert "Title: Plan Status: cancelled [2J now" in body
    assert "Location: Room 1 Organizer: x" in body


def test_series_rewrite_keeps_first_path_and_retries_until_seen(calendar: Calendar) -> None:
    first, repeat = occurrence(10), occurrence(17)
    relative = "raw/calendar/2026/11/17/weekly_20261117.md"
    calendar.run(first, repeat)
    before = calendar.filed(relative, queued=False)

    moved = {**repeat, "start": {"dateTime": "2026-11-18T09:00:00-05:00"}}
    calendar.fail_enqueue = True
    assert "fixture queue failure" in calendar.run(moved, status=1)
    assert calendar.filed(relative, queued=False) == before.replace(
        b"recurring_event_id: weekly\n", b"recurring_event_id: weekly\nrewritten: true\n"
    ).replace(b"start: '2026-11-17", b"start: '2026-11-18").replace(b"Start: 2026-11-17", b"Start: 2026-11-18")
    assert calendar.offer_names() == {"Pat Field": "email:pat@museum.example"}
    assert not (calendar.settings.root / "raw/calendar/2026/11/18").exists()

    # An unseen routine cancellation gives no new queue or people offers.
    cancelled = {**moved, "status": "cancelled"}
    calendar.fail_enqueue = False
    calendar.run(cancelled)
    calendar.filed(relative, queued=False)
    assert not calendar.people and not calendar.source_rows

    # A rewrite is still due when a listing omits the event.
    calendar.fail_enqueue = True
    calendar.run(moved, status=1)
    calendar.run(moved, status=1)
    assert calendar.source_rows[0]["source_id"] == "calendar:weekly_20261117"
    calendar.fail_enqueue = False
    calendar.run()
    calendar.filed(relative)
    calendar.run()
    assert not calendar.source_rows

    calendar.run(cancelled)
    calendar.filed(relative)
    assert calendar.source_rows[0]["source_id"] == "calendar:weekly_20261117"
    assert not calendar.people


def test_people_retry_on_unchanged_occurrence_in_lookup_only_mode(calendar: Calendar) -> None:
    original = calendar.path.read_text(encoding="utf-8")
    calendar.path.write_text(original.replace("make_people = true", "make_people = false"), encoding="utf-8")
    uid = add_subject(calendar.settings, "Pat Field", "person", "museum", ())
    guest = {"email": "guest@example.com", "displayName": "New Person"}
    listed = event(attendees=[OWNER, PAT, guest])
    calendar.fail_people = True
    assert "fixture people failure" in calendar.run(listed, status=1)
    page = calendar.filed()
    calendar.fail_people = False
    calendar.run(listed)
    assert calendar.filed() == page
    assert subjects(calendar.settings)[uid].keys == ("email:pat@museum.example",)
    assert not any(p.title == "New Person" for p in subjects(calendar.settings).values())


def test_advertised_calendar_entry_and_profile_launcher() -> None:
    checkout = Path(__file__).resolve().parents[1]
    project = tomllib.loads((checkout / "pyproject.toml").read_text())
    assert project["project"]["scripts"]["hub-calendar"] == "hubhost.calendar_job:main"
    script = checkout / "profile/scripts/hub-calendar.sh"
    assert script.stat().st_mode & 0o111
