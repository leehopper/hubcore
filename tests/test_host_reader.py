from __future__ import annotations

import asyncio
import json
import os
import sys
from base64 import b64decode, b64encode
from collections.abc import Iterator
from contextlib import closing
from dataclasses import replace
from datetime import UTC, date, datetime
from pathlib import Path
from time import monotonic
from zoneinfo import ZoneInfo

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from test_hub import commit_path, filed

from hubcore import documents, index, queue
from hubcore import reader as core_reader
from hubcore.layout import new_subject_id, write_subject
from hubcore.publish import publish
from hubcore.records import Record
from hubcore.scope import add_subject
from hubcore.settings import Settings, SettingsError, Vectors, load
from hubcore.topics import Growth, fold, grow, merge_people
from hubhost import job_runs, mail, reader, reader_cli, session_days, slack_fetch

FOLDERS = (
    ("sources", "source"),
    ("records", "record"),
    ("subjects", "page"),
    ("people", "page"),
    ("documents", "document"),
)
TAIL = (
    '\n[host]\nrefused = ["_pending", "secret"]\n[reader]\nrecords = 3\nlatest = 5\ndocuments = 5\n[search]\n'
    + "".join(f'[[search.folders]]\npath = "{path}"\nkind = "{kind}"\n' for path, kind in FOLDERS)
)
EMPTY_COVERAGE = "Coverage (last good run): unknown\nPending (unlanded): none"


@pytest.fixture
def settings(settings_path: Path, hub: Settings) -> Settings:
    settings_path.write_text(settings_path.read_text(encoding="utf-8") + TAIL, encoding="utf-8")
    return load(settings_path)


def write(settings: Settings, path: str, text: str) -> None:
    target = settings.root / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")


def opened(settings: Settings) -> Iterator[reader.Hub]:
    with closing(index.open_db(settings, readonly=False)) as db:
        index.refresh(settings, db)
    with closing(index.open_db(settings)) as db:
        yield reader.Hub(settings, db, reader.refused_parts(settings))


@pytest.fixture
def view(settings: Settings) -> Iterator[reader.Hub]:
    yield from opened(settings)


def refresh(view: reader.Hub) -> reader.Hub:
    with closing(index.open_db(view.settings, readonly=False)) as db:
        index.refresh(view.settings, db)
    return view


def file_records(settings: Settings, subject: str, days: tuple[int, ...]) -> None:
    text = " ".join(f"On day {day} we agreed to proceed with step {day}." for day in days)
    write(settings, "sources/south/talk.txt", text)
    path = settings.root / "sources/south/talk.txt"
    source = queue.Source(
        "talk:south", queue.file_version(path), "text", "sources/south/talk.txt", "shared", datetime.now(UTC)
    )
    records = [
        Record(
            subject,
            date(2026, 11, day),
            "decision",
            f"The team will proceed with step {day}.",
            f"we agreed to proceed with step {day}",
            source.source_id,
            source.version,
        )
        for day in days
    ]
    with closing(queue.open_db(settings)) as queue_db:
        assert queue.enqueue(queue_db, source)
        assert publish(settings, queue_db, source, records).code == "landed"


def test_search_lists_documents_then_records_and_never_names_a_refused_folder(view: reader.Hub) -> None:
    subject = write_subject(view.settings, "Resilient systems", "project", "shared")
    file_records(view.settings, subject.uid, (3, 4))
    write(view.settings, "sources/secret/plan.txt", "The team will proceed in secret.\n")
    refresh(view)
    text = reader.search(view, "proceed", "", 10)
    lines = text.splitlines()
    assert lines[0].startswith("keyword search:") and "documents" in lines[0]
    assert "secret" not in text
    assert "records: 2 dated statements, each with its subject and where it is from" in lines
    assert (
        "2026-11-04 [decision] The team will proceed with step 4. | Resilient systems | sources/south/talk.txt" in lines
    )
    assert reader.search(view, "fernneedle", "", 10) == f"(no matches)\n{EMPTY_COVERAGE}"
    with pytest.raises(reader.Refused, match="path denied"):
        reader.search(view, "proceed", "sources/secret", 10)


def test_search_counts_coverage_in_the_document_budget_and_appends_records(
    view: reader.Hub, monkeypatch: pytest.MonkeyPatch
) -> None:
    subject = write_subject(view.settings, "Resilient systems", "project", "shared")
    file_records(view.settings, subject.uid, (3, 4))
    write(view.settings, "people/plan.md", "The team will proceed as planned.\n")
    refresh(view)
    monkeypatch.setattr(reader, "SEARCH_CAP_LINES", 5)

    lines = reader.search(view, "proceed", "", 10).splitlines()
    assert lines[1:3] == ["Coverage (last good run): unknown", "Pending (unlanded): none"]
    assert lines[3].startswith(("sources/south/talk.txt:", "people/plan.md:"))
    assert lines[5:7] == [
        "[kb: truncated at 5 matches]",
        "records: 2 dated statements, each with its subject and where it is from",
    ]


