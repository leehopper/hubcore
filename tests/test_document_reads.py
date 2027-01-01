from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from test_librarian import model, root
from test_sample import configure, judge

from hubcore import binding, corrections, documents, health, index, librarian, queue, reader, sample, versions
from hubcore.cli import main
from hubcore.document_reads import PREFIX, source_for
from hubcore.document_reads import offer as offer_reads
from hubcore.publish import filing_id
from hubcore.records import cited_lines, parse
from hubcore.requeue import requeue
from hubcore.settings import Settings, load

FIRST = "Draft: The first shipment should leave on Friday."
SECOND = "The last shipment may leave on Monday."
WORDS = "The date was approved yesterday."
DAY = datetime(2025, 1, 1, 10, tzinfo=UTC)


def offer(settings: Settings, text: str, day: int, upstream: str = "file", scope: str = "scope-a") -> str:
    sha = hashlib.sha256(text.encode()).hexdigest()
    path = settings.root / settings.layout.sources / f"{sha}.md"
    path.write_text("---\ntitle: extract only\n---\n" + text)
    item = documents.Share(
        str(day),
        sha,
        DAY + timedelta(days=day),
        "thread.md",
        "sender",
        WORDS,
        "Shipping draft",
        "",
        "",
        str(path.relative_to(settings.root)),
        upstream,
        scope,
    )
    (result,) = documents.offer(settings, [item])
    return result.uid


def configured(path: Path, body: str) -> tuple[Settings, Path]:
    log = model(path, body)
    with path.open("a") as stream:
        stream.write('read_documents_from = "2025-01-01"\n')
    return load(path), log


def yesterday(settings: Settings, db: sqlite3.Connection, uid: str) -> None:
    page = documents.scan(settings)[uid]
    assert queue.enqueue(db, source_for(settings, page, page.versions[0], datetime.now(UTC) - timedelta(days=1)))


@pytest.mark.parametrize("join", [False, True])
def test_revision(hub: Settings, settings_path: Path, join: bool) -> None:
    settings, log = configured(
        settings_path,
        f"""
records = [record(quote={FIRST!r}, statement='First shipment.')]
if {SECOND!r} in prompt:
    records.append(record(quote={SECOND!r}, statement='Last shipment.'))
reply = dict(outcome='records', records=records)
""",
    )
    words = "The first shipment was cancelled."
    target = offer(settings, "Old plan", 0, "target") if join else ""
    uid = offer(settings, FIRST, 1)
    documents.record_binding(settings, uid, documents.Verdict("new", "", (), "A draft."))
    with closing(queue.open_db(settings)) as db:
        yesterday(settings, db, uid)
        assert offer(settings, "Interim plan", 2) == uid
        assert offer_reads(settings, db) == 0
        assert librarian.intake(settings, db).landed == 1
        file, line, citation = next(cited_lines(settings))
        if join:
            identifier = filing_id(settings, file, line)
            source = queue.get(db, *citation)
            assert source
            item, content = corrections.prepare(
                source, source.version, (identifier,), words, source.seen_at.date(), False
            )
            path = settings.root / item.source.path
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
            documents.record_binding(settings, target, documents.Verdict("new", "", (), "A draft."))
            documents.record_binding(settings, uid, documents.Verdict("bind", target, (), "A draft."))
            uid = target
        assert offer(settings, FIRST + "\n" + SECOND, 3, "target" if join else "file") == uid
        assert librarian.intake(settings, db).landed == 1
        assert len(list(cited_lines(settings))) == 2
        assert offer_reads(settings, db) == 0
    first, second = map(json.loads, log.read_text().splitlines())
    assert "This document was read before" not in first
    assert "Interim plan" not in second
    assert FIRST + "\n" + versions.OPEN + "\n" + SECOND in second
    assert "Records already filed from this document" in second
    if join:
        assert line in second and words in second
    else:
        assert second.endswith(line)


