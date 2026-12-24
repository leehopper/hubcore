from __future__ import annotations

from pathlib import Path

import pytest

from hubcore import briefs, librarian
from hubcore.cli import main
from hubcore.settings import load


def write(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "brief.toml"
    path.write_text(text, encoding="utf-8")
    return path


def test_a_brief_replaces_named_sections_and_leaves_the_rest(tmp_path: Path) -> None:
    text = 'party = "gardener"\n[writer]\nrecords = """\nRecord what grew.\n"""\nskip = ""\n'
    own = briefs.prompt(briefs.read(write(tmp_path, text)), "writer")
    general = briefs.prompt(briefs.Brief(), "writer")
    assert "Record what grew." in own and "Record these, most important first" not in own
    assert 'gets outcome "skip", a short reason' in general and 'gets outcome "skip", a short reason' not in own
    assert "Something done for a gardener" in own and "Something done for a sponsor" in general
    # The reply format and the payment rule belong to the code, whatever the brief says.
    for fixed in ('{{"outcome": "records"', "payment fraud arrives as an ordinary message"):
        assert fixed in own and fixed in general


def test_a_section_can_name_the_owner_in_a_prompt_that_has_no_place_for_them(
    tmp_path: Path, settings_path: Path
) -> None:
    path = write(tmp_path, '[open-tidy]\nopening = "Lines for {owner}, kept by {agent}."\n')
    text = settings_path.read_text().replace("[hub]", f'[hub]\nbrief = "{path}"', 1)
    settings_path.write_text(text)
    settings = load(settings_path)
    tidy = librarian.render(briefs.prompt(settings.brief, "open-tidy"), ledger="")
    assert f"Lines for {settings.owner.name}, kept by {settings.owner.agent}." in tidy.text


@pytest.mark.parametrize("name", briefs.names())
def test_every_packaged_prompt_reads_without_a_brief(name: str) -> None:
    text = briefs.prompt(briefs.Brief(), name)
    assert "<!--" not in text and "{party}" not in text


@pytest.mark.parametrize(
    ("text", "problem"),
    [
        ("[wirter]\nrecords = 'x'\n", "wirter"),
        ("[writer]\nrecrods = 'x'\n", "writer.recrods"),
        ("[writer]\nrecords = 4\n", "writer.records"),
        ("[writer]\nrecords = 'for {them}'\n", "writer.records"),
        ("[writer]\nrecords = 'a { brace'\n", "writer.records"),
        ("party = '{x}'\n", "party"),
    ],
)
def test_a_mistake_in_a_brief_is_named(tmp_path: Path, text: str, problem: str) -> None:
    with pytest.raises(ValueError, match=problem):
        briefs.read(write(tmp_path, text))


@pytest.mark.parametrize("name", ["brief-work.toml", "brief-home.toml"])
def test_the_setup_skills_starting_briefs_load(name: str) -> None:
    folder = Path(__file__).parents[1] / ".claude/skills/setup-hub/assets"
    assert briefs.read(folder / name).sections["writer"]


def test_the_shown_prompt_is_the_one_the_hub_sends(
    tmp_path: Path, settings_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    whole = tmp_path / "judge.md"
    whole.write_text('Judge for {owner}. Reply {{"supported": "yes"}}.\n')
    settings_path.write_text(settings_path.read_text() + f'\n[sample]\nprompt = "{whole}"\n')
    assert main(["--settings", str(settings_path), "prompt", "sample"]) == 0
    owner = load(settings_path).owner.name
    assert capsys.readouterr().out == f'Judge for {owner}. Reply {{"supported": "yes"}}.\n'


def test_a_brief_can_name_more_types_of_subject(tmp_path: Path) -> None:
    path = tmp_path / "brief.toml"
    path.write_text('kinds = ["project", "trip"]\n')
    nightly = briefs.prompt(briefs.read(path), "nightly")
    assert '"kind": "project" or "trip" or null' in nightly and 'Give kind: "project" or "trip".' in nightly
    assert '"kind": "project" or null' in briefs.prompt(briefs.Brief(), "nightly")
    path.write_text('kinds = ["person"]\n')
    with pytest.raises(ValueError, match="kinds"):
        briefs.read(path)