def test_an_empty_keyword_fallback_reports_unavailable_vectors(view: reader.Hub) -> None:
    config = Vectors("http://127.0.0.1:9/embed", "test-model", "{q}", "{title} {text}")
    settings = replace(view.settings, search=replace(view.settings.search, vectors=config))
    view = replace(view, settings=settings)
    assert reader.search(view, "fernneedle", "", 10) == (
        f"(no matches)\n{EMPTY_COVERAGE}\n(vectors unavailable, keywords only)"
    )


def test_empty_search_reports_all_scheduled_jobs_and_pending_by_family_during_writes(
    settings: Settings, settings_path: Path
) -> None:
    with settings_path.open("a", encoding="utf-8") as config:
        config.write('\n[schedule]\nlabel_prefix = "test.hub"\nprofile = "example"\n')
        for job in ("hub-chat", "hub-mail", "hub-research-sync", "hub-index", "hub-intake", "hub-nightly"):
            config.write(
                f'\n[[schedule.jobs]]\nname = "{job}"\ncron = "* * * * *"\ncommand = ["{job}"]\ncredentials = false\n'
            )
    local = replace(load(settings_path), timezone=ZoneInfo("America/New_York"))
    view = reader.Hub(local, index.open_db(settings), reader.refused_parts(settings))
    when = datetime(2026, 12, 11, 14, tzinfo=UTC)
    thread = "sources/chat/thread.md"
    mail = "sources/mail/thread.md"
    write(settings, thread, "A thread.\n")
    write(settings, mail, "An email.\n")
    with (
        closing(view.db),
        closing(queue.open_db(settings)) as writer,
        closing(index.open_db(settings, readonly=False)) as refresh_db,
    ):
        for path, family in ((thread, "chat"), (mail, "mail")):
            version = queue.file_version(settings.root / path)
            assert queue.enqueue(writer, queue.Source(family + ":1", version, family, path, "shared", when))
            state = "landed" if family == "chat" else "retrying"
            queue.settle(writer, family + ":1", version, state, "", now=when)
        for number, state in enumerate(("attention", "skipped"), start=2):
            version = queue.content_version(state.encode())
            source_id = f"mail:{number}"
            assert queue.enqueue(writer, queue.Source(source_id, version, "mail", mail, "shared", when))
            queue.settle(writer, source_id, version, state, "fixture", now=when)
        index.refresh(settings, refresh_db)
        write(settings, thread, "A thread with a new reply.\n")
        version = queue.file_version(settings.root / thread)
        assert queue.enqueue(writer, queue.Source("chat:1", version, "chat", thread, "shared", when.replace(minute=45)))
        start = "2026-12-11T15:00:00+00:00"
        end = "2026-12-11T15:02:00+00:00"
        for job in ("hub-chat", "hub-research-sync", "hub-intake", "hub-nightly"):
            job_runs.record(settings.state, job, start, job_runs.Run(start, end, 0, False, ()))
        indexed = "2026-12-11T14:55:00+00:00"
        job_runs.record(settings.state, "hub-index", indexed, job_runs.Run(indexed, indexed, 0, False, ()))
        later = "2026-12-11T16:00:00+00:00"
        job_runs.record(settings.state, "hub-chat", later, job_runs.Run(later, later, 1, False, ()))

        writer.execute("BEGIN EXCLUSIVE")
        writer.execute("UPDATE source_versions SET state = 'landed'")
        refresh_db.execute("BEGIN EXCLUSIVE")
        refresh_db.execute("DELETE FROM doc")
        started = monotonic()
        assert reader.search(view, '"fernneedle"', "", 10).splitlines() == [
            "(no file holds this exact string)",
            "Coverage (last good run): chat=2026-12-11T10:02-05:00 mail=unknown "
            "research-sync=2026-12-11T10:02-05:00 index=2026-12-11T09:55-05:00 "
            "intake=2026-12-11T10:02-05:00 nightly=2026-12-11T10:02-05:00",
            "Pending (unlanded): chat=1 mail=2",
        ]
        assert monotonic() - started < 2