def test_replaced_wording_follows_a_skipped_read(hub: Settings, settings_path: Path) -> None:
    settings, log = configured(settings_path, "reply=dict(outcome='skip', records=[], skip_reason='reference')")
    uid = offer(settings, "Title\n" + FIRST, 0)
    documents.record_binding(settings, uid, documents.Verdict("new", "", (), "A draft."))
    with closing(queue.open_db(settings)) as db:
        yesterday(settings, db, uid)
        assert librarian.intake(settings, db).skipped == 1
        offer(settings, "Title\n" + SECOND, 1)
        assert librarian.intake(settings, db).skipped == 1
    first, second = map(json.loads, log.read_text().splitlines())
    assert "earlier wording" not in first
    assert second.endswith("Never quote from the earlier wording.\n" + FIRST)


def test_skip_judge_sees_revision_context(hub: Settings, settings_path: Path) -> None:
    settings, log = configured(
        settings_path,
        f"""
if {SECOND!r} in prompt:
    reply = dict(outcome='skip', records=[], skip_reason='reference')
else:
    reply = dict(outcome='records', records=[record(quote={FIRST!r})])
""",
    )
    uid = offer(settings, FIRST, 0)
    documents.record_binding(settings, uid, documents.Verdict("new", "", (), "A draft."))
    with closing(queue.open_db(settings)) as db:
        yesterday(settings, db, uid)
        assert librarian.intake(settings, db).landed == 1
        offer(settings, SECOND, 1)
        assert librarian.intake(settings, db).skipped == 1
    review = judge(settings_path, "judge", "")
    configure(settings_path, "judge")
    assert main(["--settings", str(settings_path), "sample", "--dry-run"]) == 0
    writer = json.loads(log.read_text().splitlines()[-1])
    check = next(prompt for prompt in map(json.loads, review.read_text().splitlines()) if "Skip reason:" in prompt)
    assert "The earlier wording of the marked parts comes next. A fact" in check
    assert "agreement does.\n" + FIRST in check
    assert check.endswith(writer[writer.index("Records already filed from this document") :])


@pytest.mark.parametrize("again", ["skipped", "earlier", "later"])
def test_reread_keeps_other_versions(hub: Settings, settings_path: Path, again: str) -> None:
    settings, log = configured(
        settings_path,
        f"""
quote = {SECOND!r} if {SECOND!r} in prompt else {FIRST!r}
reply = dict(outcome='records', records=[record(quote=quote)])
if {again!r} == 'skipped' and quote == {SECOND!r}:
    reply = dict(outcome='skip', records=[], skip_reason='reference')
""",
    )
    uid = offer(settings, FIRST, 0)
    documents.record_binding(settings, uid, documents.Verdict("new", "", (), "A draft."))
    with closing(queue.open_db(settings)) as db:
        yesterday(settings, db, uid)
        assert librarian.intake(settings, db).landed == 1
        first = next(cited_lines(settings))
        offer(settings, SECOND, 1)
        result = librarian.intake(settings, db)
        doubted, kept = "", first[1]
        if again == "skipped":
            assert result.skipped == 1
            row = queue.get(db, PREFIX + uid, documents.scan(settings)[uid].latest[:16])
            assert row and queue.reopen_skip(settings, row, "Check the shipment.")
        else:
            assert result.landed == 1
            second = next(row for row in cited_lines(settings) if row[1] != first[1])
            (_, doubted, citation), (_, kept, _) = (second, first) if again == "later" else (first, second)
            assert queue.reopen(settings, *citation, [doubted.split()[1] + " needs checking"])
        librarian.intake(settings, db)
    prompt = json.loads(log.read_text().splitlines()[-1])
    filed, _, questioned = prompt.split("Kept records (by subject)")[1].partition("Doubted records (by subject)")
    assert kept in filed and kept not in questioned and doubted in questioned
    marked = versions.OPEN + "\n" + SECOND in prompt and prompt.endswith("from the earlier wording.\n" + FIRST)
    assert marked == (again == "skipped")


