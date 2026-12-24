from __future__ import annotations

import json
import re
import shlex
from contextlib import closing
from datetime import datetime
from pathlib import Path

import pytest
from requests import PreparedRequest, Response, Session
from requests.exceptions import ConnectionError
from test_openlist import configure

from hubcore import list_to_sheet, openlist, queue
from hubcore.settings import Settings, load

REPO = Path(__file__).resolve().parents[1]
NOW = datetime.fromisoformat("2026-01-10T11:00Z")
VALUES_URL = "https://sheets.googleapis.com/v4/spreadsheets/fixture/values/"


class FakeSheet(Session):
    def __init__(self) -> None:
        super().__init__()
        self.trust_env = False
        self.requests: list[PreparedRequest] = []
        self.rows: list[list[str]] = []
        self.errors: dict[str, tuple[int, str] | Exception] = {}
        self.credential_paths: list[Path] = []

    def send(self, request: PreparedRequest, **kwargs) -> Response:
        self.requests.append(request)
        result = self.errors.get(request.method or "")
        if isinstance(result, Exception):
            raise result
        status, body = result or (200, json.dumps({"values": self.rows} if request.method == "GET" else {}))
        response = Response()
        response.status_code = status
        response.encoding = "utf-8"
        response._content = body.encode()
        return response


@pytest.fixture
def sheet(monkeypatch: pytest.MonkeyPatch) -> FakeSheet:
    fake = FakeSheet()
    loaded = object()

    def load_credentials(path: Path) -> object:
        fake.credential_paths.append(path)
        return loaded

    def authorize(credentials: object) -> FakeSheet:
        assert credentials is loaded
        return fake

    monkeypatch.setattr(list_to_sheet.Credentials, "from_authorized_user_file", load_credentials)
    monkeypatch.setattr(list_to_sheet, "AuthorizedSession", authorize)
    return fake


@pytest.fixture
def tracker(hub: Settings, settings_path: Path) -> Settings:
    configure(settings_path)
    return load(settings_path)


def tracker_args(settings_path: Path) -> list[str]:
    return [
        "--settings",
        str(settings_path),
        "--list",
        "Team",
        "--sheet-id",
        "fixture",
        "--tab",
        "Sam's tracker",
        "--id-column",
        "A",
        "--status-column",
        "C",
        "--last-status-column",
        "D",
        "--credentials",
        "/unused/google.json",
    ]


def test_sync_writes_literal_status_pairs_in_one_sparse_update(tracker: Settings, settings_path: Path) -> None:
    with closing(queue.open_db(tracker)) as db:
        one, _ = openlist.add(tracker, db, "owes", "Send the form.", now=NOW, lists=("Team",))
        two, _ = openlist.add(tracker, db, "owes", "Send the budget.", now=NOW, lists=("Team",))
        three, _ = openlist.add(tracker, db, "owes", "Send the receipt.", now=NOW, lists=("Team",))
        assert openlist.look(
            tracker, db, one, "settled", now=NOW, where="Inbox", quote="Received.", proves="=literal proof"
        )
        assert openlist.look(tracker, db, three, "settled", now=NOW, where="Inbox", quote="Received.", proves="Same")

    sheet = FakeSheet()
    sheet.rows = [
        ["last status", "id", "notes", "status"],
        ["Old", one, "leave this", "Old"],
        ["Old", one, "leave this", "Manual"],
        ["Old", "", "leave this"],
        ["Old", "foreign", "leave this"],
        ["Same", three, "leave this", "Same"],
        ["Old", two, "leave this", "Old"],
        ["Old", one],
    ]
    notices = list_to_sheet.sync(
        settings=settings_path,
        list_name="Team",
        sheet_id="fixture",
        tab="Sam's tracker",
        id_column="AB",
        status_column="AD",
        last_status_column="aa",
        credentials="/unused/google.json",
        session=sheet,
    )
    assert notices[-1] == "Wrote 2 rows. Left 1 row with manual statuses."
    read, write = sheet.requests
    assert (read.method, read.url) == ("GET", VALUES_URL + "%27Sam%27%27s%20tracker%27%21AA1%3AAD")
    assert (write.method, write.url) == (
        "PUT",
        VALUES_URL + "%27Sam%27%27s%20tracker%27%21AA2%3AAD8?valueInputOption=RAW",
    )
    assert isinstance(write.body, bytes)
    assert json.loads(write.body) == {
        "values": [
            ["=literal proof", None, None, "=literal proof"],
            *([[None] * 4] * 5),
            ["=literal proof", None, None, "=literal proof"],
        ],
    }