def test_search_hit_shows_the_latest_queued_capture_for_its_path(view: reader.Hub) -> None:
    settings = replace(view.settings, timezone=ZoneInfo("America/New_York"))
    view = replace(view, settings=settings)
    path = "sources/slack/team/1765464000.md"
    other = "sources/slack/team/1765467000.md"
    write(settings, path, "# Seed handoff\n\nThe planting was approved.\n")
    write(settings, other, "# Seed notes\n\nThe planting needs a checklist.\n")
    when = datetime(2026, 12, 11, 14, 15, tzinfo=UTC)
    with closing(queue.open_db(settings)) as queued:
        old = queue.file_version(settings.root / path)
        assert queue.enqueue(queued, queue.Source("slack:1", old, "chat", path, "shared", when))
        version = queue.file_version(settings.root / other)
        assert queue.enqueue(queued, queue.Source("slack:2", version, "chat", other, "shared", when.replace(minute=20)))
        refresh(view)
        write(settings, path, "# Seed handoff\n\nThe planting was deferred.\n")
        new = queue.file_version(settings.root / path)
        assert queue.enqueue(queued, queue.Source("slack:1", new, "chat", path, "shared", when.replace(hour=15)))
    result = reader.search(view, '"planting"', "", 10)
    assert "The planting was approved." in result
    assert f"{path}:3 | Seed handoff 1765464000 | captured 2026-12-11T10:15-05:00" in result
    assert f"{other}:3 | Seed notes 1765467000 | captured 2026-12-11T09:20-05:00" in result


def test_read_page_opens_the_cited_source_version_from_git(view: reader.Hub) -> None:
    settings = view.settings
    path = "sources/slack/team/thread.md"
    source_id = "slack:C42:1765464000.000001"
    when = datetime(2026, 12, 11, 14, 15, tzinfo=UTC)
    write(settings, path, "---\ntitle: Handoff\n---\nOne reply approved the planting.\nNext line.\n")
    commit_path(settings, settings.root / path)
    old = queue.file_version(settings.root / path)
    with closing(queue.open_db(settings)) as queued:
        assert queue.enqueue(queued, queue.Source(source_id, old, "chat", path, "shared", when))
        queue.settle(queued, source_id, old, "landed", "", now=when)
        write(settings, path, "An unqueued draft.\n")
        commit_path(settings, settings.root / path)
        unqueued = queue.file_version(settings.root / path)
        write(settings, path, "The planting is deferred.\n")
        commit_path(settings, settings.root / path)
        new = queue.file_version(settings.root / path)
        assert queue.enqueue(queued, queue.Source(source_id, new, "chat", path, "shared", when.replace(hour=15)))
    refresh(view)

    citation = f"{source_id}@{old}"
    answer = reader.read_page(view, citation, 1, 0)
    assert (answer.code, answer.path) == ("ok", path)
    assert answer.text.splitlines() == [
        f"[source version {old} (current {new})]",
        "One reply approved the planting.",
        "Next line.",
        "---",
        "title: Handoff",
        "---",
    ]
    assert reader.read_page(view, path, 2, 1, old).text.splitlines() == [
        f"[source version {old} (current {new})]",
        "Next line.",
        "[kb: lines 2-2 of 5 shown; next offset 3]",
    ]
    assert reader.read_page(view, f"{source_id}@{new}", 1, 0).text == "The planting is deferred."
    assert reader.read_page(view, f"{source_id}@{unqueued}", 1, 0).text == (
        f"[source version {unqueued} unavailable (current {new})]"
    )
    assert reader.read_page(view, "sources/slack/team", 1, 0, old).text == (
        "(sources/slack/team is a folder; use list to see what it holds)"
    )
    (settings.root / path).unlink()
    assert reader.read_page(view, citation, 1, 0).text == "[only the current version is served for this source]"
    refused = replace(view, refused=("team",))
    assert reader.read_page(refused, citation, 1, 0).text == "(no source found for this citation)"


def test_read_page_opens_a_cited_source_version_during_reread(view: reader.Hub) -> None:
    settings = view.settings
    text = "We agreed to proceed with the planting."
    record = filed(settings, "shared", "Planting", text)
    citation = f"{record.source_id}@{record.version}"
    path = queue.cited_path(settings, citation)
    write(settings, path, "The planting is deferred.\n")
    new = queue.file_version(settings.root / path)

    assert queue.reopen(settings, record.source_id, record.version, ["quote_missing"])
    with closing(queue.open_db(settings, readonly=True)) as queued:
        source = queue.get(queued, record.source_id, record.version)
        assert source is not None and source.state == "due" and source.reread_was_read

    assert reader.read_page(view, citation, 1, 0).text.splitlines() == [
        f"[source version {record.version} (current {new})]",
        text,
    ]


def test_read_page_refuses_a_skipped_source_version_from_git(view: reader.Hub) -> None:
    settings = view.settings
    path = "sources/thread.md"
    source_id = "thread:example"
    when = datetime(2026, 12, 11, tzinfo=UTC)
    write(settings, path, "An earlier capture.\n")
    commit_path(settings, settings.root / path)
    old = queue.file_version(settings.root / path)
    with closing(queue.open_db(settings)) as queued:
        assert queue.enqueue(queued, queue.Source(source_id, old, "text", path, "shared", when))
        queue.settle(queued, source_id, old, "skipped", queue.NOTHING_NEW, now=when)

    write(settings, path, "The current capture.\n")
    new = queue.file_version(settings.root / path)

    refusal = f"[source version {old} unavailable (current {new})]"
    assert reader.read_page(view, f"{source_id}@{old}", 1, 0).text == refusal
    assert reader.read_page(view, path, 1, 0, old).text == refusal