def test_join_after_offer(hub: Settings, settings_path: Path) -> None:
    settings, log = configured(settings_path, f"reply=dict(outcome='records', records=[record(quote={FIRST!r})])")
    target = offer(settings, "Old plan", 0, "target")
    uid = offer(settings, FIRST, 1, scope="")
    documents.record_binding(settings, uid, documents.Verdict("new", "", (), "A draft."))
    with closing(queue.open_db(settings)) as db:
        yesterday(settings, db, uid)
        assert librarian.intake(settings, db).landed == 1
        _, line, _ = next(cited_lines(settings))
        documents.record_binding(settings, target, documents.Verdict("new", "", (), "A draft."))
        documents.record_binding(settings, uid, documents.Verdict("bind", target, (), "A draft."))
        assert offer_reads(settings, db) == 0
        offer(settings, FIRST + "\n" + SECOND, 2, "target")
        assert offer_reads(settings, db) == 1
        into = offer(settings, "First plan", -1, "into")
        documents.record_binding(settings, into, documents.Verdict("new", "", (), "A draft."))
        documents.record_binding(settings, target, documents.Verdict("bind", into, (), "A draft."))
        librarian.intake(settings, db)
    assert json.loads(log.read_text().splitlines()[-1]).endswith(line)


def test_unchanged_extract(hub: Settings, settings_path: Path) -> None:
    settings, log = configured(settings_path, "reply=dict(outcome='skip', records=[], skip_reason='reference')")
    uid = offer(settings, FIRST, 0)
    documents.record_binding(settings, uid, documents.Verdict("new", "", (), "A draft."))
    with closing(queue.open_db(settings)) as db:
        yesterday(settings, db, uid)
        assert librarian.intake(settings, db).skipped == 1
        settings = replace(
            settings, librarian=replace(settings.librarian, read_documents_from=(DAY + timedelta(days=2)).date())
        )
        offer(settings, FIRST + "  ", 1)
        assert librarian.intake(settings, db).calls == 0
        row = queue.get(db, PREFIX + uid, documents.scan(settings)[uid].latest[:16])
        assert row and row.reason == queue.NOTHING_NEW
    assert len(log.read_text().splitlines()) == 1


def test_same_day_edits_wait(hub: Settings, settings_path: Path) -> None:
    settings, log = configured(
        settings_path,
        f"""
if 'new_file' in prompt:
    reply = dict(decision='new', candidate=0, subjects=[], description='A draft.')
else:
    quote = {FIRST!r}
    reply = dict(outcome='records', records=[record(kind='proposal',quote=quote)])
""",
    )
    with settings_path.open("a") as stream:
        stream.write(
            'model_family = "backup"\n[[librarian.writers]]\nprefixes = ["document-text:"]\n'
            'name = "preferred"\nmodel_family = "primary"\nfallback = "default"\n'
            f"command = {json.dumps([str(settings_path.parent / 'absent')])}\n"
        )
    settings = load(settings_path)
    uid = offer(settings, "1. " + FIRST, 0)
    with closing(queue.open_db(settings)) as db:
        assert librarian.intake(settings, db).calls == 0
        assert binding.bind(settings, db).judged == 1
        (pending,) = queue.due(db, -1)
        assert pending.family == "document-text" and pending.scope == "scope-a"
        stats = librarian.intake(settings, db)
        assert stats.landed == 1 and stats.blocked_writers[0].sources == 1
        assert offer(settings, "1. " + FIRST, 1) == uid
        assert librarian.intake(settings, db).calls == 0
        assert offer(settings, "1. " + FIRST + "\n" + SECOND, 2) == uid
        assert librarian.intake(settings, db).calls == 0
        assert not queue.get(db, PREFIX + uid, documents.scan(settings)[uid].latest[:16])
        records = [parse(line, path.parent.parent.name) for path, line, _ in cited_lines(settings)]
        assert len(records) == 1
        with closing(index.open_db(settings, readonly=False)) as catalog:
            index.refresh(settings, catalog)
            for entry in records:
                assert entry and entry.kind == "proposal"
                result = reader.read(settings, catalog, f"{entry.source_id}@{entry.version}")
                assert result.version.startswith(entry.version) and entry.quote in result.text
    binding_call, first = map(json.loads, log.read_text().splitlines())
    assert "twelve" not in binding_call
    assert all(value in first for value in ("Shipping draft", "thread.md", "2025-01-01", WORDS, "twelve"))
    assert "extract only" not in first


