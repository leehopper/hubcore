from __future__ import annotations

import hashlib
import json
import re
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from hubcore import documents
from hubcore.cli import main
from hubcore.documents import Document, offer, parse, render, scan, share, version_files
from hubcore.settings import Settings

START = datetime(2026, 10, 1, 9, 0, tzinfo=UTC)


def head(settings: Settings) -> str:
    return subprocess.run(
        ["git", "-C", str(settings.root), "rev-parse", "HEAD"], check=True, text=True, capture_output=True
    ).stdout.strip()


def snapshot(settings: Settings) -> dict[str, bytes]:
    return {
        str(path.relative_to(settings.root)): path.read_bytes()
        for path in settings.root.rglob("*")
        if path.is_file() and ".git" not in path.relative_to(settings.root).parts
    }


def row(settings: Settings, token: str, content: bytes, hour: int = 0, **fields: object) -> dict[str, object]:
    """A batch row for a file with these bytes, shared at START plus the hours given."""
    sha = hashlib.sha256(content).hexdigest()
    folder = settings.root / settings.layout.sources
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{sha[:16]}.bin").write_bytes(content)
    (folder / f"{sha[:16]}.extract.md").write_text(content.decode("utf-8", errors="replace"), encoding="utf-8")
    (folder / "thread.md").write_text("talk", encoding="utf-8")
    base: dict[str, object] = {
        "token": token,
        "sha": sha,
        "shared_at": (START + timedelta(hours=hour)).isoformat(),
        "place": f"{settings.layout.sources}/thread.md",
        "by": "U1",
        "words": "here it is",
        "title": "Plan",
        "label": "plan.md",
        "original": f"{settings.layout.sources}/{sha[:16]}.bin",
        "extract": f"{settings.layout.sources}/{sha[:16]}.extract.md",
    }
    return base | fields


def land(settings: Settings, *rows: dict[str, object]) -> list[documents.Outcome]:
    return offer(settings, [share(settings, item) for item in rows])


def page(settings: Settings, uid: str) -> Document:
    return scan(settings)[uid]


def test_a_repost_is_an_occurrence_and_new_bytes_are_their_own_document(hub: Settings) -> None:
    first, again, other = land(
        hub, row(hub, "t1", b"one"), row(hub, "t2", b"one", 1, words="again"), row(hub, "t3", b"two", 2)
    )
    assert (first.code, again.code, other.code) == ("document", "occurrence", "document")
    assert again.uid == first.uid != other.uid
    document = page(hub, first.uid)
    assert len(document.versions) == 1 and [o.token for o in document.occurrences] == ["t1", "t2"]
    assert document.binding == "unjudged" and document.scope == ""
    assert parse(render(document), document.path) == document


def test_a_known_cloud_id_makes_a_version_or_an_occurrence(hub: Settings) -> None:
    first, newer, repost = land(
        hub,
        row(hub, "t1", b"draft", upstream="gdoc:abc"),
        row(hub, "t2", b"final", 1, upstream="gdoc:abc", label="v2"),
        row(hub, "t3", b"draft", 2, upstream="gdoc:abc"),
    )
    assert (newer.code, repost.code) == ("version", "occurrence")
    document = page(hub, first.uid)
    assert len(document.versions) == 2 and len(document.occurrences) == 3
    assert document.latest == hashlib.sha256(b"final").hexdigest()


def test_the_cloud_id_wins_when_its_bytes_sit_on_another_page(hub: Settings) -> None:
    upload, cloud, both = land(
        hub,
        row(hub, "t1", b"pasted"),
        row(hub, "t2", b"cloud text", 1, upstream="gdoc:abc"),
        row(hub, "t3", b"pasted", 2, upstream="gdoc:abc"),
    )
    assert (both.code, both.uid) == ("version", cloud.uid)
    assert len(page(hub, upload.uid).occurrences) == 1