def test_read_page_serves_only_the_current_version_after_a_turn_is_withheld(view: reader.Hub) -> None:
    settings = view.settings
    path = "sources/session-days/2026/12/11/hermes-test.md"
    source_id = "session:example"
    turn = session_days.turn_id("example-turn")
    body = session_days.render_turn("08:45", "owner", "A turn from the test session.", turn)
    write(settings, path, body)
    commit_path(settings, settings.root / path)
    old = queue.file_version(settings.root / path)
    with closing(queue.open_db(settings)) as queued:
        source = queue.Source(source_id, old, "session", path, "shared", datetime(2026, 12, 11, tzinfo=UTC))
        assert queue.enqueue(queued, source)

    rewritten, _ = session_days.withhold_filed_turns(body, {"example-turn"})
    write(settings, path, rewritten)
    commit_path(settings, settings.root / path)
    new = queue.file_version(settings.root / path)

    assert reader.read_page(view, f"{source_id}@{old}", 1, 0).text == (
        "[only the current version is served for this source]"
    )
    current = reader.read_page(view, path, 1, 0, new).text
    assert session_days.WITHHELD_BY_REQUEST in current
    assert "A turn from the test session." not in current


@pytest.mark.parametrize(
    ("rewritten", "blocked"),
    [
        pytest.param(
            "---\ntype: slack-thread\nredacted: true\n---\n\nDeleted at the source.\n", True, id="slack-tombstone"
        ),
        pytest.param(f"# Slack thread\n\n{slack_fetch.WITHHELD_BODY}", True, id="slack-withheld"),
        pytest.param(f"# Mail thread\n\n{mail.MESSAGE_WITHHELD}\n", True, id="mail-withheld"),
        pytest.param(
            "(The description is withheld: the vault's secret scan flags it.)\n", True, id="calendar-description"
        ),
        pytest.param("[Turn withheld by the secret scan]\n", True, id="claude-turn"),
        pytest.param("## Attachments withheld by the secret scan\n\n- Notes.pdf\n", True, id="mail-attachments"),
        pytest.param("- Attachment 2 (filename withheld)\n", True, id="mail-attachment-filename"),
        pytest.param(
            "---\ntype: slack-thread\nwithheld_artifacts: 2\n---\n\nVisible reply.\n", True, id="slack-artifacts"
        ),
        pytest.param("---\nwithheld_artifacts: 0\n---\n\nwithheld_artifacts: 2\n", False, id="slack-artifacts-zero"),
        pytest.param(
            "---\nwithheld_artifacts: unknown\n---\n\nVisible reply.\n", False, id="slack-artifacts-malformed"
        ),
    ],
)
def test_read_page_refuses_history_after_redaction_or_withholding(
    view: reader.Hub, rewritten: str, blocked: bool
) -> None:
    settings = view.settings
    path = "sources/thread.md"
    source_id = "thread:example"
    write(settings, path, "Original message.\n")
    commit_path(settings, settings.root / path)
    old = queue.file_version(settings.root / path)
    with closing(queue.open_db(settings)) as queued:
        assert queue.enqueue(queued, queue.Source(source_id, old, "text", path, "shared", datetime.now(UTC)))
        queue.settle(queued, source_id, old, "landed", "", now=datetime.now(UTC))

    write(settings, path, rewritten)
    commit_path(settings, settings.root / path)
    new = queue.file_version(settings.root / path)
    refresh(view)

    expected = (
        "[only the current version is served for this source]"
        if blocked
        else f"[source version {old} (current {new})]\nOriginal message."
    )
    assert reader.read_page(view, f"{source_id}@{old}", 1, 0).text == expected
    assert reader.read_page(view, path, 1, 0, old).text == expected
    current = reader.read_page(view, path, 1, 0, new)
    assert (current.code, current.path) == ("ok", path)
    assert current.text == reader.read_page(view, path, 1, 0).text


