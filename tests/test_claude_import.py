from __future__ import annotations

import json
import re
from contextlib import closing
from pathlib import Path
from zipfile import ZipFile

import pytest

from hubcore import queue, versions
from hubcore.cli import main as hub_main
from hubcore.layout import header_fields
from hubcore.publish import git
from hubcore.settings import Settings
from hubhost import claude_export, claude_import

FIRST = "11111111-1111-4111-8111-000000000004"
SECOND = "11111111-1111-4111-8111-000000000005"
THIRD = "11111111-1111-4111-8111-000000000006"
TIME = "2026-11-30T03:15:00Z"


def memory_zip(path: Path, files: dict[str, str]) -> Path:
    with ZipFile(path, "w") as archive:
        for name, text in files.items():
            archive.writestr(name, text)
    return path


def json_zip(directory: Path, kind: str, rows: object) -> None:
    with ZipFile(directory / f"{kind}-000.zip", "w") as archive:
        archive.writestr(f"{kind}-000/{kind}.json", json.dumps(rows))


def turn(text: str = "", *, sender: str = "human", at: str = TIME, **fields: object) -> dict:
    return {
        "uuid": "message",
        "created_at": at,
        "sender": sender,
        "text": text,
        "content": [],
        "attachments": [],
        "files": [],
        **fields,
    }


def chat(uid: str, *messages: dict, **fields: object) -> dict:
    return {
        "uuid": uid,
        "name": "Library murals",
        "summary": "An update on the mural process.",
        "created_at": TIME,
        "updated_at": "2026-12-01T15:00:00Z",
        "chat_messages": list(messages),
        **fields,
    }


def import_cli(settings_path: Path, *args: str) -> int:
    return claude_import.main(["--settings", str(settings_path), *args])


def due(hub: Settings) -> list[queue.Source]:
    with closing(queue.open_db(hub, readonly=True)) as db:
        return queue.due(db, -1)