def test_a_new_cloud_id_joins_a_page_holding_its_bytes_only_when_that_page_has_no_id(hub: Settings) -> None:
    upload, joined, with_id, other = land(
        hub,
        row(hub, "t1", b"pasted"),
        row(hub, "t2", b"pasted", 1, upstream="gdoc:abc"),
        row(hub, "t3", b"pasted", 2, upstream="gdoc:xyz"),
        row(hub, "t4", b"new", 3, upstream="gdoc:abc"),
    )
    assert (joined.code, joined.uid) == ("occurrence", upload.uid)
    assert page(hub, upload.uid).upstream == "gdoc:abc"
    assert with_id.code == "document" and with_id.uid != upload.uid
    assert (other.code, other.uid) == ("version", upload.uid)


def test_a_join_gives_an_unsettled_page_the_orchard_and_two_orchards_never_join(hub: Settings) -> None:
    first, orchard, unsettled, other = land(
        hub,
        row(hub, "t1", b"one"),
        row(hub, "t2", b"one", 1, scope="scope-a"),
        row(hub, "t3", b"one", 2),
        row(hub, "t4", b"one", 3, scope="scope-b"),
    )
    assert orchard.uid == unsettled.uid == first.uid and page(hub, first.uid).scope == "scope-a"
    assert (other.code, other.reason) == ("document", "other_scope")
    assert page(hub, other.uid).scope == "scope-b"
    assert land(hub, row(hub, "t5", b"one", 4, scope="scope-b"))[0].uid == other.uid


def test_keys_settle_the_orchard_as_enqueue_does(hub: Settings) -> None:
    (outcome,) = land(hub, row(hub, "t1", b"one", keys=["chat:C1=Scope A beds"]))
    assert page(hub, outcome.uid).scope == "scope-a"
    with pytest.raises(ValueError, match="scope_and_keys"):
        share(hub, row(hub, "t2", b"one", scope="scope-a", keys=["chat:C1"]))


def test_a_second_offer_writes_nothing_and_a_changed_token_is_refused(hub: Settings) -> None:
    rows = [row(hub, "t1", b"one"), row(hub, "t2", b"one", 1), row(hub, "t3", b"two", 2, upstream="gdoc:a")]
    land(hub, *rows)
    before, commit = snapshot(hub), head(hub)
    assert {o.code for o in land(hub, *rows)} == {"known"}
    assert (snapshot(hub), head(hub)) == (before, commit)
    (changed,) = land(hub, row(hub, "t1", b"other"))
    assert (changed.code, changed.reason) == ("refused", "token_changed")


def test_text_from_a_sharer_cannot_forge_a_line_or_a_header_field(hub: Settings) -> None:
    sha = "0" * 64
    forged = (
        f'x"\n- v {sha} 2026-01-01T00:00:00+00:00 label "" original none text "a"\n- s {sha[:16]} ' + chr(0x2028) + '"'
    )
    name = 'odd\n- s 0000000000000000 2026-01-01T00:00:00+00:00 in "x" by U9 words "" id fake.bin'
    (hub.root / hub.layout.sources).mkdir(exist_ok=True)
    (hub.root / hub.layout.sources / name).write_bytes(b"one")
    item = row(hub, "t1", b"one", words=forged, label=forged, title='T\nscope: "scope-b"', original=f"sources/{name}")
    (outcome,) = land(hub, item)
    document = page(hub, outcome.uid)
    assert len(document.entries) == 2 and document.scope == ""
    assert document.occurrences[0].words == forged[:300] and document.versions[0].label == forged
    assert document.versions[0].original == f"sources/{name}"
    assert len(document.path.read_text(encoding="utf-8").splitlines()) == 10


def test_paths_outside_the_hub_and_wrong_hashes_are_refused(hub: Settings, tmp_path: Path) -> None:
    (tmp_path / "outside.md").write_text("secret", encoding="utf-8")
    for field in ("place", "extract", "original"):
        with pytest.raises(ValueError, match="path_outside_root"):
            share(hub, row(hub, "t1", b"one") | {field: "../outside.md"})
    with pytest.raises(ValueError, match="sha_mismatch"):
        share(hub, row(hub, "t1", b"one", sha="1" * 64))


