from __future__ import annotations

import hashlib
import json
import sys
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from hubcore import binding, documents, health, librarian, queue
from hubcore.cli import main
from hubcore.layout import subjects
from hubcore.scope import add_subject
from hubcore.settings import Settings, load

START = datetime(2026, 10, 1, 9, 0, tzinfo=UTC)
PLAN = "Release plan for the seed library. " * 20


def writer(settings_path: Path, replies: dict[str, dict[str, object]]) -> Path:
    """A fake model that answers by the new file's name, or by `name#count` of candidates when given."""
    script = settings_path.parent / "binder.py"
    log = settings_path.parent / "bind-prompts.jsonl"
    script.write_text(
        "import json, sys\nfrom pathlib import Path\nprompt = sys.stdin.read()\n"
        f"with Path({str(log)!r}).open('a') as out:\n    out.write(json.dumps(prompt) + '\\n')\n"
        "case = json.loads(prompt.split('\\nSource\\n', 1)[1].split('\\n\\nYour last reply', 1)[0])\n"
        f"replies = json.loads({json.dumps(json.dumps(replies))})\n"
        "name = case['new_file']['file_name']\n"
        "print(json.dumps(replies.get(f\"{name}#{len(case['candidates'])}\", replies.get(name))))\n",
        encoding="utf-8",
    )
    with settings_path.open("a") as stream:
        stream.write(f"\n[librarian]\ncommand = {json.dumps([sys.executable, str(script)])}\ntimeout = 10\n")
    return log


def shared(hub: Settings, name: str, text: str, hour: int, **fields: object) -> documents.Outcome:
    content = text.encode()
    sha = hashlib.sha256(content).hexdigest()
    folder = hub.root / hub.layout.sources
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{sha[:16]}.extract.md").write_text(text, encoding="utf-8")
    (folder / "thread.md").write_text("Here is the plan for the garden fair.", encoding="utf-8")
    row: dict[str, object] = {
        "token": f"t-{sha[:12]}",
        "sha": sha,
        "shared_at": (START + timedelta(hours=hour)).isoformat(),
        "place": f"{hub.layout.sources}/thread.md",
        "by": "U1",
        "words": "updated plan",
        "title": name,
        "label": name,
        "extract": f"{hub.layout.sources}/{sha[:16]}.extract.md",
    }
    return documents.offer(hub, [documents.share(hub, row | fields)])[0]


def bind(settings_path: Path) -> binding.BindStats:
    settings = load(settings_path)
    with closing(queue.open_db(settings)) as db:
        return binding.bind(settings, db)


def page(hub: Settings, uid: str) -> str:
    return (hub.root / hub.layout.documents / f"{uid}.md").read_text(encoding="utf-8")


def root_id(hub: Settings, scope: str) -> str:
    return next(s.uid for s in subjects(hub).values() if s.type == "root" and s.scope == scope)


@pytest.mark.parametrize("stats", [False, True])
def test_a_blocked_document_writer_uses_its_fallback(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str], stats: bool
) -> None:
    doc = shared(hub, "plan.md", PLAN, 0)
    writer(
        settings_path,
        {
            "plan.md": {
                "decision": "new",
                "candidate": 0,
                "subjects": [root_id(hub, "shared")],
                "description": "A release plan.",
            }
        },
    )
    with settings_path.open("a") as stream:
        stream.write(
            '\nmodel_family = "backup-family"\n[[librarian.writers]]\nprefixes = ["document:"]\n'
            'name = "primary"\nmodel_family = "primary-family"\nfallback = "default"\n'
            f"command = {json.dumps([str(settings_path.parent / 'absent-binder')])}\n"
        )
    assert main(["--settings", str(settings_path), "bind", *(["--stats"] if stats else [])]) == 0
    output = capsys.readouterr().out
    if stats:
        counts = json.loads(output)
        assert not counts["call_failed"]
        assert counts["blocked_writers"] == [{"writer": "primary", "fallback": "default", "sources": 1}]
    else:
        assert output == ""
    assert "A release plan." in page(hub, doc.uid)
    with closing(queue.open_db(hub)) as db:
        assert not queue.due(db, -1, family=documents.FAMILY)


