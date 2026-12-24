from __future__ import annotations

import json
from pathlib import Path

import pytest
from test_openlist import call, capture, configure, entry_id, ledger_path, prompts, reply, show

from hubcore.settings import Settings, SettingsError, load

TEMPLATE = (
    "Read for {owner} on {day}. {rules}\n===== OPEN =====\n{ledger}\n"
    "===== RECENTLY CLOSED =====\n{closed}\n{conversations}"
)
DAY = "2026-01-10"
NOW = f"{DAY}T11:00Z"
LATER = "2026-01-11T11:00Z"


def test_default_reader_gets_no_findings_and_the_views_show_them(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    configure(settings_path)
    capsys.readouterr()
    assert call(settings_path, "open", "add", "--now", NOW, "--kind", "owes", "--statement", "Prepare the agenda.") == 0
    identifier = json.loads(capsys.readouterr().out)["added"]
    finding = "The venue is confirmed. The agenda still needs review."
    look = ("--outcome", "moved", "--where", "Mail", "--proves", finding)
    assert call(settings_path, "open", "look", identifier, "--now", NOW, *look) == 0
    capture(hub, "Jamie", f"{DAY}T12:00:00+00:00", "12:00: Jamie: See you Monday.")
    reply(settings_path)
    assert call(settings_path, "open", "--now", LATER) == 0
    capsys.readouterr()
    (prompt,) = prompts(settings_path)
    assert "Prepare the agenda." in prompt and finding not in prompt
    assert finding not in (hub.root / "open.md").read_text()
    assert finding in show(settings_path, capsys, LATER)


@pytest.mark.parametrize("text", [None, "", "{owner} {invalid}", TEMPLATE.replace("{closed}", "{closed")])
def test_invalid_template_preserves_existing_ledger(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str], text: str | None
) -> None:
    template = settings_path.with_name("reader.md")
    template.write_text(TEMPLATE)
    configure(settings_path, options=f"reader_prompt = {json.dumps(str(template))}\n")
    assert call(settings_path, "open", "add", "--now", NOW, "--kind", "owes", "--statement", "Prepare the agenda.") == 0
    files = [ledger_path(hub), ledger_path(hub).with_suffix(".journal.jsonl"), hub.root / "open.md"]
    before = [path.read_bytes() for path in files]
    if text is None:
        template.unlink()
    else:
        template.write_text(text)
    reply(settings_path)
    capture(hub, "agenda", f"{DAY}T12:00:00+00:00", "12:00: Owner: I will file the minutes.")
    assert call(settings_path, "open", "--now", LATER) == 2
    assert "open.reader_prompt" in capsys.readouterr().out
    assert [path.read_bytes() for path in files] == before
    assert prompts(settings_path) == []


def test_open_reader_prompt_requires_an_absolute_path(settings_path: Path) -> None:
    configure(settings_path, options='reader_prompt = "reader.md"\n')
    with pytest.raises(SettingsError, match=r"open.reader_prompt: must be absolute"):
        load(settings_path)


def test_configured_reader_and_views_keep_current_findings(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    template = settings_path.with_name("reader.md")
    template.write_text(TEMPLATE)
    configure(settings_path, options=f"reader_prompt = {json.dumps(str(template))}\n")
    reply(settings_path)
    capsys.readouterr()

    def add(statement: str) -> str:
        assert call(settings_path, "open", "add", "--now", NOW, "--kind", "waiting", "--statement", statement) == 0
        return json.loads(capsys.readouterr().out)["added"]

    partial = add("Release blocks cleanup.")
    done = add("Wait for the receipt.")
    reopened = add("Wait for the slides.")

    def look(identifier: str, outcome: str, *args: str) -> None:
        assert (
            call(
                settings_path, "open", "look", identifier, "--now", NOW, "--outcome", outcome, "--where", "Mail", *args
            )
            == 0
        )
        capsys.readouterr()

    confirmed = "Release landed. Cleanup still needs Sam's handoff."
    look(partial, "moved", "--proves", confirmed, "--next", "2026-01-11")
    look(partial, "could_not_look", "--proves", "Mail access failed. Jamie can restore it.", "--next", "2026-01-12")
    look(done, "settled", "--quote", "The receipt arrived Tuesday.", "--proves", "Jamie has the receipt.")
    look(reopened, "settled", "--quote", "Those slides were delivered.", "--proves", "Prior slides were delivered.")
    assert (
        call(
            settings_path,
            "open",
            "--now",
            LATER,
            "reopen",
            reopened,
            "--said",
            "The previous delivery missed the new slides.",
        )
        == 1
    )
    capsys.readouterr()
    assert (
        call(settings_path, "open", "--now", LATER, "reopen", reopened, "--said", "Please reopen for the new slides.")
        == 0
    )
    capsys.readouterr()

    capture(hub, "late-plan", f"{DAY}T12:00:00+00:00", "12:00: Jamie: This old plan says the release blocks cleanup.")
    assert call(settings_path, "open", "--now", LATER) == 0
    capsys.readouterr()
    (prompt,) = prompts(settings_path)
    opened, recent = prompt.split("===== OPEN =====\n")[1].split("===== RECENTLY CLOSED =====\n")
    by_id = {row["id"]: row for row in map(json.loads, opened.splitlines())}
    finding = by_id[partial]["finding"]
    assert by_id[partial]["statement"] == "Release blocks cleanup." and by_id[partial]["sent"]
    assert finding == {
        "at": "2026-01-10T11:00:00+00:00",
        "outcome": "could_not_look",
        "where": "Mail",
        "proves": f"Mail access failed. Jamie can restore it.\nLast confirmed remainder: {confirmed}",
        "next_look": "2026-01-12",
    }
    assert by_id[reopened]["finding"]["outcome"] == "reopened"
    assert "Prior slides were delivered." not in prompt
    closure = json.loads(recent.splitlines()[0])
    assert (closure["id"], closure["why"], closure["finding"]["proves"]) == (
        done,
        "looked_settled",
        "Jamie has the receipt.",
    )
    for visible in ((hub.root / "open.md").read_text(), show(settings_path, capsys, LATER)):
        assert "could_not_look" in visible and confirmed in visible
        assert "Prior slides were delivered." not in visible
    assert entry_id(show(settings_path, capsys, LATER, "--evidence"), "Release blocks cleanup.") == partial
    assert "Jamie has the receipt." in show(settings_path, capsys, LATER, "--closed")

    quiet_day = "2026-01-15T11:00Z"
    asked = ("--outcome", "brought", "--where", "Mail", "--proves", "Sam decides who runs the cleanup.")
    assert call(settings_path, "open", "look", partial, "--now", quiet_day, *asked, "--next", "2026-01-20") == 0
    assert call(settings_path, "open", "--now", quiet_day) == 0
    published = (hub.root / "open.md").read_text()
    assert entry_id(published.split("## To bring", 1)[1], "Release blocks cleanup.") == partial