def test_documented_writer_command_previews_then_syncs_the_hub_without_hub_on_path(
    tracker: Settings,
    settings_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    sheet: FakeSheet,
) -> None:
    with closing(queue.open_db(tracker)) as db:
        line_id, _ = openlist.add(tracker, db, "owes", "Send the form.", now=NOW, lists=("Team",))
        assert openlist.look(
            tracker, db, line_id, "settled", now=NOW, where="Inbox", quote="We're done.", proves="Delivered"
        )
    capsys.readouterr()
    monkeypatch.setenv("PATH", str(settings_path.parent))

    readme = (REPO / "docs/manual.md").read_text(encoding="utf-8")
    documented = re.search(r"^python -m hubcore.list_to_sheet ((?:.*\\\n)*.*)$", readme, re.M)
    assert documented is not None
    replacements = {
        "/path/to/hub.toml": str(settings_path),
        "garden": "Team",
        "/path/to/sheets.json": "/unused/google.json",
        "Garden": "Status",
        "SHEET_ID": "fixture",
    }
    args = [replacements.get(word, word) for word in shlex.split(documented[1].replace("\\\n", " "))]
    args.remove("--dry-run")
    sheet.rows = [["ID", "Notes", "Status", "Last"], [line_id]]

    assert list_to_sheet.main([*args, "--dry-run"]) == 0
    assert capsys.readouterr().out.splitlines() == [
        f'would write: row 2, line {line_id}: "Delivered"',
        "Would write 1 row. Left 0 rows with manual statuses.",
    ]
    assert [request.method for request in sheet.requests] == ["GET"]

    assert list_to_sheet.main(args) == 0
    assert capsys.readouterr().out == "Wrote 1 row. Left 0 rows with manual statuses.\n"
    assert isinstance(sheet.requests[-1].body, bytes)
    assert json.loads(sheet.requests[-1].body) == {"values": [["Delivered", "Delivered"]]}
    sheet.rows = [[], [line_id, "note", "Delivered", "Delivered"]]
    assert list_to_sheet.main(args) == 0
    assert capsys.readouterr().out == "Wrote 0 rows. Left 0 rows with manual statuses.\n"
    assert [request.method for request in sheet.requests] == ["GET", "GET", "PUT", "GET"]
    assert sheet.credential_paths == [Path("/unused/google.json")] * 3


def test_sync_falls_back_to_quotes_and_rules_for_looks_without_proves(
    tracker: Settings, settings_path: Path, sheet: FakeSheet, capsys: pytest.CaptureFixture[str]
) -> None:
    with closing(queue.open_db(tracker)) as db:
        settled, _ = openlist.add(tracker, db, "owes", "Send the form.", now=NOW, lists=("Team",))
        let_go, _ = openlist.add(tracker, db, "owes", "Send another copy.", now=NOW, lists=("Team",))
        reopened, _ = openlist.add(tracker, db, "owes", "Send the budget.", now=NOW, lists=("Team",))
        assert openlist.look(tracker, db, settled, "settled", now=NOW, where="Inbox", quote="Form received.")
        assert openlist.look(tracker, db, let_go, "let_go", now=NOW, where="", rule="Skip duplicate requests.")
        assert openlist.mark(tracker, db, reopened, "close", now=NOW)
        assert openlist.mark(tracker, db, reopened, "reopen", now=NOW, said="The budget still needs to go.")

    sheet.rows = [[line_id, "", "Old", "Old"] for line_id in (settled, let_go, reopened)]
    assert list_to_sheet.main(tracker_args(settings_path)) == 0
    assert "Wrote 3 rows" in capsys.readouterr().out
    assert isinstance(sheet.requests[-1].body, bytes)
    assert json.loads(sheet.requests[-1].body) == {
        "values": [
            ["Form received."] * 2,
            ["Skip duplicate requests."] * 2,
            ["The budget still needs to go."] * 2,
        ],
    }