@pytest.mark.parametrize("reason", ["quote_missing", "scope_mismatch"])
def test_refusal(hub: Settings, settings_path: Path, reason: str) -> None:
    quote = WORDS if reason == "quote_missing" else FIRST
    subject = root(hub, "scope-b" if reason == "scope_mismatch" else "scope-a").uid
    settings, log = configured(
        settings_path, f"reply = dict(outcome='records', records=[record(subject={subject!r}, quote={quote!r})])"
    )
    uid = offer(hub, FIRST, 0)
    documents.record_binding(settings, uid, documents.Verdict("new", "", (), "A draft."))
    offer(settings, FIRST + "\n" + SECOND, 1)
    settings = replace(
        settings, librarian=replace(settings.librarian, read_documents_from=(DAY + timedelta(days=1)).date())
    )
    with closing(queue.open_db(settings)) as db:
        assert librarian.intake(settings, db).calls == 2
        (row,) = queue.due(db, -1)
        assert row.state == "retrying" and reason in row.reason
        assert not list(cited_lines(settings))
    assert len(log.read_text().splitlines()) == 2


def test_date_window(hub: Settings, settings_path: Path) -> None:
    uid = offer(hub, FIRST, 0)
    documents.record_binding(hub, uid, documents.Verdict("new", "", (), "A draft."))
    offer(hub, SECOND, 1)
    settings, log = configured(settings_path, "reply=dict(outcome='skip', records=[], skip_reason='reference')")
    newer = replace(
        settings, librarian=replace(settings.librarian, read_documents_from=(DAY + timedelta(days=1)).date())
    )
    with closing(queue.open_db(settings)) as db:
        assert offer_reads(hub, db) == 0
        assert offer_reads(newer, db) == 1
        assert offer_reads(newer, db) == 0
        assert (
            librarian.intake(
                replace(settings, librarian=replace(settings.librarian, read_documents_from=None)), db
            ).skipped
            == 1
        )
        assert offer_reads(settings, db) == 0
    assert SECOND in log.read_text() and FIRST not in log.read_text()


def test_newest_at_offer(hub: Settings, settings_path: Path) -> None:
    settings, log = configured(settings_path, "reply=dict(outcome='skip', records=[], skip_reason='reference')")
    uid = offer(settings, FIRST, 0)
    offer(settings, SECOND, 1)
    documents.record_binding(settings, uid, documents.Verdict("new", "", (), "A draft."))
    with closing(queue.open_db(settings)) as db:
        assert librarian.intake(settings, db).skipped == 1
        assert not offer_reads(settings, db)
    assert SECOND in log.read_text() and FIRST not in log.read_text()


def test_missing_extract_reaches_attention_without_a_call(hub: Settings, settings_path: Path) -> None:
    settings, log = configured(settings_path, "reply=dict(outcome='skip', records=[], skip_reason='reference')")
    broken = offer(settings, FIRST, 0)
    documents.record_binding(settings, broken, documents.Verdict("new", "", (), "A draft."))
    page = documents.scan(settings)[broken]
    (settings.root / page.versions[0].extract).unlink()
    with closing(queue.open_db(settings)) as db:
        for _ in range(settings.queue.max_attempts):
            assert librarian.intake(settings, db).calls == 0
        row = queue.get(db, PREFIX + broken, page.latest[:16])
        assert row and row.state == "attention" and row.reason == "source_missing"
    assert not log.exists()


def test_binding_joins_before_the_first_read(hub: Settings, settings_path: Path) -> None:
    settings, log = configured(settings_path, "reply=dict(outcome='skip', records=[], skip_reason='reference')")
    settings = replace(
        settings, librarian=replace(settings.librarian, read_documents_from=(DAY + timedelta(days=1)).date())
    )
    kept = offer(hub, FIRST, 0)
    documents.record_binding(hub, kept, documents.Verdict("new", "", (), "A draft."))
    other = offer(settings, SECOND, 1, "revision")
    page = documents.scan(settings)[other]
    assert other != kept
    documents.record_binding(settings, other, documents.Verdict("bind", kept, (), "A draft."))
    with closing(queue.open_db(settings)) as db:
        assert librarian.intake(settings, db).skipped == 1
        row = queue.get(db, PREFIX + kept, page.latest[:16])
        assert row and row.reason == "reference"
        assert not queue.get(db, PREFIX + other, page.latest[:16])
        monitored = replace(settings, health=replace(settings.health, gaps=(("document-text", 1),)))
        assert not [item for item in health.check(monitored, db, datetime.now(UTC)) if item.code == "quiet"]
    assert SECOND in log.read_text()
    checked = judge(settings_path, "review", "reply = dict(supported='yes', reason='')")
    configure(settings_path, "review")
    assert main(["--settings", str(settings_path), "sample"]) == 0
    taken = sample.load(settings)
    assert taken and [result.family for result in taken.verdicts] == ["document-text"]
    material = json.loads(checked.read_text())
    assert SECOND in material and FIRST not in material