@pytest.mark.parametrize("taken_topic", [False, True], ids=["own-records", "taken-topic"])
def test_a_subject_page_opens_with_its_newest_records(view: reader.Hub, taken_topic: bool) -> None:
    subject = write_subject(view.settings, "Resilient systems", "project", "shared")
    root = ""
    if taken_topic:
        record = filed(view.settings, "shared", "Resilience", "We agreed to proceed with the study.", date(2026, 11, 3))
        assert grow(view.settings, Growth(((record.subject, record.topic),), into=subject.uid)).code == "grown"
        root = record.subject
    file_records(view.settings, subject.uid, (4,) if taken_topic else (3, 4))
    refresh(view)
    page = subject.path.relative_to(view.settings.root).as_posix()
    answer = reader.read_page(view, page, 1, 0)
    lines = answer.text.splitlines()
    assert (answer.code, answer.path) == ("ok", page)
    assert lines[:2] == [
        "[records of Resilient systems: its newest dated statements, newest first]",
        "2026-11-04 | sources/south/talk.txt",
    ]
    elsewhere = f"; 2026-11-03 in records/{root}/<year>/<month-day>.md" if taken_topic else ""
    assert lines[lines.index("[page]") - 1] == (
        "[days with records: 2026-11-04 (1), 2026-11-03 (1); "
        f"a day's page, with quotes, is records/{subject.uid}/<year>/<month-day>.md{elsewhere}]"
    )
    folded = (("2026-11-03", (root,)),) if taken_topic else ()
    assert core_reader.latest(view.settings, view.db, page, count=1).folded_days == folded


@pytest.mark.parametrize("kind", ["project", "person"])
def test_the_opening_names_real_day_pages_after_subjects_are_combined(view: reader.Hub, kind: str) -> None:
    donor = add_subject(view.settings, "The first team", kind, "shared", ())
    target = write_subject(view.settings, "The second team", kind, "shared")
    file_records(view.settings, donor, (2, 4))
    file_records(view.settings, target.uid, (4, 5, 6, 7, 8))
    if kind == "project":
        assert fold(view.settings, donor, target.uid).code == "folded"
    else:
        assert merge_people(view.settings, donor, target.uid).code == "merged"
    refresh(view)

    page = target.path.relative_to(view.settings.root).as_posix()
    lines = reader.read_page(view, page, 1, 0).text.splitlines()
    counts = "2026-11-08 (1), 2026-11-07 (1), 2026-11-06 (1), 2026-11-05 (1), 2026-11-04 (2), 2026-11-02 (1)"
    own = f"a day's page, with quotes, is records/{target.uid}/<year>/<month-day>.md"
    assert lines[lines.index("[page]") - 1] == (
        f"[days with records: {counts}; {own}; 2026-11-04, 2026-11-02 in records/{donor}/<year>/<month-day>.md]"
    )

    refused = replace(view, refused=(*view.refused, donor.casefold()))
    hidden = reader.read_page(refused, page, 1, 0).text
    assert f"[days with records: {counts}; {own}]" in hidden
    assert donor not in hidden


def test_the_opening_names_the_root_day_page_of_a_taken_topic(view: reader.Hub) -> None:
    subject = write_subject(view.settings, "Resilient systems", "project", "shared")
    record = filed(view.settings, "shared", "Resilience", "We agreed to proceed with the study.", date(2026, 11, 3))
    assert grow(view.settings, Growth(((record.subject, record.topic),), into=subject.uid)).code == "grown"
    file_records(view.settings, subject.uid, (4,))
    refresh(view)

    page = subject.path.relative_to(view.settings.root).as_posix()
    lines = reader.read_page(view, page, 1, 0).text.splitlines()
    assert (view.settings.root / f"records/{record.subject}/2026/11-03.md").is_file()
    assert lines[lines.index("[page]") - 1] == (
        "[days with records: 2026-11-04 (1), 2026-11-03 (1); "
        f"a day's page, with quotes, is records/{subject.uid}/<year>/<month-day>.md; "
        f"2026-11-03 in records/{record.subject}/<year>/<month-day>.md]"
    )

    refused = replace(view, refused=(*view.refused, record.subject.casefold()))
    assert f"records/{record.subject}" not in reader.read_page(refused, page, 1, 0).text


def test_a_long_page_comes_in_parts_with_the_next_offset(view: reader.Hub) -> None:
    write(view.settings, "subjects/long.md", "".join(f"line {n}\n" for n in range(1, 11)))
    refresh(view)
    text = reader.read_page(view, "subjects/long.md", 3, 4).text
    assert text.splitlines() == ["line 3", "line 4", "line 5", "line 6", "[kb: lines 3-6 of 10 shown; next offset 7]"]


def test_names_folders_and_guesses_are_answered_with_text(view: reader.Hub) -> None:
    write(view.settings, "people/real-page.md", "Body.\n")
    write(view.settings, "people/near-widget.md", "A widget page.\n")
    refresh(view)
    assert reader.read_page(view, "subjects/real-page.md", 1, 0).text == (
        "(no page at subjects/real-page.md; this is people/real-page.md)\nBody."
    )
    assert reader.read_page(view, "people", 1, 0).text == "(people is a folder; use list to see what it holds)"
    guessed = reader.read_page(view, "people/widget-archive-02.md", 1, 0).text
    assert guessed.startswith("(no page at people/widget-archive-02.md")
    assert (
        reader.read_page(view, "people/real-page.md", 1, 0, view="pdf").text == "(view is one of text, source, image)"
    )


