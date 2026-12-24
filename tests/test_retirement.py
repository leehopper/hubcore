from __future__ import annotations

import json
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

import pytest
from test_hub import call, commit_path, record, run_git

from hubcore import queue
from hubcore.layout import write_subject
from hubcore.publish import publish
from hubcore.settings import Settings, load
from hubhost.reader_cli import main as host_main


def write(hub: Settings, path: str, text: str) -> Path:
    file = hub.root / path
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(text, encoding="utf-8")
    return file


def configure(path: Path, tree: str = "") -> Settings:
    original = path.read_text(encoding="utf-8")
    config = "\n[reader]\nlatest = 5\narchive_pattern = '(.+)-archive-\\d{2,}'\n"
    if tree:
        config += f'retired_tree = "{tree}"\n'
    config += r"""
[[reader.citation_rewrites]]
pattern = '(sources/meetings/.+)-recap\.md'
replacement = '\1-transcript.md'
[[reader.citation_rewrites]]
pattern = 'sources/attachments/(.+)/[^/]+'
replacement = 'sources/threads/\1.md'
[[reader.citation_rewrites]]
pattern = 'sources/excerpts/(.+)/[^/]+'
replacement = 'sources/days/\1.md'
"""
    folders = ["sources", "records", "subjects", "wiki/projects", "wiki/programs", "wiki/people"]
    config += "\n" + "\n".join(f'[[search.folders]]\npath = "{folder}"\nkind = "page"' for folder in folders)
    original = original.replace(
        '["subjects", "people"]', '["subjects", "wiki/projects", "wiki/programs", "wiki/people"]'
    )
    path.write_text(original + config + '\n[host]\nrefused = ["hidden"]\n', encoding="utf-8")
    return load(path)


def capture(hub: Settings, path: str, source_id: str) -> queue.Source:
    file = write(hub, path, "We agreed to proceed.")
    commit_path(hub, file)
    source = queue.Source(source_id, queue.file_version(file), "fixture", path, "shared", datetime.now(UTC))
    with closing(queue.open_db(hub)) as db:
        assert queue.enqueue(db, source)
    return source


def host_read(settings: Path, path: str) -> dict:
    out: list[str] = []
    assert host_main(["--settings", str(settings), "read", "--", path], out.append) == 0
    return json.loads(out[0])