def test_memory_zip_files_shared_sources_and_groups_project_markdown(
    hub: Settings, settings_path: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    files = {
        "profile.md": '---\nname: "Owner profile"\ndescription: Profile for the owner\n---\n[stated] Some details.',
        "preferences.md": "---\nname: Preferences\n---\nUse short summaries.",
        "people/Ada.md": "---\nname: Ada\n---\nAda works at the library.",
        "areas/Operations.md": "---\nname: Operations\n---\nOperations notes.",
        "topics/Murals.md": "---\nname: Murals\n---\nGrant notes.",
        "projects/Library Murals/z-topic.md": "---\nname: Budget\n---\nFunding notes.",
        "projects/Library Murals/overview.md": "---\nname: Overview\n---\nOverview notes.",
        "projects/Library Murals/index.md": "---\nname: Index\n---\nIndex notes.",
        "projects/Library Murals/people/contact.md": "Project contact notes.",
        "projects/Library Murals/areas/contact.md": "Project area notes.",
        "other.md": "Ignored file.",
    }
    wrapper = "claude-memory-2026-11-30/"
    archive = memory_zip(tmp_path / "download.zip", {wrapper + name: text for name, text in files.items()})
    assert import_cli(settings_path, "--memory", str(archive)) == 0
    assert re.search(r"\d+ Markdown members did not match", capsys.readouterr().out)
    tree = f"{hub.layout.sources}/claude/memory"
    paths = git(hub, "ls-tree", "-r", "--name-only", "HEAD", "--", tree).splitlines()
    assert {path.removeprefix(f"{tree}/") for path in paths} == {
        "profile.md",
        "preferences.md",
        "people/Ada.md",
        "areas/Operations.md",
        "topics/Murals.md",
        "projects/Library Murals.md",
    }
    for path in paths:
        fields = header_fields(git(hub, "show", f"HEAD:{path}"))
        assert fields["scope"] == "shared" and fields["date"] == "2026-11-30"
    profile = git(hub, "show", f"HEAD:{tree}/profile.md")
    assert header_fields(profile)["title"] == "Owner profile"
    assert "[stated] Some details." in profile and "description: Profile for the owner" in profile
    project = git(hub, "show", f"HEAD:{tree}/projects/Library Murals.md")
    assert header_fields(project)["source_id"] == "claude-memory:projects/Library%20Murals.md"
    assert re.findall(r"^## (.+)$", project, re.M) == [
        "areas/contact.md",
        "index.md",
        "overview.md",
        "people/contact.md",
        "z-topic.md",
    ]
    assert "Index notes." in project and "Overview notes." in project and "Funding notes." in project
    assert "Project contact notes." in project and "Project area notes." in project


def test_new_memory_zip_files_changed_notes_and_preserves_the_unchanged_date(hub: Settings, tmp_path: Path) -> None:
    files = {"profile.md": "Same details.", "preferences.md": "Original preferences."}
    first = memory_zip(tmp_path / "claude-memory-2026-11-01.zip", files)
    assert not claude_import.run(hub, memory=first).problems
    head = git(hub, "rev-parse", "HEAD")
    day_folder = tmp_path / "claude-memory-2026-11-30"
    day_folder.mkdir()
    newer = memory_zip(day_folder / "memory.zip", files | {"preferences.md": "Revised preferences."})

    preview = claude_import.run(hub, memory=newer, dry_run=True)
    assert not preview.problems
    assert preview.counts["memory", "2026-11"].characters > 0
    assert not claude_import.run(hub, memory=newer).problems
    tree = f"{hub.layout.sources}/claude/memory"
    assert git(hub, "diff", "--name-only", head, "HEAD") == f"{tree}/preferences.md"
    profile = git(hub, "show", f"HEAD:{tree}/profile.md")
    preferences = git(hub, "show", f"HEAD:{tree}/preferences.md")
    assert header_fields(profile)["date"] == "2026-11-01"
    assert header_fields(preferences)["date"] == "2026-11-30"
    assert "Revised preferences." in preferences


def test_imported_memory_is_searchable_without_a_queue_row(
    hub: Settings, settings_path: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    archive = memory_zip(tmp_path / "claude-memory-2026-11-30.zip", {"profile.md": "We will host a library workshop."})
    assert import_cli(settings_path, "--memory", str(archive)) == 0
    assert hub_main(["--settings", str(settings_path), "index"]) == 0
    capsys.readouterr()
    assert hub_main(["--settings", str(settings_path), "search", "workshop"]) == 0
    hits = json.loads(capsys.readouterr().out)["hits"]
    assert any(hit["path"] == f"{hub.layout.sources}/claude/memory/profile.md" for hit in hits)
    with closing(queue.open_db(hub, readonly=True)) as db:
        assert not queue.seen_ids(db, "claude-memory:")


def test_account_zip_renders_turns_attachment_excerpt_and_explicit_project(
    hub: Settings, settings_path: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    attachment = "Budget notes are attached.\n" + "line item " * claude_export.ATTACHMENT_CHARS + "Omitted tail."
    rows = [
        chat(
            FIRST,
            turn(
                "I sent the revised mural application.",
                attachments=[{"file_name": "Budget.txt", "extracted_content": attachment}],
                files=[{"file_name": "Application.pdf"}],
            ),
            turn(
                "Earlier plain text representation.",
                sender="assistant",
                at="2026-11-30T03:18:00Z",
                content=[
                    {"type": "thinking", "thinking": "Internal reasoning text."},
                    {"type": "text", "text": "We could draft another update."},
                    {"type": "text", "text": "Start with the budget."},
                ],
            ),
            project_uuid="library",
        ),
        chat(SECOND),
        chat(THIRD, turn()),
    ]
    json_zip(tmp_path, "conversations", rows)
    json_zip(tmp_path, "projects", [{"uuid": "library", "name": "Library Murals", "description": "Context."}])
    (tmp_path / "memories-000.zip").write_bytes(b"Ignored part")
    (tmp_path / "design_chats-000.zip").write_bytes(b"Ignored part")
    assert import_cli(settings_path, "--export", str(tmp_path)) == 0
    assert capsys.readouterr() == ("", "")
    (source,) = due(hub)
    assert source.path == f"sources/claude/conversations/2026/11/{FIRST}.md"
    assert source.source_id == f"claude-conversation:{FIRST}"
    assert source.scope == "shared"
    assert "Claude Project: Library Murals" in source.context
    filed = git(hub, "show", f"HEAD:{source.path}")
    assert header_fields(filed)["date"] == "2026-11-30"
    assert "# Library murals" in filed and "An update on the mural process." in filed
    assert "Created: 2026-11-30 03:15:00+00:00" in filed and "Updated: 2026-12-01 15:00:00+00:00" in filed
    assert "I sent the revised mural application." in filed and "**Owner**" in filed
    assert "Budget.txt" in filed and "Budget notes are attached." in filed and "Application.pdf" in filed
    assert "Omitted tail" not in filed
    assert "We could draft another update." in filed and "Start with the budget." in filed and "**Claude**" in filed
    assert "Internal reasoning text" not in filed and "Earlier plain text representation" not in filed


def test_newer_account_export_queues_only_changed_conversation(
    hub: Settings, settings_path: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    part = tmp_path / "conversations-000"
    part.mkdir()
    data = part / "conversations.json"
    first = chat(FIRST, turn("Original plan."), turn("Original reply.", sender="assistant"))
    second = chat(SECOND, turn("Independent conversation."))
    data.write_text(json.dumps([first, second]))
    assert import_cli(settings_path, "--export", str(tmp_path)) == 0
    before = {source.source_id: source for source in due(hub)}
    first["chat_messages"].append(turn("We have a revised plan.", at="2026-12-01T05:10:00Z"))
    data.write_text(json.dumps([second, first]))

    assert import_cli(settings_path, "--export", str(tmp_path)) == 0
    assert capsys.readouterr() == ("", "")
    after = {source.source_id: source for source in due(hub)}
    unchanged = f"claude-conversation:{SECOND}"
    changed = f"claude-conversation:{FIRST}"
    assert after[unchanged] == before[unchanged]
    assert after[changed].version != before[changed].version
    with closing(queue.open_db(hub, readonly=True)) as db:
        old = queue.get(db, before[changed].source_id, before[changed].version)
        assert old is not None and old.reason == queue.UNREAD
        assert "Original plan." in (versions.cited_text(hub, old) or "")
    preview = claude_import.run(hub, export=tmp_path, dry_run=True)
    assert not preview.problems and not preview.counts


def test_local_day_inclusive_bounds(
    hub: Settings, settings_path: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    settings_path.write_text(settings_path.read_text().replace('timezone = "Etc/UTC"', 'timezone = "America/New_York"'))
    (tmp_path / "conversations.json").write_text(
        json.dumps(
            [
                chat(FIRST, turn("Before the start.", at="2026-11-30T03:00:00Z")),
                chat(
                    SECOND,
                    turn("In the window.", at="2026-12-01T04:59:59Z"),
                    turn("Later turn is kept.", at="2026-12-01T18:00:00Z"),
                ),
                chat(THIRD, turn("After the end.", at="2026-12-01T05:00:00Z")),
            ]
        )
    )
    assert import_cli(settings_path, "--export", str(tmp_path), "--since", "2026-11-30", "--until", "2026-11-30") == 0
    assert capsys.readouterr() == ("", "")
    (source,) = due(hub)
    assert source.source_id == f"claude-conversation:{SECOND}"
    rendered = git(hub, "show", f"HEAD:{source.path}")
    assert "2026-11-30 23:59:59-05:00" in rendered
    assert "Later turn is kept." in rendered


def test_dry_run_does_not_write(
    hub: Settings,
    settings_path: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    json_zip(
        tmp_path,
        "conversations",
        [chat(FIRST, turn("November idea.")), chat(SECOND, turn("October idea.", at="2026-10-10T00:00:00Z"))],
    )
    (hub.state / "publish.lock").unlink(missing_ok=True)
    (hub.state / "queue.sqlite").unlink(missing_ok=True)
    state = set(hub.state.iterdir())
    index = (hub.root / ".git/index").read_bytes()
    head = git(hub, "rev-parse", "HEAD")

    assert import_cli(settings_path, "--export", str(tmp_path), "--dry-run") == 0
    out, err = capsys.readouterr()
    assert not err
    assert "2026-10" in out and "2026-11" in out
    assert set(hub.state.iterdir()) == state
    assert (hub.root / ".git/index").read_bytes() == index
    assert git(hub, "rev-parse", "HEAD") == head
    assert not (hub.root / hub.layout.sources / "claude").exists()


def test_secret_turn_is_withheld_and_only_safe_text_reaches_git_and_queue(
    hub: Settings, settings_path: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    token = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
    json_zip(
        tmp_path,
        "conversations",
        [chat(FIRST, turn(f"Private turn with {token}."), turn("An independent safe reply.", sender="assistant"))],
    )
    assert import_cli(settings_path, "--export", str(tmp_path)) == 1
    assert token not in capsys.readouterr().out
    (source,) = due(hub)
    filed = git(hub, "show", f"HEAD:{source.path}")
    assert "An independent safe reply." in filed
    assert token not in filed and "Private turn with" not in filed
    objects = git(hub, "cat-file", "--batch-all-objects", "--batch-check=%(objecttype) %(objectname)")
    for entry in objects.splitlines():
        kind, name = entry.split()
        if kind == "blob":
            assert token not in git(hub, "cat-file", "blob", name)
    assert queue.file_version(hub.root / source.path) == source.version
    assert import_cli(settings_path, "--export", str(tmp_path)) == 0
    assert capsys.readouterr() == ("", "")
    assert due(hub) == [source]


def test_secret_scan_withholds_a_turn_with_a_secret_beyond_the_excerpt(
    hub: Settings, settings_path: Path, tmp_path: Path
) -> None:
    begin = "-----BEGIN " + "PRIVATE KEY-----"
    end = "-----END " + "PRIVATE KEY-----"
    (hub.root / ".gitleaks.toml").write_text(
        f"""[[rules]]
id = "fixture-pem"
description = "Synthetic PEM with both markers"
regex = '''(?s){begin}.*?{end}'''
"""
    )
    payload = "synthetic key body"
    filler = "fixture filler\n"
    attachment = filler * (claude_export.ATTACHMENT_CHARS // len(filler) + 1) + f"{begin}\n{payload}\n{end}"
    json_zip(
        tmp_path,
        "conversations",
        [
            chat(
                FIRST,
                turn("Private turn.", attachments=[{"file_name": "Notes.txt", "extracted_content": attachment}]),
                turn("A safe reply.", sender="assistant"),
            )
        ],
    )
    assert import_cli(settings_path, "--export", str(tmp_path)) == 1
    (source,) = due(hub)
    filed = git(hub, "show", f"HEAD:{source.path}")
    assert "A safe reply." in filed
    assert all(text not in filed for text in (payload, "Notes.txt", "Private turn."))


def test_retry_offers_committed_version_and_preserves_manual_edits(
    hub: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    json_zip(tmp_path, "conversations", [chat(FIRST, turn("Initial text."))])
    with monkeypatch.context() as patch:

        def interrupted(*args: object, **kwargs: object) -> None:
            raise OSError("interrupted between commit and enqueue")

        patch.setattr(queue, "enqueue", interrupted)
        assert claude_import.run(hub, export=tmp_path).problems
    assert due(hub) == []
    head = git(hub, "rev-parse", "HEAD")
    assert not claude_import.run(hub, export=tmp_path).problems
    (source,) = due(hub)
    assert git(hub, "rev-parse", "HEAD") == head
    manual_edit = hub.root / source.path
    manual_edit.write_text("Work in progress by the owner.\n")
    json_zip(tmp_path, "conversations", [chat(FIRST, turn("Updated export text."))])
    assert claude_import.run(hub, export=tmp_path).problems
    assert manual_edit.read_text() == "Work in progress by the owner.\n"
    assert due(hub) == [source]


def tool_use(name: str, **data: object) -> dict:
    return {"type": "tool_use", "name": name, "input": data}


def knowledge_file(filename: str, content: str) -> dict:
    return {"filename": filename, "content": content, "created_at": TIME}


def project(uid: str, name: str, *files: dict, **fields: object) -> dict:
    return {"uuid": uid, "name": name, "created_at": TIME, "docs": list(files), **fields}


def test_scope_applies_to_every_source_and_refuses_a_scope_change(
    hub: Settings, settings_path: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    archive = memory_zip(tmp_path / "claude-memory-2026-11-30.zip", {"profile.md": "Profile notes."})
    json_zip(tmp_path, "projects", [project("reading", "Reading", knowledge_file("reading.md", "Reading list."))])
    json_zip(
        tmp_path,
        "conversations",
        [
            chat(
                FIRST,
                turn("I have a plan."),
                turn(
                    sender="assistant",
                    content=[tool_use("Write", file_path="/mnt/data/plan.txt", content="A draft plan.")],
                ),
            )
        ],
    )
    inputs = (("--memory", str(archive)), ("--projects", str(tmp_path)), ("--export", str(tmp_path)))
    head = git(hub, "rev-parse", "HEAD")
    for arguments in inputs:
        assert import_cli(settings_path, *arguments, "--scope", "unknown") == 1
        assert "unknown" in capsys.readouterr().out
    assert git(hub, "rev-parse", "HEAD") == head
    for arguments in inputs:
        assert import_cli(settings_path, *arguments, "--scope", "scope-a") == 0
    tree = f"{hub.layout.sources}/claude"
    for path in git(hub, "ls-tree", "-r", "--name-only", "HEAD", "--", tree).splitlines():
        assert header_fields(git(hub, "show", f"HEAD:{path}"))["scope"] == "scope-a"
    assert due(hub) and all(source.scope == "scope-a" for source in due(hub))
    head = git(hub, "rev-parse", "HEAD")
    for arguments in inputs:
        assert import_cli(settings_path, *arguments, "--scope", "scope-b") == 1
        assert "scope-a" in capsys.readouterr().out
    assert git(hub, "rev-parse", "HEAD") == head


def test_recipe_cards_render_in_each_turn_with_ingredient_references(hub: Settings, tmp_path: Path) -> None:
    recipe = {
        "title": "Lemon soup",
        "description": "A bright soup.",
        "base_servings": 4,
        "ingredients": [
            {"id": "0001", "name": "lemon", "amount": 1},
            {"id": "0002", "name": "lemon juice", "amount": 2, "unit": "tbsp"},
        ],
        "steps": [
            {"id": "0001", "title": "Mix", "content": "Add {0002}.", "timer_seconds": 30},
            {"id": "0002", "title": "Simmer", "content": "Cook gently.", "timer_seconds": 120},
        ],
        "notes": "Serve warm.",
    }
    json_zip(
        tmp_path,
        "conversations",
        [
            chat(
                FIRST,
                turn(sender="assistant", content=[tool_use("recipe_display_v0", **recipe)]),
                turn("Make it for tomorrow."),
                turn(
                    sender="assistant",
                    content=[tool_use("cooking__recipe_display_v0", **(recipe | {"base_servings": 6}))],
                ),
            )
        ],
    )
    assert not claude_import.run(hub, export=tmp_path).problems
    (source,) = due(hub)
    text = git(hub, "show", f"HEAD:{source.path}")
    before, after = text.split("Make it for tomorrow.")
    for card in (before, after):
        assert "Lemon soup" in card and "A bright soup." in card
        assert "- 1 lemon" in card and "- 2 tbsp lemon juice" in card
        assert "1. Mix: Add 2 tbsp lemon juice. [30 sec]" in card
        assert "2. Simmer: Cook gently. [2 min]" in card and "Serve warm." in card and "{0002}" not in card
    assert "Servings: 4" in before and "Servings: 6" in after


def test_documents_keep_last_good_text_and_chat_links(hub: Settings, tmp_path: Path) -> None:
    def artifact(command: str, **data: object) -> dict:
        return tool_use("artifacts", command=command, id="report", **data)

    json_zip(
        tmp_path,
        "conversations",
        [
            chat(
                FIRST,
                turn(
                    sender="assistant",
                    content=[artifact("create", title="Research report", type="text/markdown", content="Early draft.")],
                ),
                turn(
                    sender="assistant", content=[artifact("rewrite", content="Revised analysis. The sample is small.")]
                ),
                turn(sender="assistant", content=[artifact("update", old_str="small", new_str="large")]),
                turn(
                    sender="assistant",
                    content=[artifact("update", old_str="missing sentence", new_str="Wrong replacement.")],
                ),
                turn(
                    sender="assistant",
                    content=[tool_use("create_file", path="/mnt/data/results.txt", file_text="Interim findings.")],
                ),
                turn(
                    sender="assistant",
                    content=[tool_use("Write", file_path="/mnt/data/results.txt", content="Final findings.")],
                ),
                turn(
                    sender="assistant",
                    content=[
                        tool_use(
                            "artifacts",
                            command="create",
                            id="diagram",
                            title="Diagram",
                            type="image/svg+xml",
                            content="<svg/>",
                        )
                    ],
                ),
            )
        ],
    )
    before = git(hub, "rev-parse", "HEAD")
    preview = claude_import.run(hub, export=tmp_path, dry_run=True)
    assert not preview.problems and {kind for kind, _ in preview.counts} == {"conversations", "documents"}
    assert git(hub, "rev-parse", "HEAD") == before
    assert not (hub.root / hub.layout.sources / "claude").exists()
    assert not claude_import.run(hub, export=tmp_path).problems
    (source,) = due(hub)
    chat_text = git(hub, "show", f"HEAD:{source.path}")
    base = f"{hub.layout.sources}/claude/documents/2026/11/{FIRST}"
    report = f"{base}/research-report.md"
    findings = f"{base}/results.md"
    for path in (report, findings):
        assert path in chat_text
        text = git(hub, "show", f"HEAD:{path}")
        fields = header_fields(text)
        assert fields["conversation"] == "Library murals" and fields["date"] == "2026-11-30"
        assert "draft unless the owner adopted it" in text
    report_text = git(hub, "show", f"HEAD:{report}")
    assert "Revised analysis. The sample is large." in report_text and "did not apply cleanly" in report_text
    assert "Early draft." not in report_text and "Wrong replacement." not in report_text
    findings_text = git(hub, "show", f"HEAD:{findings}")
    assert "Final findings." in findings_text and "Interim findings." not in findings_text
    assert "Diagram" in chat_text and "<svg/>" not in chat_text
    assert not (hub.root / base / "diagram.md").exists()
    head = git(hub, "rev-parse", "HEAD")
    assert not claude_import.run(hub, export=tmp_path).problems
    assert not claude_import.run(hub, export=tmp_path, dry_run=True).counts
    assert git(hub, "rev-parse", "HEAD") == head and due(hub) == [source]


def test_file_edits_apply_in_order_and_keep_last_good_text(hub: Settings, tmp_path: Path) -> None:
    path = "/mnt/data/agenda.md"
    json_zip(
        tmp_path,
        "conversations",
        [
            chat(
                FIRST,
                turn(
                    sender="assistant",
                    content=[tool_use("create_file", path=path, file_text="Draft agenda.\nPending. Pending.")],
                ),
                turn(
                    sender="assistant",
                    content=[tool_use("str_replace", path=path, old_str="Draft agenda", new_str="Workshop agenda")],
                ),
                turn(
                    sender="assistant",
                    content=[
                        tool_use("Edit", file_path=path, old_string="Pending", new_string="Confirmed", replace_all=True)
                    ],
                ),
                turn(
                    sender="assistant",
                    content=[
                        tool_use(
                            "Edit", file_path=path, old_string="Confirmed", new_string="Cancelled", replace_all=False
                        )
                    ],
                ),
                turn(
                    sender="assistant",
                    content=[tool_use("str_replace", path="/mnt/data/unknown.md", old_str="Old", new_str="New")],
                ),
            )
        ],
    )
    assert not claude_import.run(hub, export=tmp_path).problems
    (source,) = due(hub)
    base = f"{hub.layout.sources}/claude/documents/2026/11/{FIRST}"
    filed = f"{base}/agenda.md"
    text = git(hub, "show", f"HEAD:{filed}")
    assert "Workshop agenda.\nConfirmed. Confirmed." in text
    assert "did not apply cleanly" in text and "Cancelled" not in text and "Pending" not in text
    chat_text = git(hub, "show", f"HEAD:{source.path}")
    assert chat_text.count(f"Document: agenda.md ({filed})") == 1
    assert "Cancelled" not in chat_text and "unknown.md" not in chat_text
    assert not (hub.root / base / "unknown.md").exists()


def test_document_rewrites_clear_failed_update_marks(hub: Settings, tmp_path: Path) -> None:
    path = "/mnt/data/agenda.md"
    json_zip(
        tmp_path,
        "conversations",
        [
            chat(
                FIRST,
                turn(
                    sender="assistant",
                    content=[
                        tool_use("create_file", path=path, file_text="First draft."),
                        tool_use(
                            "artifacts",
                            id="report",
                            command="create",
                            title="Report",
                            type="text/markdown",
                            content="First report.",
                        ),
                    ],
                ),
                turn(
                    sender="assistant",
                    content=[
                        tool_use("str_replace", path=path, old_str="Missing", new_str="Replacement"),
                        tool_use("artifacts", id="report", command="update", old_str="Missing", new_str="Replacement"),
                    ],
                ),
                turn(
                    sender="assistant",
                    content=[
                        tool_use("Write", file_path=path, content="Final agenda."),
                        tool_use("artifacts", id="report", command="rewrite", content="Final report."),
                    ],
                ),
            )
        ],
    )
    assert not claude_import.run(hub, export=tmp_path).problems
    base = f"{hub.layout.sources}/claude/documents/2026/11/{FIRST}"
    for filename, final in (("agenda.md", "Final agenda."), ("report.md", "Final report.")):
        text = git(hub, "show", f"HEAD:{base}/{filename}")
        assert final in text and "did not apply cleanly" not in text


def test_tool_replies_and_drafted_messages_are_conversation_text(hub: Settings, tmp_path: Path) -> None:
    json_zip(
        tmp_path,
        "conversations",
        [
            chat(
                FIRST,
                turn(sender="assistant", content=[tool_use("SendUserMessage", message="The workshop is confirmed.")]),
                turn(
                    sender="assistant",
                    content=[
                        tool_use(
                            "message_compose_v1",
                            kind="email",
                            summary_title="Workshop invitation",
                            variants=[
                                {"label": "Formal", "subject": "Invitation", "body": "Please join the workshop."},
                                {"body": "See you at the workshop!"},
                            ],
                        )
                    ],
                ),
            )
        ],
    )
    assert not claude_import.run(hub, export=tmp_path).problems
    (source,) = due(hub)
    text = git(hub, "show", f"HEAD:{source.path}")
    reply, drafts = text.split("Drafted message (email): Workshop invitation")
    assert "The workshop is confirmed." in reply
    assert "Formal\n\nSubject: Invitation\n\nPlease join the workshop." in drafts
    assert "See you at the workshop!" in drafts


def test_document_refusals_do_not_file_secrets_or_oversized_sources(
    hub: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    token = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
    monkeypatch.setattr(claude_import, "MAX_SOURCE_BYTES", 4096)
    json_zip(
        tmp_path,
        "conversations",
        [
            chat(
                FIRST,
                turn(
                    sender="assistant",
                    content=[
                        tool_use("Write", file_path="/mnt/data/private.md", content=token),
                        tool_use("Write", file_path="/mnt/data/long.md", content="x" * claude_import.MAX_SOURCE_BYTES),
                        tool_use("Write", file_path="/mnt/data/safe.md", content="A searchable draft."),
                    ],
                ),
            )
        ],
    )
    result = claude_import.run(hub, export=tmp_path)
    assert any("refused by the secret scan" in problem for problem in result.problems)
    assert any("import limit" in problem for problem in result.problems)
    assert all(token not in problem for problem in result.problems)
    (source,) = due(hub)
    text = git(hub, "show", f"HEAD:{source.path}")
    base = f"{hub.layout.sources}/claude/documents/2026/11/{FIRST}"
    assert f"{base}/safe.md" in text and f"{base}/private.md" not in text and f"{base}/long.md" not in text
    assert not (hub.root / base / "private.md").exists() and not (hub.root / base / "long.md").exists()
    for entry in git(hub, "cat-file", "--batch-all-objects", "--batch-check=%(objecttype) %(objectname)").splitlines():
        kind, name = entry.split()
        if kind == "blob":
            assert token not in git(hub, "cat-file", "blob", name)


def test_project_parts_file_knowledge_and_instructions_and_supply_chat_names(
    hub: Settings, settings_path: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rows = [
        project(
            "library",
            "Library",
            knowledge_file("notes/agenda.txt", "Workshop agenda."),
            knowledge_file("data.csv", "sample,values"),
            knowledge_file("script.py", "print('sample')"),
            prompt_template="Use the library vocabulary.",
        )
    ]
    archive = tmp_path / "projects-000.zip"
    with ZipFile(archive, "w") as zipped:
        for row in rows:
            zipped.writestr(f"projects/{row['uuid']}.json", json.dumps(row))
    preview = claude_import.run(hub, projects=tmp_path, dry_run=True)
    assert not preview.problems and {kind for kind, _ in preview.counts} == {"projects"}
    assert not (hub.root / hub.layout.sources / "claude").exists()
    assert import_cli(settings_path, "--projects", str(tmp_path)) == 0
    assert re.search(r"skipped \d+ data or code", capsys.readouterr().out)
    base = f"{hub.layout.sources}/claude/projects/Library"
    agenda = git(hub, "show", f"HEAD:{base}/notes/agenda.txt.md")
    fields = header_fields(agenda)
    assert fields["project"] == "Library" and fields["filename"] == "notes/agenda.txt" and fields["created_at"] == TIME
    assert "Workshop agenda." in agenda
    assert "Use the library vocabulary." in git(hub, "show", f"HEAD:{base}/instructions.md")
    assert not (hub.root / base / "data.csv.md").exists() and not (hub.root / base / "script.py.md").exists()
    json_zip(tmp_path, "conversations", [chat(FIRST, turn("Discuss the workshop."), project_uuid="library")])
    assert not claude_import.run(hub, export=tmp_path).problems
    (source,) = due(hub)
    assert "Claude Project: Library" in source.context
    head = git(hub, "rev-parse", "HEAD")
    archive.unlink()
    (tmp_path / "projects.json").write_text(json.dumps(rows))
    assert not claude_import.run(hub, projects=tmp_path).problems
    (tmp_path / "projects.json").unlink()
    unpacked = tmp_path / "projects"
    unpacked.mkdir()
    for row in rows:
        (unpacked / f"{row['uuid']}.json").write_text(json.dumps(row))
    assert not claude_import.run(hub, projects=tmp_path).problems
    assert not claude_import.run(hub, projects=unpacked, dry_run=True).counts
    assert git(hub, "rev-parse", "HEAD") == head and due(hub) == [source]
    assert hub_main(["--settings", str(settings_path), "index"]) == 0
    capsys.readouterr()
    assert hub_main(["--settings", str(settings_path), "search", "agenda"]) == 0
    assert any(hit["path"] == f"{base}/notes/agenda.txt.md" for hit in json.loads(capsys.readouterr().out)["hits"])


def test_projects_with_duplicate_names_are_distinct_across_exports(hub: Settings, tmp_path: Path) -> None:
    path = tmp_path / "projects.json"
    first = project("first", "Workshop", knowledge_file("agenda.md", "First workshop."))
    second = project("second", "Workshop", knowledge_file("agenda.md", "Second workshop."))
    path.write_text(json.dumps([first]))
    assert not claude_import.run(hub, projects=tmp_path, scope="scope-a").problems
    path.write_text(json.dumps([second]))
    assert not claude_import.run(hub, projects=tmp_path, scope="scope-b").problems
    tree = f"{hub.layout.sources}/claude/projects"
    filed = [
        git(hub, "show", f"HEAD:{name}")
        for name in git(hub, "ls-tree", "-r", "--name-only", "HEAD", "--", tree).splitlines()
    ]
    assert any("First workshop." in note and header_fields(note)["scope"] == "scope-a" for note in filed)
    assert any("Second workshop." in note and header_fields(note)["scope"] == "scope-b" for note in filed)
    head = git(hub, "rev-parse", "HEAD")
    assert not claude_import.run(hub, projects=tmp_path, scope="scope-b", dry_run=True).counts
    path.write_text(json.dumps([first, second]))
    result = claude_import.run(hub, projects=tmp_path, scope="scope-a")
    assert result.problems and any("scope-b" in problem for problem in result.problems)
    assert git(hub, "rev-parse", "HEAD") == head
    token = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
    first["docs"].extend([knowledge_file("../escape.md", "Unsafe path."), knowledge_file("private.md", token)])
    path.write_text(json.dumps([first]))
    result = claude_import.run(hub, projects=tmp_path, scope="scope-a")
    assert any("unsafe file path" in problem for problem in result.problems)
    assert any("refused by the secret scan" in problem for problem in result.problems)
    assert all(token not in problem for problem in result.problems)
    assert git(hub, "rev-parse", "HEAD") == head


def test_renamed_project_reuses_its_original_folder(hub: Settings, tmp_path: Path) -> None:
    path = tmp_path / "projects.json"
    original = project("reading", "Reading", knowledge_file("agenda.md", "Original agenda."))
    path.write_text(json.dumps([original]))
    assert not claude_import.run(hub, projects=tmp_path).problems
    renamed = project("reading", "Library", knowledge_file("agenda.md", "Revised agenda."))
    new = project("workshop", "Reading", knowledge_file("agenda.md", "Another agenda."))
    path.write_text(json.dumps([renamed, new]))
    assert not claude_import.run(hub, projects=tmp_path).problems
    base = f"{hub.layout.sources}/claude/projects"
    agenda = git(hub, "show", f"HEAD:{base}/Reading/agenda.md")
    assert header_fields(agenda)["project"] == "Library" and "Revised agenda." in agenda
    assert not (hub.root / base / "Library").exists()
    assert "Another agenda." in git(hub, "show", f"HEAD:{base}/Reading (workshop)/agenda.md")
    assert not claude_import.run(hub, projects=tmp_path, dry_run=True).counts