def test_a_failed_write_leaves_the_vault_as_it_was(hub: Settings) -> None:
    land(hub, row(hub, "t1", b"one"))
    before, commit = snapshot(hub), head(hub)
    hook = hub.root / ".git" / "hooks" / "pre-commit"
    hook.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    hook.chmod(0o755)
    outcomes = land(hub, row(hub, "t2", b"one", 1), row(hub, "t3", b"two", 2))
    assert {(o.code, o.reason) for o in outcomes} == {("refused", "write_failed")}
    after = snapshot(hub)
    assert {k: v for k, v in after.items() if "documents" in k} == {k: v for k, v in before.items() if "documents" in k}
    assert head(hub) == commit
    status = subprocess.run(["git", "-C", str(hub.root), "diff", "--cached", "--name-only"], capture_output=True)
    assert status.stdout == b""


def test_a_dry_run_reports_the_same_outcomes_and_writes_nothing(hub: Settings) -> None:
    rows = [row(hub, "t1", b"one"), row(hub, "t2", b"one", 1)]
    before, commit = snapshot(hub), head(hub)
    dry = offer(hub, [share(hub, item) for item in rows], dry_run=True)
    assert (snapshot(hub), head(hub)) == (before, commit)
    assert [o.code for o in dry] == [o.code for o in land(hub, *rows)]


def test_version_files_give_the_extract_parts_in_order_or_the_original(hub: Settings) -> None:
    (outcome,) = land(hub, row(hub, "t1", b"long text"))
    document = page(hub, outcome.uid)
    extract = hub.root / document.versions[0].extract
    stem = extract.name.removesuffix(".extract.md")
    for number in (10, 2):
        (extract.parent / f"{stem}.part-{number:04d}.extract.md").write_text("more", encoding="utf-8")
    files = version_files(hub, document, document.latest, "text")
    assert [path.name for path in files] == [
        extract.name,
        f"{stem}.part-0002.extract.md",
        f"{stem}.part-0010.extract.md",
    ]
    assert version_files(hub, document, document.latest[:16], "source") == [hub.root / document.versions[0].original]