@pytest.mark.parametrize("decision", ["bind", "unsure"])
def test_filed_evidence_survives_binding(hub: Settings, settings_path: Path, decision: str) -> None:
    settings, _ = configured(settings_path, f"reply=dict(outcome='records', records=[record(quote={FIRST!r})])")
    target = offer(hub, SECOND, 0)
    documents.record_binding(hub, target, documents.Verdict("new", "", (), "Earlier draft."))
    uid = offer(settings, FIRST, 1, "revision")
    documents.record_binding(settings, uid, documents.Verdict("new", "", (), "Later draft."))
    settings = replace(
        settings, librarian=replace(settings.librarian, read_documents_from=(DAY + timedelta(days=1)).date())
    )
    with closing(queue.open_db(settings)) as db:
        assert librarian.intake(settings, db).landed == 1
        _, _, (key, version) = next(cited_lines(settings))
        documents.record_binding(settings, uid, documents.Verdict(decision, target, (), "A draft."))
        assert librarian.intake(settings, db).calls == 0
        row = queue.get(db, key, version)
        assert row and versions.cited_text(settings, row) == FIRST
        assert not queue.get(db, PREFIX + target, version)
        with closing(index.open_db(settings, readonly=False)) as catalog:
            assert FIRST in reader.read(settings, catalog, f"{key}@{version}").text
    recovered = replace(settings, state=settings.state.parent / "restored")
    with closing(queue.open_db(recovered)) as rebuilt:
        requeue(recovered, rebuilt)
        original = queue.get(rebuilt, key, version)
        assert original and versions.cited_text(recovered, original) == FIRST
        assert not offer_reads(recovered, rebuilt)


def test_scope_follows_a_later_share(hub: Settings, settings_path: Path) -> None:
    settings, _ = configured(settings_path, f"reply=dict(outcome='records', records=[record(quote={FIRST!r})])")
    uid = offer(settings, FIRST, 0, scope="")
    documents.record_binding(settings, uid, documents.Verdict("new", "", (), "A draft."))
    with closing(queue.open_db(settings)) as db:
        offer_reads(settings, db)
        (pending,) = queue.due(db, -1)
        assert pending.scope == "shared"
        assert offer(settings, FIRST, 1) == uid
        assert librarian.intake(settings, db).landed == 1
        finished = queue.get(db, pending.source_id, pending.version)
        assert finished and finished.scope == "scope-a"


def test_the_same_file_in_two_scopes_is_two_reads(hub: Settings, settings_path: Path) -> None:
    settings, _ = configured(settings_path, "reply=dict(outcome='skip', records=[], skip_reason='reference')")
    one = offer(settings, FIRST, 0, "one", "scope-a")
    two = offer(settings, FIRST, 1, "two", "scope-b")
    assert one != two
    for uid in (one, two):
        documents.record_binding(settings, uid, documents.Verdict("new", "", (), "A draft."))
    with closing(queue.open_db(settings)) as db:
        assert offer_reads(settings, db) == 2
        assert offer_reads(settings, db) == 0
        assert {(row.source_id, row.scope) for row in queue.due(db, -1)} == {
            (PREFIX + one, "scope-a"),
            (PREFIX + two, "scope-b"),
        }