def test_retired_full_address_routes_and_bare_name_lists_both(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = "wiki/old/update.md"
    live = "subjects/update.md"
    recap = "sources/meetings/kickoff-recap.md"
    hidden = "sources/hidden/brief.md"
    missing = "sources/lost.md"
    transcript = capture(hub, "sources/meetings/kickoff-transcript.md", "meeting")
    kept = write_subject(hub, "Delivery", "project", "shared")
    with closing(queue.open_db(hub)) as db:
        assert publish(hub, db, transcript, [record(kept.uid, transcript)]).code == "landed"
    write(hub, recap, "A current recap.")
    write(hub, hidden, "A refused file.")
    old_body = "Unique historical body"
    page = write(hub, path, f'---\nsources:\n  - "{recap}"\n  - "{missing}"\n  - "{hidden}"\n---\n{old_body}\n')
    commit_path(hub, page)
    base = run_git(hub, "rev-parse", "HEAD")
    page.unlink()
    commit_path(hub, page)
    day = run_git(hub, "show", "-s", "--format=%cI", "HEAD")
    expected_day = datetime.fromisoformat(day).astimezone(hub.timezone).date().isoformat()

    write(hub, live, "A different live page.")
    note = f"records/{kept.uid}/2026/01-02-a-note.md"
    write(hub, note, f"---\npage: {path}\n---\n")
    assert call(settings_path, "index") == 0
    assert host_read(settings_path, path)["path"] == live

    configure(settings_path, base)
    assert call(settings_path, "index") == 0
    index_before = (hub.state / "index.sqlite").read_bytes()
    reply = host_read(settings_path, path)
    assert reply["path"] == path and expected_day in reply["text"]
    subject_page = kept.path.relative_to(hub.root).as_posix()
    assert all(target in reply["text"] for target in (note, recap, transcript.path, subject_page))
    assert all(target not in reply["text"] for target in (live, old_body, missing, hidden))
    assert {hidden, missing}.isdisjoint(reply["paths"])

    alternatives = host_read(settings_path, "update")
    assert {live, path} <= set(alternatives["paths"])
    assert alternatives["path"] == ""
    assert host_read(settings_path, live)["path"] == live
    assert call(settings_path, "read", path) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["code"] == "retired" and result["retired"]["day"] == expected_day
    assert not result["text"]
    assert (hub.state / "index.sqlite").read_bytes() == index_before


def test_old_subject_address_opens_current_page_and_records(hub: Settings, settings_path: Path) -> None:
    old = "wiki/projects/plan.md"
    subject = write_subject(hub, "Planning", "project", "shared")
    header = subject.path.read_text(encoding="utf-8")
    original = write(hub, old, header + "Old text.\n")
    subject.path.unlink()
    commit_path(hub, original)
    configure(settings_path, run_git(hub, "rev-parse", "HEAD"))
    original.unlink()
    commit_path(hub, original)
    subject.path.write_text(header.replace("Planning", "New planning title") + "New text.\n", encoding="utf-8")
    source = capture(hub, "sources/planning-meeting.md", "planning-note")
    newest = record(subject.uid, source)
    with closing(queue.open_db(hub)) as db:
        assert publish(hub, db, source, [newest]).code == "landed"
    assert call(settings_path, "index") == 0
    archive = "wiki/projects/plan-archive-01.md"
    target = subject.path.relative_to(hub.root).as_posix()
    for name in (old, old.removesuffix(".md"), f"[[{old}#heading|label]]", old.upper(), "plan", archive):
        reply = host_read(settings_path, name)
        assert reply["path"] == target
        assert "New text." in reply["text"] and newest.statement in reply["text"]
        assert "Old text." not in reply["text"] and "was retired" not in reply["text"]
        if name == archive:
            assert reply["text"].startswith(f"(no page at {archive}; its sections are now dated notes of {target},")


def test_old_addresses_open_the_subject_that_lists_them(hub: Settings, settings_path: Path) -> None:
    plot = "wiki/programs/plot.md"
    summary = "wiki/projects/summary.md"
    other = "wiki/programs/summary.md"
    pages = [write(hub, path, '---\ntitle: "Earlier page"\ntype: note\n---\n') for path in (plot, summary, other)]
    for page in pages:
        commit_path(hub, page)
    configure(settings_path, run_git(hub, "rev-parse", "HEAD"))
    for page in pages:
        page.unlink()
        commit_path(hub, page)

    subject = write_subject(hub, "Current plot", "project", "shared")
    with subject.path.open("a", encoding="utf-8") as stream:
        stream.write(
            "\nPages of this subject:\n\n"
            "- [[plot]]: Plot hub\n"
            "- [[summary]]: Ambiguous summary\n"
            "- [[wiki/projects/summary|Project summary]]: Earlier summary\n\n"
            "Related:\n\n- [[wiki/programs/summary]]\n"
        )
    assert call(settings_path, "index") == 0

    target = subject.path.relative_to(hub.root).as_posix()
    for address in (plot, "plot", "wiki/programs/plot-archive-01.md", summary):
        assert host_read(settings_path, address)["path"] == target
    reply = host_read(settings_path, other)
    assert reply["path"] == other and "was retired" in reply["text"]


def test_missing_archive_in_another_folder_opens_moved_live_parent(hub: Settings, settings_path: Path) -> None:
    subject = write_subject(hub, "Planning", "project", "shared")
    old = write(hub, "wiki/projects/plan.md", subject.path.read_text(encoding="utf-8"))
    unrelated = write(hub, "wiki/decisions/plan.md", "---\ntitle: A different plan\n---\n")
    for page in (old, unrelated):
        commit_path(hub, page)
    configure(settings_path, run_git(hub, "rev-parse", "HEAD"))
    for page in (old, unrelated):
        page.unlink()
        commit_path(hub, page)
    assert call(settings_path, "index") == 0
    reply = host_read(settings_path, "wiki/knowledge/plan-archive-01.md")
    assert reply["path"] == subject.path.relative_to(hub.root).as_posix()
    assert "was retired" not in reply["text"]


def test_archive_routes_to_its_live_or_retired_parent(hub: Settings, settings_path: Path) -> None:
    retired_path = "wiki/old/plan.md"
    old = write(hub, retired_path, "---\ntitle: Plan\n---\n")
    commit_path(hub, old)
    live_path = "wiki/projects/plan.md"
    subject = write_subject(hub, "Planning", "project", "shared")
    live = write(hub, live_path, subject.path.read_text(encoding="utf-8"))
    subject.path.unlink()
    commit_path(hub, live)
    base = run_git(hub, "rev-parse", "HEAD")
    hub = configure(settings_path, base)
    source = capture(hub, "sources/planning-meeting.md", "meeting")
    with closing(queue.open_db(hub)) as db:
        assert publish(hub, db, source, [record(subject.uid, source)]).code == "landed"
    assert call(settings_path, "index") == 0
    old.unlink()
    commit_path(hub, old)

    legacy = settings_path.with_name("without-retirement.toml")
    legacy.write_text(settings_path.read_text(encoding="utf-8").replace(f'retired_tree = "{base}"\n', ""))
    assert host_read(settings_path, "[[wiki/old/plan-archive-03#heading]]")["path"] == retired_path
    for archive in ("wiki/projects/plan-archive-03.md", "plan-archive-03"):
        reply = host_read(settings_path, archive)
        assert reply["path"] == live_path
        assert source.path in reply["text"]
        notice = host_read(legacy, archive)["text"].partition("\n")[0]
        assert f"no page at {archive}" in notice and reply["text"].startswith(notice)


def test_full_archive_address_prefers_live_parents_across_folders(hub: Settings, settings_path: Path) -> None:
    retired = write(hub, "wiki/old/plan.md", "Earlier plan.\n")
    commit_path(hub, retired)
    configure(settings_path, run_git(hub, "rev-parse", "HEAD"))
    retired.unlink()
    commit_path(hub, retired)

    archive = "wiki/knowledge/plan-archive-01.md"
    live = "wiki/programs/plan.md"
    write(hub, live, "Current plan.\n")
    assert call(settings_path, "index") == 0
    reply = host_read(settings_path, archive)
    assert reply["path"] == live and "Current plan." in reply["text"]
    assert reply["text"].startswith(f"(no page at {archive}; its sections are now dated notes of {live}")

    other = "wiki/projects/plan.md"
    write(hub, other, "Another plan.\n")
    assert call(settings_path, "index") == 0
    reply = host_read(settings_path, archive)
    assert reply["path"] == ""
    assert reply["text"].splitlines() == ["(ambiguous page; use a path)", live, other]


def test_full_archive_address_falls_back_to_retired_parents_across_folders(hub: Settings, settings_path: Path) -> None:
    archive = "wiki/knowledge/plan-archive-01.md"
    exact = "wiki/knowledge/plan-archive-02.md"
    retired = "wiki/programs/plan.md"
    duplicates = ["wiki/programs/budget.md", "wiki/projects/budget.md"]
    pages = [write(hub, path, "Earlier page.\n") for path in (retired, exact, *duplicates)]
    for page in pages:
        commit_path(hub, page)
    configure(settings_path, run_git(hub, "rev-parse", "HEAD"))
    for page in pages:
        page.unlink()
        commit_path(hub, page)
    write(hub, "wiki/people/plan-archive-02.md", "Unrelated live page.\n")
    write(hub, "wiki/people/unknown-archive-01.md", "Another unrelated live page.\n")
    assert call(settings_path, "index") == 0

    reply = host_read(settings_path, archive)
    assert reply["path"] == retired
    assert reply["text"].startswith(f"(no page at {archive};")
    assert f"[{retired} was retired" in reply["text"]
    assert host_read(settings_path, exact)["path"] == exact

    reply = host_read(settings_path, "wiki/knowledge/budget-archive-01.md")
    assert reply["path"] == ""
    assert reply["text"].splitlines() == ["(ambiguous page; use a path)", *duplicates]
    missing = "wiki/knowledge/unknown-archive-01.md"
    reply = host_read(settings_path, missing)
    assert reply["path"] == "" and reply["text"] == f"(no page at {missing})"


def test_a_retired_archive_keeps_its_own_address_with_a_live_parent(hub: Settings, settings_path: Path) -> None:
    live = write(hub, "wiki/projects/plan.md", "Current plan.\n")
    commit_path(hub, live)
    citation = "sources/earlier-plan.md"
    write(hub, citation, "Earlier plan.\n")
    archive = "wiki/old/plan-archive-01.md"
    page = write(hub, archive, f"---\nsources:\n  - {citation}\n---\n")
    commit_path(hub, page)
    configure(settings_path, run_git(hub, "rev-parse", "HEAD"))
    page.unlink()
    commit_path(hub, page)
    assert call(settings_path, "index") == 0

    for address in (archive, page.stem):
        reply = host_read(settings_path, address)
        assert reply["path"] == archive and citation in reply["text"]


def test_outcome_check_uses_all_rewrites_and_reports_inline_and_header_citations(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    transcript = capture(hub, "sources/meetings/week planning-transcript.md", "meeting")
    thread = capture(hub, "sources/threads/week.md", "thread")
    grouped = capture(hub, "sources/days/week.md", "day")
    subject = write_subject(hub, "Planning", "project", "shared")
    with closing(queue.open_db(hub)) as db:
        assert publish(hub, db, transcript, [record(subject.uid, transcript)]).code == "landed"
        queue.settle(db, thread.source_id, thread.version, "skipped", "nothing to file", now=datetime.now(UTC))
    path = "wiki/old/week.md"
    excerpt = "sources/excerpts/week/span.md"
    page = write(
        hub,
        path,
        f"""---
sources:
- sources/meetings/week
  planning-recap.md
- sources/attachments/week/chart.pdf
- repo:some-project@abcdef0
---
A body citation ({excerpt}#L12-L14).
""",
    )
    commit_path(hub, page)
    base = run_git(hub, "rev-parse", "HEAD")
    configure(settings_path)
    queue_before = (hub.state / "queue.sqlite").read_bytes()
    assert call(settings_path, "check-retirement", "wiki/old") == 1
    failures = json.loads(capsys.readouterr().out)["failures"]
    assert {item["citation"]: (item["source"], item["reason"]) for item in failures[path]} == {
        excerpt: (grouped.path, "due")
    }
    assert (hub.state / "queue.sqlite").read_bytes() == queue_before

    with closing(queue.open_db(hub)) as db:
        queue.settle(db, grouped.source_id, grouped.version, "skipped", "nothing to file", now=datetime.now(UTC))
    page.unlink()
    commit_path(hub, page)
    config = settings_path.read_text(encoding="utf-8")
    settings_path.write_text(config.replace("[reader]", f'[reader]\nretired_tree = "{base}"'), encoding="utf-8")
    assert call(settings_path, "check-retirement", path) == 0
    assert not json.loads(capsys.readouterr().out)["failures"]