def test_command_reports_counts_and_refused_rows_and_lands_the_rest(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    batch = settings_path.parent / "batch.jsonl"
    rows = [row(hub, "t1", b"one"), row(hub, "t2", b"one", 1), row(hub, "t3", b"two", 2, place="../x.md")]
    batch.write_text("\n".join(json.dumps(item) for item in rows) + "\n", encoding="utf-8")
    assert main(["--settings", str(settings_path), "documents", "--batch", str(batch)]) == 1
    output = json.loads(capsys.readouterr().out)
    assert output == {
        "offered": 3,
        "known": 0,
        "linked": 0,
        "occurrence": 1,
        "document": 1,
        "version": 0,
        "refused": [{"line": 3, "reason": "path_outside_root"}],
    }
    batch.write_text("\n".join(json.dumps(item) for item in rows[:2]) + "\n", encoding="utf-8")
    assert main(["--settings", str(settings_path), "documents", "--batch", str(batch), "--dry-run"]) == 0
    assert json.loads(capsys.readouterr().out)["known"] == 2


@pytest.fixture
def searched(settings_path: Path) -> tuple[Settings, Path]:
    """A hub whose searched folders include its documents."""
    text = settings_path.read_text(encoding="utf-8").replace(
        "[adapter]",
        """[[search.folders]]
path = "sources"
kind = "source"
[[search.folders]]
path = "subjects"
kind = "page"
[[search.folders]]
path = "documents"
kind = "document"
[adapter]""",
    )
    settings_path.write_text(text, encoding="utf-8")
    assert main(["--settings", str(settings_path), "init"]) == 0
    from hubcore.settings import load

    return load(settings_path), settings_path


def hub_json(settings_path: Path, capsys: pytest.CaptureFixture[str], *args: str) -> dict:
    assert main(["--settings", str(settings_path), *args]) == 0
    out = capsys.readouterr().out
    return json.loads(out) if out else {}


def test_a_document_is_one_hit_and_an_earlier_version_hides_until_asked(
    searched: tuple[Settings, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    hub, path = searched
    (first,) = land(hub, row(hub, "t1", b"alpha plan with zebra crossing", upstream="gdoc:a"))
    hub_json(path, capsys, "index", "--stats")
    assert [hit["kind"] for hit in hub_json(path, capsys, "search", "zebra")["hits"]] == ["document"]
    land(
        hub,
        row(hub, "t2", b"alpha plan revised", 1, upstream="gdoc:a"),
        row(hub, "t3", b"alpha plan revised", 2, upstream="gdoc:a"),
    )
    hub_json(path, capsys, "index")
    page = f"documents/{first.uid}.md"
    (hit,) = hub_json(path, capsys, "search", "alpha plan")["hits"]
    assert (hit["document"], hit["kind"]) == (page, "document")
    assert hub_json(path, capsys, "search", "zebra")["hits"] == []
    (old,) = hub_json(path, capsys, "search", "zebra", "--earlier")["hits"]
    assert (old["document"], old["kind"]) == (page, "earlier")
    assert [
        h["document"] for h in hub_json(path, capsys, "search", "zebra", "--earlier", "--scope", "documents")["hits"]
    ] == [page]


def test_views_read_a_version_as_text_across_parts_or_as_source(
    searched: tuple[Settings, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    hub, path = searched
    first, binary = land(hub, row(hub, "t1", b"first part"), row(hub, "t2", b"%PDF\0\x01", 1))
    document = page(hub, first.uid)
    extract = hub.root / document.versions[0].extract
    stem = extract.name.removesuffix(".extract.md")
    (extract.parent / f"{stem}.part-0002.extract.md").write_text("---\npart: 2\n---\nsecond part", encoding="utf-8")
    hub_json(path, capsys, "index")
    name = f"documents/{first.uid}.md"
    text = hub_json(path, capsys, "read", name, "--view", "text")
    assert text["code"] == "found" and text["version"] == document.latest
    assert text["text"].splitlines() == [
        "[coverage: original kept; text in 2 parts; no images yet]",
        "first part",
        "second part",
    ]
    source = hub_json(path, capsys, "read", name, "--view", "source", "--version", document.latest[:16])
    assert (source["code"], source["text"]) == ("found", "first part")
    pdf = hub_json(path, capsys, "read", f"documents/{binary.uid}.md", "--view", "source")
    assert (pdf["code"], pdf["size"], pdf["path"]) == ("binary", 6, page(hub, binary.uid).versions[0].original)
    assert hub_json(path, capsys, "read", name, "--view", "image")["code"] == "no_images"
    assert hub_json(path, capsys, "read", name, "--version", "f" * 64)["code"] == "unknown_version"


def test_a_page_naming_a_file_outside_the_hub_is_refused_and_not_indexed(
    searched: tuple[Settings, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    hub, path = searched
    (outcome,) = land(hub, row(hub, "t1", b"one"))
    (hub.root.parent / "outside.md").write_text("secret words", encoding="utf-8")
    forged = page(hub, outcome.uid)
    forged_text = forged.path.read_text(encoding="utf-8").replace(forged.versions[0].extract, "../outside.md")
    forged.path.write_text(forged_text, encoding="utf-8")
    hub_json(path, capsys, "index")
    assert hub_json(path, capsys, "search", "secret")["hits"] == []
    assert hub_json(path, capsys, "read", f"documents/{outcome.uid}.md", "--view", "text")["code"] == "outside_root"


def test_documents_do_not_change_search_when_their_folder_is_not_searched(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rows = [row(hub, "t1", b"alpha plan"), row(hub, "t2", b"alpha plan", 1)]
    (hub.root / "subjects" / "note.md").write_text("# Alpha\nalpha plan notes", encoding="utf-8")
    hub_json(settings_path, capsys, "index")
    before = hub_json(settings_path, capsys, "search", "alpha plan")
    land(hub, *rows)
    hub_json(settings_path, capsys, "index")
    assert hub_json(settings_path, capsys, "search", "alpha plan") == before


def test_a_reposts_own_extract_is_filed_under_the_page(
    searched: tuple[Settings, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    hub, path = searched
    copy = hub.root / "sources" / "repost.extract.md"
    first = row(hub, "t1", b"walrus harbour plan")
    copy.write_text("walrus harbour plan", encoding="utf-8")
    (outcome, _) = land(hub, first, row(hub, "t2", b"walrus harbour plan", 1, extract="sources/repost.extract.md"))
    assert page(hub, outcome.uid).occurrences[1].extract == "sources/repost.extract.md"
    hub_json(path, capsys, "index")
    for query in ("walrus harbour", '"walrus harbour plan"'):
        (hit,) = hub_json(path, capsys, "search", query)["hits"]
        assert (hit["document"], hit["kind"]) == (f"documents/{outcome.uid}.md", "document")


def test_a_page_whose_occurrences_name_no_extract_still_parses_and_indexes(
    searched: tuple[Settings, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    hub, path = searched
    (outcome, _) = land(hub, row(hub, "t1", b"walrus plan"), row(hub, "t2", b"walrus plan", 1))
    before = page(hub, outcome.uid)
    # Only an occurrence line has text before its id; a version line ends with its text.
    older = re.sub(r' text "[^"]*" id ', " id ", before.path.read_text(encoding="utf-8"))
    before.path.write_text(older, encoding="utf-8")
    document = page(hub, outcome.uid)
    assert [o.extract for o in document.occurrences] == ["", ""] and document.versions == before.versions
    hub_json(path, capsys, "index")
    (hit,) = hub_json(path, capsys, "search", "walrus")["hits"]
    assert hit["document"] == f"documents/{outcome.uid}.md"


def test_only_a_page_in_the_documents_folder_under_its_own_id_reads_as_a_document(
    searched: tuple[Settings, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    hub, path = searched
    (outcome,) = land(hub, row(hub, "t1", b"one"))
    text = page(hub, outcome.uid).path.read_text(encoding="utf-8")
    (hub.root / "subjects" / f"{outcome.uid}.md").write_text(text, encoding="utf-8")
    renamed = "0" * 26
    (hub.root / "documents" / f"{renamed}.md").write_text(text, encoding="utf-8")
    hub_json(path, capsys, "index")
    assert hub_json(path, capsys, "read", f"subjects/{outcome.uid}.md", "--view", "text")["code"] == "not_a_document"
    # A page under another id is not a document page, so the index leaves it out and nothing resolves to it.
    assert hub_json(path, capsys, "read", f"documents/{renamed}.md", "--view", "text")["code"] == "missing"
    assert set(scan(hub)) == {outcome.uid}


def test_a_path_through_a_dot_directory_or_an_extract_that_is_not_text_is_refused(
    searched: tuple[Settings, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    hub, path = searched
    (hub.root / ".git" / "notes.md").write_text("hidden words", encoding="utf-8")
    with pytest.raises(ValueError, match="hidden_path"):
        share(hub, row(hub, "t1", b"one", extract=".git/notes.md"))
    with pytest.raises(ValueError, match="not_text"):
        share(hub, row(hub, "t1", b"one", extract=row(hub, "t1", b"one")["original"]))
    (outcome,) = land(hub, row(hub, "t1", b"one"))
    forged = page(hub, outcome.uid)
    forged.path.write_text(
        forged.path.read_text(encoding="utf-8").replace(forged.versions[0].extract, ".git/notes.md"), encoding="utf-8"
    )
    hub_json(path, capsys, "index")
    assert hub_json(path, capsys, "search", "hidden")["hits"] == []
    assert hub_json(path, capsys, "read", f"documents/{outcome.uid}.md", "--view", "text")["code"] == "outside_root"


def test_an_extract_that_does_not_decode_is_indexed_without_stopping_the_refresh(
    searched: tuple[Settings, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    hub, path = searched
    item = row(hub, "t1", b"one")
    (hub.root / str(item["extract"])).write_bytes(b"gannet \xff\xfe colony")
    (outcome,) = land(hub, item)
    assert hub_json(path, capsys, "index", "--stats")["added"] >= 2
    (hit,) = hub_json(path, capsys, "search", "gannet")["hits"]
    assert hit["document"] == f"documents/{outcome.uid}.md"


def test_a_version_whose_extract_folder_is_gone_reads_as_missing(
    searched: tuple[Settings, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    hub, path = searched
    (outcome,) = land(hub, row(hub, "t1", b"one"))
    document = page(hub, outcome.uid)
    document.path.write_text(
        document.path.read_text(encoding="utf-8").replace(document.versions[0].extract, "gone/x.extract.md"),
        encoding="utf-8",
    )
    hub_json(path, capsys, "index")
    assert hub_json(path, capsys, "read", f"documents/{outcome.uid}.md", "--view", "text")["code"] == "missing"


def test_appending_keeps_lines_the_core_does_not_know(hub: Settings) -> None:
    (outcome,) = land(hub, row(hub, "t1", b"one"))
    document = page(hub, outcome.uid)
    text = document.path.read_text(encoding="utf-8").replace("---\n- v", "---\nA note a person wrote.\n- v")
    document.path.write_text(text.replace("type:", 'later: "a field from a later slice"\ntype:'), encoding="utf-8")
    land(hub, row(hub, "t2", b"one", 1, scope="scope-a"))
    after = document.path.read_text(encoding="utf-8")
    assert 'later: "a field from a later slice"' in after and "A note a person wrote." in after
    assert after.startswith(text.split("---\n", 2)[0]) and 'scope: "scope-a"' in after
    assert [o.token for o in page(hub, outcome.uid).occurrences] == ["t1", "t2"]


def test_command_maps_refusals_to_their_own_rows_and_refuses_unwritable_text(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    batch = settings_path.parent / "batch.jsonl"
    rows = [row(hub, "t1", b"one"), row(hub, "t1", b"two", 1), row(hub, "t3", b"three", 2)]
    lines = [json.dumps(item) for item in rows]
    lines[2] = lines[2].replace('"here it is"', '"\\ud800"')
    batch.write_text("\n".join(lines) + "\n", encoding="utf-8")
    assert main(["--settings", str(settings_path), "documents", "--batch", str(batch)]) == 1
    output = json.loads(capsys.readouterr().out)
    assert output["document"] == 1
    assert output["refused"] == [{"line": 2, "reason": "token_changed"}, {"line": 3, "reason": "bad_words"}]


def test_an_empty_text_original_is_empty_not_binary(
    searched: tuple[Settings, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    hub, path = searched
    (outcome,) = land(hub, row(hub, "t1", b""))
    hub_json(path, capsys, "index")
    source = hub_json(path, capsys, "read", f"documents/{outcome.uid}.md", "--view", "source")
    assert (source["code"], source["text"], source["total_lines"]) == ("found", "", 0)


def test_a_page_that_cannot_be_read_stops_only_its_own_shares(
    searched: tuple[Settings, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    hub, path = searched
    (good,) = land(hub, row(hub, "t1", b"osprey nest"))
    (hub.root / "documents" / f"{'1' * 26}.md").write_bytes(b"---\nid t9 \xff\n---\n")
    assert hub_json(path, capsys, "index", "--stats")["added"] >= 1
    (hit,) = hub_json(path, capsys, "search", "osprey")["hits"]
    assert hit["document"] == f"documents/{good.uid}.md"
    held, other = land(hub, row(hub, "t9", b"held"), row(hub, "t10", b"other", 1))
    assert (held.code, held.reason, other.code) == ("refused", "page_unreadable", "document")


def test_latest_follows_the_earliest_share_of_each_version(hub: Settings) -> None:
    (first,) = land(hub, row(hub, "t1", b"draft", 10, upstream="gdoc:a"))
    land(hub, row(hub, "t2", b"draft", 1, upstream="gdoc:a"), row(hub, "t3", b"final", 5, upstream="gdoc:a"))
    assert page(hub, first.uid).latest == hashlib.sha256(b"final").hexdigest()


def test_every_hit_on_a_page_shared_somewhere_sensitive_is_marked(
    searched: tuple[Settings, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    from contextlib import closing

    from hubcore import index, search

    hub, path = searched
    # Long paths push the line past the index's cut, so the words and the marker land in two chunks.
    deep = Path("sources", *(letter * 190 for letter in "abcd"))
    (hub.root / deep).mkdir(parents=True)
    item = row(hub, "t1", b"one", words="puffin colony survey" + "\x01" * 270, sensitive=True)
    for field in ("place", "extract"):
        moved = deep / Path(str(item[field])).name
        (hub.root / moved).write_bytes((hub.root / str(item[field])).read_bytes())
        item[field] = moved.as_posix()
    (secret,) = land(hub, item)
    assert len(page(hub, secret.uid).path.read_text(encoding="utf-8").splitlines()[-1]) > 2000
    land(hub, row(hub, "t2", b"two", 1, words="kestrel survey"))
    hub_json(path, capsys, "index")
    with closing(index.open_db(hub)) as db:
        (marked,) = search.search(db, "puffin colony").hits
        (plain,) = search.search(db, "kestrel").hits
    assert marked.sensitive and not plain.sensitive
    assert hub_json(path, capsys, "search", "puffin colony")["hits"][0]["sensitive"] is True
    assert "sensitive" not in hub_json(path, capsys, "search", "kestrel")["hits"][0]


def test_a_file_two_pages_name_is_sensitive_if_either_page_is(searched: tuple[Settings, Path]) -> None:
    from contextlib import closing

    from hubcore import index, search

    hub, _ = searched
    shared = row(hub, "t1", b"gannet ledger")
    (plain,) = land(hub, shared)
    (secret,) = land(hub, row(hub, "t2", b"other bytes", 1, sensitive=True))
    page_path = page(hub, secret.uid).path
    text = page_path.read_text(encoding="utf-8")
    page_path.write_text(text.replace(page(hub, secret.uid).versions[0].extract, str(shared["extract"])), "utf-8")
    assert plain.uid < secret.uid
    with closing(index.open_db(hub, readonly=False)) as db:
        index.refresh(hub, db)
        hits = search.search(db, "gannet ledger").hits
    assert hits and all(hit.sensitive for hit in hits if hit.document == f"documents/{plain.uid}.md")
    assert any(hit.path == shared["extract"] for hit in hits)


def test_an_offer_settles_each_key_set_once_and_a_known_share_not_at_all(
    hub: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    from hubcore import scope

    calls: list[tuple[str, ...]] = []
    real = scope.settle

    def counted(settings: Settings, keys: list[scope.Key]) -> scope.Settled:
        calls.append(tuple(key.value for key in keys))
        return real(settings, keys)

    monkeypatch.setattr(scope, "settle", counted)
    keys = ["chat:C1=Scope A beds"]
    rows = [row(hub, "t1", b"one", keys=keys), row(hub, "t2", b"two", 1, keys=keys), row(hub, "t3", b"three", 2)]
    first = land(hub, *rows)
    assert calls == [("chat:C1",)] and {page(hub, o.uid).scope for o in first} == {"scope-a", ""}
    calls.clear()
    assert {o.code for o in land(hub, *rows)} == {"known"} and calls == []


def test_pages_first_shared_at_once_are_chosen_in_the_order_they_were_made(
    hub: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    from hubcore import layout

    # Ids made in one millisecond carry random bits; here each new id sorts before the last.
    made = iter(f"{n:026d}" for n in range(90, 0, -1))
    monkeypatch.setattr(layout, "new_subject_id", lambda: next(made))
    upload, cloud, version, repost = land(
        hub,
        row(hub, "t1", b"pasted"),
        row(hub, "t2", b"cloud text", upstream="gdoc:a"),
        row(hub, "t3", b"pasted", 1, upstream="gdoc:a"),
        row(hub, "t4", b"pasted", 2),
    )
    assert (version.code, version.uid) == ("version", cloud.uid)
    assert upload.uid < cloud.uid and (repost.code, repost.uid) == ("occurrence", upload.uid)


def test_keys_settled_before_an_offer_makes_a_scope_are_settled_again_after_it(hub: Settings) -> None:
    unnamed, named = ["chat:C9"], ["chat:C9=New Party"]
    before, making, after = land(
        hub,
        row(hub, "t1", b"one", keys=unnamed),
        row(hub, "t2", b"two", 1, keys=named),
        row(hub, "t3", b"three", 2, keys=unnamed),
    )
    assert page(hub, before.uid).scope == ""
    assert page(hub, making.uid).scope == page(hub, after.uid).scope == "new-party"


def test_a_new_share_carries_its_link_and_the_page_its_address(hub: Settings) -> None:
    link, address = "https://chat.example/archives/C1/p1", "https://docs.example/d/abc"
    (first,) = land(hub, row(hub, "t1", b"one", upstream="gdoc:abc", link=link, address=address))
    document = page(hub, first.uid)
    assert document.occurrences[0].link == link and document.address == address
    assert f'link "{link}" id t1' in document.path.read_text(encoding="utf-8")
    assert parse(render(document), document.path) == document


def test_a_known_share_gains_its_link_and_only_that_line_changes(hub: Settings) -> None:
    (first,) = land(hub, row(hub, "t1", b"one", upstream="gdoc:abc"), row(hub, "t2", b"one", 1))[:1]
    path = page(hub, first.uid).path
    before = path.read_text(encoding="utf-8").split("\n")
    again = row(
        hub, "t1", b"one", upstream="gdoc:abc", link="https://chat.example/p1", address="https://docs.example/d"
    )
    (linked,) = land(hub, again)
    assert linked.code == "linked"
    after = path.read_text(encoding="utf-8").split("\n")
    assert [line for line in before if line not in after] == [line for line in before if " id t1" in line]
    assert [line for line in after if line not in before and not line.startswith("address:")] == [
        line for line in after if " id t1" in line
    ]
    assert page(hub, first.uid).occurrences[0].link == "https://chat.example/p1"
    assert page(hub, first.uid).address == "https://docs.example/d"
    assert land(hub, again)[0].code == "known"


def test_a_dry_run_counts_links_without_writing_them(hub: Settings) -> None:
    land(hub, row(hub, "t1", b"one"))
    before = snapshot(hub)
    (outcome,) = offer(hub, [share(hub, row(hub, "t1", b"one", link="https://chat.example/p1"))], dry_run=True)
    assert outcome.code == "linked" and snapshot(hub) == before


def test_a_page_written_before_links_parses_as_it_did(hub: Settings) -> None:
    (first,) = land(hub, row(hub, "t1", b"one"))
    document = page(hub, first.uid)
    assert document.address == "" and document.occurrences[0].link == ""
    assert " link " not in document.path.read_text(encoding="utf-8")


def test_a_link_or_address_with_whitespace_is_refused(hub: Settings) -> None:
    for field in ("link", "address"):
        with pytest.raises(ValueError, match=f"bad_{field}"):
            share(hub, row(hub, "t1", b"one") | {field: "two words"})
