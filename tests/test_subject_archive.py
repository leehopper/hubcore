from __future__ import annotations

import fcntl
import json
import sqlite3
from collections import Counter
from contextlib import closing
from pathlib import Path
from urllib.parse import quote

import pytest
from test_hub import SQLITE_SIDECAR_SUFFIXES, call, captured, commit_path, run_git
from test_hub import snapshot as snapshot_files
from test_people_pass import configure, contact, mail, pass_cli, snapshot
from test_retirement import configure as configure_retired_reader
from test_retirement import host_read, write

from hubcore import reader, retirement, subject_archive
from hubcore.layout import subjects
from hubcore.settings import Settings

KEYS = ("email:Speaker@Fernhill.Example", "contact:speaker")
TITLE = "Speaker 1 (Ada Park)"
ALIASES = ("Ada Placeholder", "Speaker 2 (Ada Park)")


@pytest.fixture
def person(hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str]) -> str:
    assert (
        call(
            settings_path,
            "subject",
            "add",
            "--title",
            TITLE,
            "--type",
            "person",
            "--scope",
            "shared",
            "--key",
            KEYS[0],
            "--key",
            KEYS[1],
        )
        == 0
    )
    uid = capsys.readouterr().out.strip()
    assert call(settings_path, "subject", "aliases", uid, "--alias", ALIASES[0], "--alias", ALIASES[1]) == 0
    assert capsys.readouterr().out.strip() == uid
    assert uid in subjects(hub)
    return uid


def test_archive_refuses_a_filed_record(
    hub: Settings, settings_path: Path, person: str, capsys: pytest.CaptureFixture[str]
) -> None:
    statement = f"{TITLE} agreed to proceed"
    source = captured(hub, statement, scope="shared")
    payload = hub.state / "records.json"
    payload.write_text(
        json.dumps([dict(subject=person, day="2026-01-02", kind="decision", statement=statement, quote=statement)]),
        encoding="utf-8",
    )
    assert (
        call(
            settings_path,
            "publish",
            "--source-id",
            source.source_id,
            "--version",
            source.version,
            "--records",
            str(payload),
        )
        == 0
    )
    capsys.readouterr()
    before = run_git(hub, "rev-parse", "HEAD")

    assert call(settings_path, "subject", "archive", person) == 1
    assert json.loads(capsys.readouterr().out)["code"] == "record_reference"
    assert run_git(hub, "rev-parse", "HEAD") == before


@pytest.mark.parametrize("where", ["subject", "document", "map"])
def test_archive_refuses_incoming_page_references(
    hub: Settings, settings_path: Path, person: str, capsys: pytest.CaptureFixture[str], where: str
) -> None:
    if where == "subject":
        path = next(page.path for page in subjects(hub).values() if page.type == "root")
    elif where == "document":
        path = hub.root / hub.layout.documents / "document.md"
    else:
        path = hub.root / "map.md"
    with path.open("a", encoding="utf-8") as stream:
        stream.write(f"See [[{person.lower()}#details|the page]].\n")
    commit_path(hub, path)

    assert call(settings_path, "subject", "archive", person, "--dry-run") == 1
    assert json.loads(capsys.readouterr().out)["code"] == f"{where}_reference"
    assert call(settings_path, "subject", "archive", person) == 1
    assert json.loads(capsys.readouterr().out)["code"] == f"{where}_reference"
    assert subjects(hub)[person].path.is_file()


@pytest.mark.parametrize("where", ["record", "page"])
def test_archive_refuses_a_link_through_the_old_wiki_address(
    hub: Settings, settings_path: Path, person: str, capsys: pytest.CaptureFixture[str], where: str
) -> None:
    subject = subjects(hub)[person]
    address = "wiki/people/Old speaker.md"
    old = write(hub, address, subject.path.read_text(encoding="utf-8"))
    commit_path(hub, old)
    configure_retired_reader(settings_path, run_git(hub, "rev-parse", "HEAD"))
    old.unlink()
    commit_path(hub, old)
    assert call(settings_path, "index") == 0
    target = subject.path.relative_to(hub.root).as_posix()
    assert call(settings_path, "resolve", f"[[{address}#notes|Speaker]]") == 0
    assert json.loads(capsys.readouterr().out) == {"code": "found", "paths": [target]}

    # File the link after the index refresh. Neither spelling contains the subject's UID.
    if where == "record":
        root = next(item.uid for item in subjects(hub).values() if item.type == "root")
        origin = f"{hub.layout.records}/{root}/2026/01-02-archive.md"
        link = f"[[{address}#notes|Speaker]]"
    else:
        origin, link = "notes/speakers.md", f"[Other](other.md)[Speaker](../{quote(address)}#notes)"
    source = write(hub, origin, f"See {link}.\n")
    commit_path(hub, source)
    before = run_git(hub, "rev-parse", "HEAD")

    for options in ((), ("--dry-run",)):
        assert call(settings_path, "subject", "archive", person, *options) == 1
        assert json.loads(capsys.readouterr().out) == {"code": f"{where}_reference", "uid": person, "detail": origin}
        assert subject.path.is_file()
        assert run_git(hub, "rev-parse", "HEAD") == before