def test_writer_names_a_hub_read_error_before_contacting_sheets(
    settings_path: Path, sheet: FakeSheet, capsys: pytest.CaptureFixture[str]
) -> None:
    missing = settings_path.with_name("missing.toml")
    assert list_to_sheet.main(tracker_args(missing)) == 1
    output = capsys.readouterr()
    assert output.out == ""
    assert "reading the hub" in output.err and "No such file" in output.err and str(missing) in output.err
    assert sheet.requests == []


@pytest.mark.parametrize(
    "method,error,step,cause",
    [
        ("GET", (403, "permission denied " + "x" * 300 + "omitted"), "reading the sheet", "HTTP 403"),
        ("PUT", (429, "quota exceeded " + "x" * 300 + "omitted"), "updating the sheet", "HTTP 429"),
        ("GET", (200, "{invalid JSON}"), "reading the sheet", "Expecting property name"),
        ("PUT", ConnectionError("connection reset"), "updating the sheet", "connection reset"),
    ],
)
def test_writer_names_the_sheet_failure_step_and_cause(
    method: str,
    error: tuple[int, str] | Exception,
    step: str,
    cause: str,
    tracker: Settings,
    settings_path: Path,
    sheet: FakeSheet,
    capsys: pytest.CaptureFixture[str],
) -> None:
    with closing(queue.open_db(tracker)) as db:
        line_id, _ = openlist.add(tracker, db, "owes", "Send the form.", now=NOW, lists=("Team",))
        assert openlist.look(tracker, db, line_id, "settled", now=NOW, where="Inbox", quote="Delivered.")
    sheet.rows = [[line_id]]
    sheet.errors[method] = error
    capsys.readouterr()

    assert list_to_sheet.main(tracker_args(settings_path)) == 1
    output = capsys.readouterr()
    assert output.out == ""
    assert step in output.err and cause in output.err
    if isinstance(error, tuple) and error[0] >= 400:
        assert output.err.rstrip().endswith(error[1][:300])
    assert [request.method for request in sheet.requests] == (["GET"] if method == "GET" else ["GET", "PUT"])


@pytest.mark.parametrize("dry_run", [False, True])
def test_writer_flags_missing_ids_but_accepts_a_match_without_a_look(
    dry_run: bool, tracker: Settings, settings_path: Path, sheet: FakeSheet, capsys: pytest.CaptureFixture[str]
) -> None:
    with closing(queue.open_db(tracker)) as db:
        line_id, _ = openlist.add(tracker, db, "owes", "Send the form.", now=NOW, lists=("Team",))
    capsys.readouterr()

    args = tracker_args(settings_path)
    if dry_run:
        args.append("--dry-run")
    sheet.rows = [["ID", "Notes", "Status"], ["foreign", "", "Existing"]]
    assert list_to_sheet.main(args) == 1
    assert "no sheet row carries an ID from list 'Team' in column A" in capsys.readouterr().err

    sheet.rows.append([line_id, "", "Existing", "Existing"])
    assert list_to_sheet.main(args) == 0
    assert "0 rows" in capsys.readouterr().out
    assert [request.method for request in sheet.requests] == ["GET", "GET"]