def test_a_file_the_hub_does_not_index_is_handed_back_as_missing(view: reader.Hub) -> None:
    write(view.settings, "SCHEMA.md", "Rules.\n")
    refresh(view)
    assert reader.read_page(view, "SCHEMA.md", 1, 0) == reader.Answer("missing", "", "SCHEMA.md")


def test_refused_and_escaping_paths_are_never_opened(view: reader.Hub) -> None:
    write(view.settings, "_pending/x.md", "Private.\n")
    paths = ("_pending/x.md", "sources/Secret-notes/a.md", "../outside.md", "sources/../SCHEMA.md", "/etc/hosts")
    # Dot parts and `_pending` in any case are refused whatever the settings list.
    for path in (*paths, ".obsidian/app.json", "sources/.trash/x.md", "_PENDING/x.md", ".gitignore"):
        with pytest.raises(reader.Refused, match=r"^path denied:"):
            reader.read_page(view, path, 1, 0)


def test_a_read_that_leads_to_a_refused_file_answers_no_page_and_never_names_it(view: reader.Hub) -> None:
    write(view.settings, "sources/secret/plan.txt", "Hidden plan.\n")
    write(view.settings, "plan.txt", "Outside the index.\n")
    refresh(view)
    answer = reader.read_page(view, "plan.txt", 1, 0)
    assert answer.text == "(no page at plan.txt)"
    assert "secret" not in answer.text and "Hidden" not in answer.text


def test_the_refused_list_must_be_folder_names(settings_path: Path, hub: Settings) -> None:
    settings_path.write_text(settings_path.read_text(encoding="utf-8") + "\n[host]\nrefused = [3]\n", encoding="utf-8")
    with pytest.raises(SettingsError, match=r"host\.refused"):
        reader.refused_parts(load(settings_path))


def document(settings: Settings, place: str = "sources/chat/talk.txt", sensitive: bool = False) -> tuple[str, str, str]:
    """A document page with two versions; the page path and the two hashes, older first."""
    uid = new_subject_id()
    old, new = "a" * 64, "b" * 64
    entries: list[documents.Version | documents.Occurrence] = []
    for day, sha in ((1, old), (9, new)):
        at = datetime(2026, 10, day, 15, tzinfo=UTC)
        extract = f"sources/files/{sha[:8]}.md"
        write(settings, extract, f"Text of version {day}.\n")
        entries.append(documents.Version(sha, at, f"plan-v{day}.pdf", "", extract))
        entries.append(
            documents.Occurrence(sha[:16], at, place, "owner", f"Shared on day {day}.", f"t{day}", sensitive)
        )
    path = f"{settings.layout.documents}/{uid}.md"
    page = documents.Document(uid, settings.root / path, "Plan", "", "", new, tuple(entries), "judged")
    write(settings, path, documents.render(page))
    return path, old, new


def test_a_document_page_reads_its_latest_version_and_lists_every_version(view: reader.Hub) -> None:
    page, old, new = document(view.settings)
    refresh(view)
    lines = reader.read_page(view, page, 1, 0).text.splitlines()
    assert lines[0] == f"[document: Plan; version {new[:16]} (latest) of 2, as text]"
    assert "Text of version 9." in lines
    versions = lines.index("[versions, newest first; read one with version=<id>, its original with view=source]")
    assert lines[versions + 1 : versions + 3] == [
        f"{new[:16]} | first shared 2026-10-09 | plan-v9.pdf | latest | 1 shares",
        f"{old[:16]} | first shared 2026-10-01 | plan-v1.pdf | 1 shares",
    ]
    named = reader.read_page(view, page, 1, 0, version=old[:16]).text.splitlines()
    assert named[0] == f"[document: Plan; version {old[:16]} of 2, as text]"
    assert "Text of version 1." in named
    assert "has no version cafe" in reader.read_page(view, page, 1, 0, version="cafe").text


def test_a_document_shared_in_a_refused_place_keeps_its_mark_and_never_names_the_place(view: reader.Hub) -> None:
    page, _, _ = document(view.settings, place="_pending/dm.txt", sensitive=True)
    refresh(view)
    text = reader.read_page(view, page, 1, 0).text
    assert text.splitlines()[0].endswith(f"as text; {reader.SENSITIVE_DOCUMENT}]")
    assert "_pending" not in text and "a place this reader does not open" in text


def test_a_document_header_carries_its_sensitive_mark_and_never_names_a_refused_page(view: reader.Hub) -> None:
    page, _, _ = document(view.settings, sensitive=True)
    hidden, kept = "SECRET" + "0" * 20, new_subject_id()
    parsed = documents.parse((view.settings.root / page).read_text(encoding="utf-8"), view.settings.root / page)
    assert parsed is not None
    write(view.settings, page, documents.render(replace(parsed, related=(hidden, kept))))
    refresh(view)
    text = reader.header(view, page).text
    assert text.startswith("---\n") and text.endswith("\n---")
    assert f"sensitive: {json.dumps(reader.SENSITIVE_DOCUMENT)}" in text
    assert kept in text and hidden not in text
    assert "- v " not in text