def test_archive_refuses_an_open_person_offer(
    hub: Settings, settings_path: Path, person: str, capsys: pytest.CaptureFixture[str]
) -> None:
    configure(settings_path, create=True)
    mail(hub, "abba1234", [contact(ALIASES[0], "other@fernhill.example", sent_to=True)])
    assert pass_cli(settings_path, capsys, "--family", "mail")["outcomes"] == {"name_held": 1}
    assert call(settings_path, "subject", "same-names") == 0
    assert json.loads(capsys.readouterr().out)["held"][0]["namesakes"] == [person]

    assert call(settings_path, "subject", "archive", person) == 1
    assert json.loads(capsys.readouterr().out)["code"] == "offer_reference"
    assert subjects(hub)[person].path.is_file()


def test_archive_refuses_an_open_queue_item(
    hub: Settings, settings_path: Path, person: str, capsys: pytest.CaptureFixture[str]
) -> None:
    path = Path(hub.layout.sources) / "unread.md"
    (hub.root / path).write_text("Unread evidence.\n", encoding="utf-8")
    assert (
        call(
            settings_path,
            "enqueue",
            "--source-id",
            "unread",
            "--family",
            "fixture",
            "--path",
            path.as_posix(),
            "--key",
            person,
        )
        == 0
    )
    capsys.readouterr()

    assert call(settings_path, "subject", "archive", person) == 1
    assert json.loads(capsys.readouterr().out)["code"] == "queue_reference"
    assert subjects(hub)[person].path.is_file()