def test_a_revision_joins_the_earlier_document_and_its_page_becomes_a_stub(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    first = shared(hub, "plan-v1.md", PLAN + "Draft one.", 0)
    second = shared(hub, "plan-v2.md", PLAN + "Draft two.", 5)
    root = root_id(hub, "shared")
    described = {"subjects": [root], "description": "The garden fair plan. For the planting team."}
    writer(
        settings_path,
        {
            "plan-v1.md": {"decision": "new", "candidate": 0, **described},
            "plan-v2.md": {"decision": "bind", "candidate": 1, **described},
        },
    )
    stats = bind(settings_path)
    assert (stats.judged, stats.joined) == (1, 1)
    known = documents.scan(hub)
    assert set(known) == {first.uid}
    joined = known[first.uid]
    assert len(joined.versions) == 2
    assert joined.latest == hashlib.sha256((PLAN + "Draft two.").encode()).hexdigest()
    assert joined.binding == "judged" and joined.subjects == (root,)
    assert joined.description == "The garden fair plan. For the planting team."
    assert f'into: "{first.uid}"' in page(hub, second.uid) and "- v " not in page(hub, second.uid)
    assert documents.stubs(hub) == {second.uid: first.uid}
    # The joined page's old path still opens its versions, now on the page it joined.
    searched = '[[search.folders]]\npath = "documents"\nkind = "document"\n[adapter]'
    settings_path.write_text(settings_path.read_text().replace("[adapter]", searched), encoding="utf-8")
    assert main(["--settings", str(settings_path), "index"]) == 0
    capsys.readouterr()
    old = f"{hub.layout.documents}/{second.uid}.md"
    assert main(["--settings", str(settings_path), "read", old, "--version", joined.latest[:16]]) == 0
    opened = json.loads(capsys.readouterr().out)
    assert opened["code"] == "found" and "Draft two." in opened["text"]
    # A repost of the joined file's bytes finds the document it joined.
    again = shared(hub, "plan-v2.md", PLAN + "Draft two.", 9, token="t-repost")
    assert (again.code, again.uid) == ("occurrence", first.uid)


def test_a_new_revision_of_a_joined_cloud_file_lands_on_the_page_it_joined(hub: Settings, settings_path: Path) -> None:
    first = shared(hub, "plan.gdoc", PLAN + "Draft one.", 0, upstream="gdoc:a")
    shared(hub, "plan copy.gdoc", PLAN + "Draft two.", 5, upstream="gdoc:b")
    described = {"subjects": [], "description": "The garden fair plan. For the planting team."}
    writer(
        settings_path,
        {
            "plan.gdoc": {"decision": "new", "candidate": 0, **described},
            "plan copy.gdoc": {"decision": "bind", "candidate": 1, **described},
        },
    )
    bind(settings_path)
    later = shared(hub, "plan copy.gdoc", PLAN + "Draft three.", 9, upstream="gdoc:b")
    assert later.uid == first.uid
    assert set(documents.scan(hub)) == {first.uid}


def test_an_old_path_opens_the_live_page_after_two_joins(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    first = shared(hub, "plan-v1.md", PLAN + "Draft one.", 0)
    middle = shared(hub, "plan-v2.md", PLAN + "Draft two.", 5)
    last = shared(hub, "plan-v3.md", PLAN + "Draft three.", 9)
    known = documents.scan(hub)
    # The middle page absorbed the last, then was itself joined into the first.
    (hub.root / hub.layout.documents / f"{last.uid}.md").write_text(
        documents.render_stub(known[last.uid], middle.uid), encoding="utf-8"
    )
    (hub.root / hub.layout.documents / f"{middle.uid}.md").write_text(
        documents.render_stub(known[middle.uid], first.uid), encoding="utf-8"
    )
    searched = '[[search.folders]]\npath = "documents"\nkind = "document"\n[adapter]'
    settings_path.write_text(settings_path.read_text().replace("[adapter]", searched), encoding="utf-8")
    assert main(["--settings", str(settings_path), "index"]) == 0
    capsys.readouterr()
    assert main(["--settings", str(settings_path), "read", f"{hub.layout.documents}/{last.uid}.md"]) == 0
    opened = json.loads(capsys.readouterr().out)
    assert opened["code"] == "found" and opened["path"] == f"{hub.layout.documents}/{first.uid}.md"


def test_a_join_that_changes_the_latest_version_is_judged_again_once(hub: Settings, settings_path: Path) -> None:
    first = shared(hub, "plan-v1.md", PLAN + "Draft one.", 0)
    shared(hub, "plan-v2.md", PLAN + "Draft two.", 5)
    log = writer(
        settings_path,
        {
            "plan-v1.md": {"decision": "new", "candidate": 0, "subjects": [], "description": "A plan. For the team."},
            "plan-v2.md": {"decision": "bind", "candidate": 1, "subjects": [], "description": "Another. For them."},
            "plan-v2.md#0": {"decision": "new", "candidate": 0, "subjects": [], "description": "Another. For them."},
        },
    )
    bind(settings_path)
    calls = len(log.read_text().splitlines())
    again = bind(settings_path)
    assert again.calls == 1 and again.judged == 1
    # The description is written once, so the second judgment keeps the first.
    assert documents.scan(hub)[first.uid].description == "A plan. For the team."
    assert bind(settings_path).calls == 0
    assert len(log.read_text().splitlines()) == calls + 1


def test_unsure_keeps_a_new_document_naming_the_candidate(hub: Settings, settings_path: Path) -> None:
    first = shared(hub, "plan-v1.md", PLAN + "Draft one.", 0)
    second = shared(hub, "plan-v2.md", PLAN + "Draft two.", 5)
    described = {"subjects": [], "description": "A plan. For the team."}
    writer(
        settings_path,
        {
            "plan-v1.md": {"decision": "new", "candidate": 0, **described},
            "plan-v2.md": {"decision": "unsure", "candidate": 1, **described},
        },
    )
    assert bind(settings_path).unsure == 1
    later = documents.scan(hub)[second.uid]
    assert (later.binding, later.related) == ("unsure", (first.uid,))
    assert len(documents.scan(hub)[first.uid].versions) == 1


def test_another_scopes_document_is_never_a_candidate(hub: Settings, settings_path: Path) -> None:
    shared(hub, "plan-v1.md", PLAN + "Draft one.", 0, scope="scope-a")
    shared(hub, "plan-v2.md", PLAN + "Draft two.", 5, scope="scope-b")
    described = {"subjects": [], "description": "A plan. For the team."}
    log = writer(
        settings_path,
        {name: {"decision": "new", "candidate": 0, **described} for name in ("plan-v1.md", "plan-v2.md")},
    )
    bind(settings_path)
    cases = [json.loads(json.loads(line).split("\nSource\n", 1)[1]) for line in log.read_text().splitlines()]
    assert all(case["candidates"] == [] for case in cases)


def test_binding_can_offer_and_link_a_person_with_keyed_intake(hub: Settings, settings_path: Path) -> None:
    ada = add_subject(hub, "Ada Jones", "person", "scope-a", ("email:ada@example.test",))
    document = shared(hub, "plan.md", PLAN, 0, scope="scope-a")
    log = writer(
        settings_path,
        {"plan.md": {"decision": "new", "candidate": 0, "subjects": [ada], "description": "A plan. For Ada."}},
    )
    with settings_path.open("a") as stream:
        stream.write('people_in_map = "keyed"\n')
    bind(settings_path)
    assert " | person | scope-a | Ada Jones" in log.read_text() and ada not in log.read_text()
    assert documents.scan(hub)[document.uid].subjects == (ada,)


def test_a_reply_naming_what_the_case_did_not_show_is_retried_then_needs_attention(
    hub: Settings, settings_path: Path
) -> None:
    only = shared(hub, "plan-v1.md", PLAN, 0)
    other = "0" * 26
    log = writer(
        settings_path,
        {"plan-v1.md": {"decision": "bind", "candidate": 3, "subjects": [other], "description": "A plan. For us."}},
    )
    hub = load(settings_path)
    first = bind(settings_path)
    assert (first.calls, first.refused) == (2, 1)
    retry = json.loads(log.read_text().splitlines()[-1])
    assert "candidate" in retry.split("Your last reply was rejected")[1]
    assert other in retry.split("Your last reply was rejected")[1]
    for _ in range(hub.queue.max_attempts - 1):
        bind(settings_path)
    with closing(queue.open_db(hub)) as db:
        held = queue.get(db, binding.source_id(only.uid), documents.scan(hub)[only.uid].latest[:16])
        assert held is not None and held.state == "attention"
        codes = [p.code for p in health.check(hub, db, datetime.now(UTC))]
    assert "attention" in codes
    assert documents.scan(hub)[only.uid].binding == "unjudged"


def test_intake_leaves_documents_to_their_own_pass(hub: Settings, settings_path: Path) -> None:
    shared(hub, "plan-v1.md", PLAN, 0)
    log = writer(settings_path, {})
    settings = load(settings_path)
    with closing(queue.open_db(settings)) as db:
        binding.queue_unjudged(settings, db, datetime.now(UTC))
        stats = librarian.intake(settings, db)
        assert stats.calls == 0 and queue.counts(db)["due"] == 1
    assert not log.exists()


def test_the_documents_command_queues_a_new_document(hub: Settings, settings_path: Path) -> None:
    text = "A new design overview."
    sha = hashlib.sha256(text.encode()).hexdigest()
    (hub.root / hub.layout.sources).mkdir(parents=True, exist_ok=True)
    (hub.root / hub.layout.sources / "design.extract.md").write_text(text, encoding="utf-8")
    (hub.root / hub.layout.sources / "thread.md").write_text("talk", encoding="utf-8")
    batch = hub.root.parent / "batch.jsonl"
    row = {
        "token": "t1",
        "sha": sha,
        "shared_at": START.isoformat(),
        "place": f"{hub.layout.sources}/thread.md",
        "by": "U1",
        "title": "design.md",
        "extract": f"{hub.layout.sources}/design.extract.md",
    }
    batch.write_text(json.dumps(row) + "\n", encoding="utf-8")
    assert main(["--settings", str(settings_path), "documents", "--batch", str(batch)]) == 0
    with closing(queue.open_db(hub)) as db:
        assert [s.family for s in queue.due(db, -1)] == [documents.FAMILY]


@pytest.mark.parametrize("decision", ["bind", "unsure"])
def test_a_bind_whose_target_went_to_another_scope_is_kept_apart(
    hub: Settings, settings_path: Path, decision: str
) -> None:
    first = shared(hub, "plan-v1.md", PLAN + "one", 0)
    second = shared(hub, "plan-v2.md", PLAN + "two", 5, scope="scope-a")
    third = shared(hub, "plan-v3.md", PLAN + "three", 9, scope="scope-b")
    described = {"subjects": [], "description": "A plan. For the team."}
    writer(
        settings_path,
        {
            "plan-v1.md": {"decision": "new", "candidate": 0, **described},
            # The second takes the first, which gives the first page scope-a.
            "plan-v2.md": {"decision": "bind", "candidate": 1, **described},
            "plan-v3.md": {"decision": decision, "candidate": 1, **described},
        },
    )
    bind(settings_path)
    known = documents.scan(hub)
    assert known[first.uid].scope == "scope-a" and second.uid not in known
    assert (known[third.uid].binding, known[third.uid].related) == ("unsure", ())


def test_a_reply_that_corrects_itself_is_read_as_its_last_object(hub: Settings, tmp_path: Path) -> None:
    script = tmp_path / "twice.py"
    first, last = {"decision": "new", "candidate": 0}, {"decision": "unsure", "candidate": 1}
    script.write_text(f"print({json.dumps(first)!r} + '\\n\\nWait, a safer answer.\\n\\n' + {json.dumps(last)!r})\n")
    assert librarian.call(hub, (sys.executable, str(script)), librarian.Prompt("case")).value == last


def test_a_candidates_sensitive_words_never_reach_another_files_call(hub: Settings, settings_path: Path) -> None:
    shared(hub, "plan-v1.md", PLAN + "Draft one.", 0, sensitive=True, words="private remark")
    shared(hub, "plan-v2.md", PLAN + "Draft two.", 5)
    described = {"subjects": [], "description": "A plan. For the team."}
    log = writer(
        settings_path,
        {name: {"decision": "new", "candidate": 0, **described} for name in ("plan-v1.md", "plan-v2.md")},
    )
    bind(settings_path)
    prompts = [json.loads(line) for line in log.read_text().splitlines()]
    assert len(prompts) == 2
    # The first file's own call keeps its words; as the second's candidate its words stay out.
    cases = {json.loads(p.split("\nSource\n", 1)[1])["new_file"]["file_name"]: p for p in prompts}
    first, second = cases["plan-v1.md"], cases["plan-v2.md"]
    assert "private remark" in first and "private remark" not in second