def test_a_long_extract_in_parts_is_read_whole_in_one_call(hub: Settings, settings_path: Path) -> None:
    settings, log = configured(settings_path, "reply=dict(outcome='skip', records=[], skip_reason='reference')")
    search = replace(settings.search, same_document=(r"\.part-\d+",))
    settings = replace(settings, search=search, librarian=replace(settings.librarian, part_chars=80))
    text = (FIRST + "\n\n") * 3 + "The last ship"
    uid = offer(settings, text, 0)
    sha = hashlib.sha256(text.encode()).hexdigest()
    part = settings.root / settings.layout.sources / f"{sha}.part-0002.md"
    part.write_text("---\npart: 2\n---\n\nment may leave on Monday.\n")
    documents.record_binding(settings, uid, documents.Verdict("new", "", (), "A draft."))
    with closing(queue.open_db(settings)) as db:
        assert librarian.intake(settings, db).calls == 1
    (prompt,) = [p for p in map(json.loads, log.read_text().splitlines()) if FIRST in p]
    assert "The last shipment may leave on Monday." in prompt


def test_the_header_names_the_version_and_any_sensitive_share(hub: Settings, settings_path: Path) -> None:
    settings, log = configured(settings_path, "reply=dict(outcome='skip', records=[], skip_reason='reference')")
    uid = ""
    for day, text, label, sensitive in ((0, FIRST, "Plan draft", True), (1, SECOND, "Plan signed", False)):
        sha = hashlib.sha256(text.encode()).hexdigest()
        path = settings.root / settings.layout.sources / f"{sha}.md"
        path.write_text("---\ntitle: extract only\n---\n" + text)
        extract = str(path.relative_to(settings.root))
        when = DAY + timedelta(days=day)
        share = documents.Share(
            str(day),
            sha,
            when,
            "thread.md",
            "sender",
            WORDS,
            "Plan",
            label,
            "",
            extract,
            "file",
            "scope-a",
            (),
            sensitive,
        )
        (result,) = documents.offer(settings, [share])
        uid = result.uid
    documents.record_binding(settings, uid, documents.Verdict("new", "", (), "A plan."))
    with closing(queue.open_db(settings)) as db:
        assert librarian.intake(settings, db).calls == 1
    (prompt,) = [p for p in map(json.loads, log.read_text().splitlines()) if SECOND in p]
    assert "Plan signed" in prompt and "Plan draft" not in prompt
    assert "sharing context is sensitive" in prompt


def test_a_very_long_extract_is_never_offered(hub: Settings, settings_path: Path) -> None:
    settings, log = configured(settings_path, "reply=dict(outcome='skip', records=[], skip_reason='reference')")
    settings = replace(settings, librarian=replace(settings.librarian, part_chars=80))
    long = "".join(f"Row {n}: the shipment count stayed the same this week.\n\n" for n in range(40))
    uid = offer(settings, long, 0)
    documents.record_binding(settings, uid, documents.Verdict("new", "", (), "A sheet."))
    with closing(queue.open_db(settings)) as db:
        assert offer_reads(settings, db) == 0
        assert librarian.intake(settings, db).calls == 0
        assert not queue.due(db, -1)
    assert not log.exists() or not log.read_text()


def test_the_same_file_on_two_pages_of_one_scope_is_one_read(hub: Settings, settings_path: Path) -> None:
    settings, _ = configured(settings_path, "reply=dict(outcome='skip', records=[], skip_reason='reference')")
    one = offer(settings, FIRST, 0, "one")
    two = offer(settings, FIRST, 1, "two")
    assert one != two
    for uid in (one, two):
        documents.record_binding(settings, uid, documents.Verdict("new", "", (), "A draft."))
    with closing(queue.open_db(settings)) as db:
        assert offer_reads(settings, db) == 1
        assert offer_reads(settings, db) == 0


def test_custom_template_stays_whole(hub: Settings, settings_path: Path) -> None:
    settings, log = configured(settings_path, "reply=dict(outcome='skip', records=[], skip_reason='reference')")
    custom = settings_path.parent / "complete.md"
    template = "<!-- section: document -->\nCustom rule.\n<!-- end: document -->\n{header}\n{text}"
    custom.write_text(template)
    settings = replace(settings, librarian=replace(settings.librarian, writer_prompt=custom))
    uid = offer(settings, FIRST, 0)
    documents.record_binding(settings, uid, documents.Verdict("new", "", (), "A draft."))
    with closing(queue.open_db(settings)) as db:
        assert librarian.intake(settings, db).skipped == 1
    prompt = json.loads(log.read_text())
    assert prompt.startswith(template.split("{header}")[0])
    assert FIRST in prompt and "twelve" not in prompt