def test_a_document_header_by_another_spelling_keeps_its_mark_and_a_stray_file_shows_nothing(
    view: reader.Hub,
) -> None:
    page, _, _ = document(view.settings, sensitive=True)
    folder, name = page.split("/", 1)
    write(view.settings, f"{folder}/notes.md", "---\ntitle: stray\nsecret: words\n---\nBody.\n")
    refresh(view)
    mark = f"sensitive: {json.dumps(reader.SENSITIVE_DOCUMENT)}"
    for spelling in (f"./{page}", f"{folder}//{name}", f"{folder.upper()}/{name}"):
        if not (view.settings.root / spelling).is_file():
            continue  # a case-sensitive file system has no such file
        assert mark in reader.header(view, spelling).text
    assert reader.header(view, f"./{folder}/notes.md").text == ""


def test_a_document_page_by_another_spelling_reads_as_the_document(view: reader.Hub) -> None:
    page, old, _ = document(view.settings, sensitive=True)
    folder, name = page.split("/", 1)
    refresh(view)
    listed = reader.read_page(view, page, 1, 0)
    assert reader.SENSITIVE_DOCUMENT in listed.text
    for spelling in (f"./{page}", f"{folder}//{name}", f"{folder.upper()}/{name}", page.lower()):
        if not (view.settings.root / spelling).is_file():
            continue  # a case-sensitive file system has no such file
        assert reader.read_page(view, spelling, 1, 0) == listed
        assert "Text of version 1." in reader.read_page(view, spelling, 1, 0, version=old[:16]).text


def test_a_version_with_a_refused_later_part_is_not_opened(view: reader.Hub) -> None:
    page, _, new = document(view.settings)
    extract = f"sources/files/{new[:8]}"
    write(view.settings, f"{extract}.part-2.md", "Second part.\n")
    refresh(view)
    assert "Second part." in reader.read_page(view, page, 1, 0).text
    refusing = replace(view, refused=(*view.refused, f"{new[:8]}.part-2"))
    text = reader.read_page(refusing, page, 1, 0).text
    assert "Second part." not in text and "Text of version 9." not in text
    assert "is in a folder this reader does not open" in text


def run_cli(settings_path: Path, *args: str) -> tuple[int, dict[str, str]]:
    printed: list[str] = []
    code = reader_cli.main(["--settings", str(settings_path), *args], out=printed.append)
    return code, json.loads(printed[-1])


def test_hub_read_prints_one_json_answer(settings: Settings, settings_path: Path) -> None:
    write(settings, "people/page.md", "Body.\n")
    for _ in opened(settings):
        pass
    assert run_cli(settings_path, "read", "--", "people/page.md") == (
        0,
        {"code": "ok", "text": "Body.", "path": "people/page.md", "paths": ["people/page.md"]},
    )
    assert run_cli(settings_path, "read", "--", "_pending/x.md") == (
        0,
        {"code": "refused", "text": "path denied: _pending/x.md", "path": "", "paths": []},
    )
    # A query that looks like an option is still the query.
    assert run_cli(settings_path, "search", "--scope=", "--k", "5", "--", "--settings /elsewhere") == (
        0,
        {"code": "ok", "text": f"(no matches)\n{EMPTY_COVERAGE}", "path": "", "paths": []},
    )


def test_hub_read_says_unavailable_when_the_index_cannot_answer(settings: Settings, settings_path: Path) -> None:
    (settings.state / "index.sqlite").unlink(missing_ok=True)
    code, answer = run_cli(settings_path, "search", "--", "anything")
    assert (code, answer["code"]) == (1, "unavailable")


def test_hub_read_refuses_invalid_pagination(settings: Settings, settings_path: Path) -> None:
    write(settings, "people/page.md", "Body.\n")
    for _ in opened(settings):
        pass
    for option, value in (("offset", "-45"), ("limit", "-1")):
        code, answer = run_cli(settings_path, "read", f"--{option}", value, "--", "people/page.md")
        assert (code, answer["code"]) == (0, "refused")
        assert option in answer["text"]


