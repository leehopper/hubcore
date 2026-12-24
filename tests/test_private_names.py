from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from hubcore.layout import subjects, update_subject_header
from hubcore.scope import add_subject
from hubcore.settings import Settings

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"


@pytest.fixture
def repo(hub: Settings, settings_path: Path, tmp_path: Path) -> Path:
    add_subject(hub, "Ada Jones", "person", "shared", ("email:ada@example.com",))
    add_subject(hub, "Zo\u00eb Andr\u00e9", "person", "shared", ())
    add_subject(hub, "Sam Rivers", "person", "shared", ())
    add_subject(hub, "Planting Plan", "project", "scope-a", ())
    [ada] = [subject for subject in subjects(hub).values() if subject.title == "Ada Jones"]
    ada.path.write_bytes(update_subject_header(ada, retired=("alias:Ada Birchwood",)))
    command = [sys.executable, str(SCRIPTS / "private-names-rules"), "--hub", str(settings_path)]
    rules = subprocess.run(
        [*command, "--word", "Orchard", "--allow", "Sam Rivers"], capture_output=True, text=True, check=True
    )
    (tmp_path / "names.toml").write_text(rules.stdout)
    repo = tmp_path / "public"
    for args in (
        ("init", "-q", str(repo)),
        ("-C", str(repo), "config", "hub.privateNames", str(tmp_path / "names.toml")),
    ):
        subprocess.run(["git", *args], check=True)
    return repo


def refused(repo: Path, name: str, text: str) -> bool:
    (repo / name).write_text(text)
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    result = subprocess.run([str(SCRIPTS / "private-names"), "staged"], cwd=repo, capture_output=True, text=True)
    subprocess.run(["git", "rm", "-qf", name], cwd=repo, check=True)
    return result.returncode != 0


def test_the_hubs_people_and_the_listed_words_are_stopped_before_a_commit(repo: Path) -> None:
    for text in (
        "ask ada\njones",
        "to ADA@example.com",
        "the orchard account",
        "by Ada Birchwood.",
        "met Zo\u00eb Andr\u00e9 today",
    ):
        assert refused(repo, "note.md", text), text
    for name in ("orchard-plan.md", "Zo\u00eb Andr\u00e9.md"):
        assert refused(repo, name, "nothing here"), name
    for text in ("by Sam Rivers", "the Planting Plan", "orchards", "Ada"):
        assert not refused(repo, "note.md", text), text


def test_a_name_in_a_commit_message_is_stopped_before_a_push(repo: Path) -> None:
    identity = ("-c", "user.name=Sam Rivers", "-c", "user.email=sam@example.org")
    for message, code in (("A plain change", 0), ("As Ada Jones asked", 1)):
        subprocess.run(["git", *identity, "commit", "-q", "--allow-empty", "-m", message], cwd=repo, check=True)
        done = subprocess.run([str(SCRIPTS / "private-names"), "history"], cwd=repo, capture_output=True, text=True)
        assert done.returncode == code, message