def test_archive_preview_runs_while_another_publisher_holds_the_lock(
    hub: Settings,
    settings_path: Path,
    person: str,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with (hub.state / "publish.lock").open("rb") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        monkeypatch.setattr(fcntl, "flock", lambda *_: pytest.fail("dry run tried to lock publication"))
        assert call(settings_path, "subject", "archive", "--dry-run", person) == 0
    assert json.loads(capsys.readouterr().out)["code"] == "would_archive"


def test_archive_batch_holds_publish_lock_and_scans_once(
    hub: Settings,
    settings_path: Path,
    person: str,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert (
        call(settings_path, "subject", "add", "--title", "Another Speaker", "--type", "person", "--scope", "shared")
        == 0
    )
    other = capsys.readouterr().out.strip()
    write(hub, "notes/links.md", "[[missing#first|One]] [[missing#second|Two]] [[another-missing]]\n")

    walks = []
    histories = []
    lookups: Counter[str] = Counter()
    pages, history = subject_archive._pages, retirement.archived_subjects
    resolve_address = reader.Resolver._resolve_address
    plan_subject = subject_archive._plan_subject
    publish_subject = subject_archive.write_commit
    lock_path = hub.state / "publish.lock"

    def assert_locked() -> None:
        with lock_path.open("rb") as lock, pytest.raises(BlockingIOError):
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def read_subjects_locked(settings: Settings):
        assert_locked()
        # Independent enqueues and index refreshes cannot change the scan's SQLite inputs.
        for name in ("queue.sqlite", "index.sqlite"):
            with (
                closing(sqlite3.connect(hub.state / name, timeout=0)) as db,
                pytest.raises(sqlite3.OperationalError, match="database is locked"),
            ):
                db.execute("BEGIN IMMEDIATE")
        return subjects(settings)

    def scan(folder: Path):
        if folder == hub.root:
            assert_locked()
            walks.append(folder)
        return pages(folder)

    def read_history(settings: Settings, head: str):
        histories.append(head)
        return history(settings, head)

    def resolve_once(resolver: reader.Resolver, name: str) -> reader.Resolved:
        lookups[name] += 1
        return resolve_address(resolver, name)

    def plan_locked(*args):
        assert_locked()
        return plan_subject(*args)

    def publish_locked(*args):
        assert_locked()
        publish_subject(*args)

    monkeypatch.setattr(subject_archive, "subjects", read_subjects_locked)
    monkeypatch.setattr(subject_archive, "_pages", scan)
    monkeypatch.setattr(retirement, "archived_subjects", read_history)
    monkeypatch.setattr(reader.Resolver, "_resolve_address", resolve_once)
    monkeypatch.setattr(subject_archive, "_plan_subject", plan_locked)
    monkeypatch.setattr(subject_archive, "write_commit", publish_locked)
    head = run_git(hub, "rev-parse", "HEAD")

    assert call(settings_path, "subject", "archive", person, other) == 0
    assert [(row["uid"], row["code"]) for row in map(json.loads, capsys.readouterr().out.splitlines())] == [
        (person, "archived"),
        (other, "archived"),
    ]
    assert walks == [hub.root]
    assert histories == [head]
    assert lookups == {"missing": 1, "another-missing": 1}
    assert run_git(hub, "rev-parse", "HEAD~2") == head
    assert {person, other}.isdisjoint(subjects(hub))
    assert all(uid not in (hub.root / "map.md").read_text(encoding="utf-8") for uid in (person, other))


def test_archive_refuses_the_survivor_of_a_fold(
    hub: Settings, settings_path: Path, person: str, capsys: pytest.CaptureFixture[str]
) -> None:
    assert (
        call(settings_path, "subject", "add", "--title", "Another Speaker", "--type", "person", "--scope", "shared")
        == 0
    )
    donor = capsys.readouterr().out.strip()
    assert call(settings_path, "subject", "merge", donor, "--into", person) == 0
    capsys.readouterr()

    assert call(settings_path, "subject", "archive", person) == 1
    assert json.loads(capsys.readouterr().out)["code"] == "subject_reference"
    assert subjects(hub)[person].path.is_file()


def test_archive_restores_the_page_and_map_when_publish_fails(
    hub: Settings, settings_path: Path, person: str, capsys: pytest.CaptureFixture[str]
) -> None:
    hook = hub.root / ".git" / "hooks" / "pre-commit"
    hook.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    hook.chmod(0o755)
    before = snapshot_files(hub)
    head = run_git(hub, "rev-parse", "HEAD")

    assert call(settings_path, "subject", "archive", person) == 1
    assert json.loads(capsys.readouterr().out)["code"] == "write_failed"
    assert snapshot_files(hub) == before
    assert run_git(hub, "rev-parse", "HEAD") == head
    assert run_git(hub, "status", "--porcelain") == ""


def test_archive_previews_retires_and_keeps_later_offers_off_the_removed_page(
    hub: Settings, settings_path: Path, person: str, capsys: pytest.CaptureFixture[str]
) -> None:
    configure(settings_path, create=True)
    path = subjects(hub)[person].path.relative_to(hub.root).as_posix()
    assert call(settings_path, "subject", "retire", person, "--key", "contact:previously-retired") == 0
    assert call(settings_path, "index") == 0
    assert call(settings_path, "resolve", path) == 0
    assert json.loads(capsys.readouterr().out.splitlines()[-1])["code"] == "found"
    head = run_git(hub, "rev-parse", "HEAD")
    (hub.state / "publish.lock").unlink()
    before = snapshot(hub.root), snapshot(hub.state, ignore_suffixes=SQLITE_SIDECAR_SUFFIXES)

    assert call(settings_path, "subject", "archive", person, "--dry-run") == 0
    preview = json.loads(capsys.readouterr().out)
    assert preview == {
        "code": "would_archive",
        "uid": person,
        "remove": [path, "map.md entry"],
        "retired": [
            "key:contact:previously-retired",
            *(f"key:{key}" for key in KEYS),
            *(f"alias:{alias}" for alias in ALIASES),
            f"alias:{TITLE}",
        ],
    }
    assert (snapshot(hub.root), snapshot(hub.state, ignore_suffixes=SQLITE_SIDECAR_SUFFIXES)) == before
    assert run_git(hub, "rev-parse", "HEAD") == head

    assert call(settings_path, "subject", "archive", person) == 0
    assert json.loads(capsys.readouterr().out) == preview | {"code": "archived"}
    assert run_git(hub, "rev-parse", "HEAD^") == head
    assert set(run_git(hub, "diff-tree", "--no-commit-id", "--name-only", "-r", "HEAD").splitlines()) == {
        path,
        "map.md",
    }
    assert not (hub.root / path).exists()
    assert person not in (hub.root / "map.md").read_text(encoding="utf-8")
    assert person not in subjects(hub)

    # The index still has the deleted page until its next refresh.
    for address in (path, person, f"[[{path}#heading]]"):
        assert call(settings_path, "resolve", address) == 0
        assert json.loads(capsys.readouterr().out) == {"code": "retired", "paths": [path]}
    assert call(settings_path, "index") == 0
    assert call(settings_path, "read", path) == 0
    reply = json.loads(capsys.readouterr().out)
    assert (reply["code"], reply["path"]) == ("retired", path)
    assert f"{path} was retired on" in host_read(settings_path, path)["text"]

    archived_head = run_git(hub, "rev-parse", "HEAD")
    mail(
        hub,
        "abba1234",
        [
            contact(ALIASES[0], "new@fernhill.example", sent_to=True),
            contact("Ordinary Name", "speaker@fernhill.example", sent_to=True),
        ],
    )
    assert pass_cli(settings_path, capsys, "--family", "mail")["outcomes"] == {"retired": 2}
    assert not any(page.type == "person" for page in subjects(hub).values())
    assert run_git(hub, "rev-parse", "HEAD") == archived_head