def test_hub_reader_serves_search_and_read_page_over_stdio(settings: Settings, settings_path: Path) -> None:
    write(settings, "people/page.md", "The widget plan.\n")
    document_path, old, new = document(settings, sensitive=True)
    file = settings.root / document_path
    parsed = documents.parse(file.read_text(encoding="utf-8"), file)
    assert parsed is not None
    original = "originals/plan.pdf"
    saved = original + ".images/page-2.png"
    write(settings, original, "fixture PDF")
    png = b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jtbEAAAAASUVORK5CYII=")
    page_image = settings.root / saved
    page_image.parent.mkdir()
    page_image.with_name("page-1.png").write_bytes(png)
    page_image.write_bytes(png)
    entries = tuple(
        replace(entry, original=original) if isinstance(entry, documents.Version) and entry.sha == old else entry
        for entry in parsed.entries
    )
    write(settings, document_path, documents.render(replace(parsed, entries=entries)))
    for _ in opened(settings):
        pass
    _, image = run_cli(
        settings_path, "read", "--view=image", "--offset=2", f"--version={old[:16]}", "--", document_path
    )
    assert (image["code"], image["path"]) == ("image", saved)
    server = Path(sys.executable).with_name("hub-reader")

    async def session() -> None:
        params = StdioServerParameters(
            command=str(server), args=["--settings", str(settings_path)], env=dict(os.environ)
        )
        async with stdio_client(params) as (read, write_), ClientSession(read, write_) as client:
            started = await client.initialize()
            listed = await client.list_tools()
            assert {tool.name for tool in listed.tools} == {"search", "read_page"}
            descriptions = {tool.name: tool.description or "" for tool in listed.tools}
            assert "Before saying something is absent" in descriptions["search"]
            assert "each scheduled job's last good run" in descriptions["search"]
            assert "source-id@version as path" in descriptions["read_page"]
            assert "cited hash in version" in descriptions["read_page"]
            assert "Agent Name's hub for Owner Name" in (started.instructions or "")
            found = await client.call_tool("search", {"query": "widget"})
            assert "people/page.md:1" in found.content[0].text  # type: ignore[union-attr]
            page = await client.call_tool("read_page", {"path": "page"})
            assert page.content[0].text == "The widget plan."  # type: ignore[union-attr]
            refused = await client.call_tool("read_page", {"path": "page", "offset": 0})
            error = refused.content[0]
            assert refused.is_error and error.type == "text" and "offset" in error.text
            requested = {"path": document_path, "offset": 2, "version": old[:16], "view": "image"}
            image = await client.call_tool("read_page", requested)
            caption, picture = image.content
            assert caption.type == "text" and old[:16] in caption.text and "sensitive" in caption.text
            assert picture.type == "image" and picture.data == b64encode(png).decode()
            missing = await client.call_tool("read_page", {**requested, "offset": 3})
            assert missing.content[0].type == "text" and "no page 3" in missing.content[0].text
            latest = await client.call_tool("read_page", {**requested, "offset": 1, "version": new})
            assert latest.content[0].type == "text" and "no page images" in latest.content[0].text

    asyncio.run(session())


def test_hub_read_lists_a_folder_and_never_names_a_refused_entry(settings: Settings, settings_path: Path) -> None:
    write(settings, "people/b.md", "B.\n")
    write(settings, "people/A.md", "A.\n")
    write(settings, "people/team/c.md", "C.\n")
    write(settings, "people/secret-notes.md", "hidden\n")
    write(settings, "people/.hidden.md", "hidden\n")
    for _ in opened(settings):
        pass
    code, answer = run_cli(settings_path, "list", "--", "people")
    assert (code, answer["code"], answer["text"]) == (0, "ok", "A.md\nb.md\nteam/")
    assert "people/secret-notes.md" not in answer["paths"] and "people/b.md" in answer["paths"]
    assert run_cli(settings_path, "list", "--", "people/none")[1]["code"] == "missing"
    assert run_cli(settings_path, "list", "--", "_pending")[1]["code"] == "refused"


def test_hub_read_hands_back_a_header_block_as_written(settings: Settings, settings_path: Path) -> None:
    write(settings, "people/page.md", "---\ntitle: Page\ntags: [a]\n---\nBody.\n")
    write(settings, "people/bare.md", "Body only.\n")
    for _ in opened(settings):
        pass
    assert run_cli(settings_path, "header", "--", "people/page.md")[1]["text"] == "---\ntitle: Page\ntags: [a]\n---"
    assert run_cli(settings_path, "header", "--", "people/bare.md")[1]["text"] == ""
    assert run_cli(settings_path, "header", "--", "people/none.md")[1]["code"] == "missing"
    assert run_cli(settings_path, "header", "--", "secret/x.md")[1]["code"] == "refused"


def test_page_mentions_show_the_filing_title_and_source(view: reader.Hub) -> None:
    target = write_subject(view.settings, "Proceed with step", "project", "shared")
    filed = write_subject(view.settings, "Trial run", "project", "shared")
    file_records(view.settings, filed.uid, (4,))
    refresh(view)
    page = target.path.relative_to(view.settings.root).as_posix()
    answer = reader.read_page(view, page, 1, 0)
    assert "mentions of Proceed with step" in answer.text
    assert "2026-11-04 [decision] The team will proceed with step 4." in answer.text
    assert "| Trial run | sources/south/talk.txt" in answer.text
