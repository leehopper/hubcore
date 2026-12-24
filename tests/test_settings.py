from __future__ import annotations

from pathlib import Path

import pytest

from hubcore.cli import main
from hubcore.settings import SettingsError, load


def test_valid_settings(settings_path: Path) -> None:
    settings = load(settings_path)
    assert settings.name == "example"
    assert settings.root == settings_path.parent / "hub"
    assert settings.state == settings_path.parent / "state"
    assert settings.scopes == ("shared", "scope-a", "scope-b")
    assert settings.extra == {"adapter": {"folders": ["inbox"]}}
    assert settings.layout.sources == "sources"
    assert settings.queue.max_attempts == 4
    assert settings.health.due_hours == 24


SCHEDULE = """
[schedule]
label_prefix = "org.example"
profile = "example-hub"

[[schedule.jobs]]
name = "capture"
cron = "10 0,6-20 * * *"
command = ["capture.sh", "an argument", ""]
credentials = false
"""


def test_schedule_settings_resolve_a_bare_executable_and_default_the_timeout(settings_path: Path) -> None:
    settings_path.write_text(settings_path.read_text() + SCHEDULE)
    loaded = load(settings_path)
    schedule = loaded.schedule
    assert schedule is not None and schedule.profile_home == settings_path.parent
    (job,) = schedule.jobs
    assert job.name == "capture"
    assert job.command == (str(settings_path.parent / "scripts/capture.sh"), "an argument", "")
    assert (job.timeout, job.credentials) == (3600, False)
    assert "schedule" not in loaded.extra


@pytest.mark.parametrize(
    ("original", "replacement", "message"),
    [
        ('cron = "10 0,6-20 * * *"', 'cron = "5 24 * * *"', "schedule.jobs.capture.cron: invalid hour"),
        ('["capture.sh", "an argument", ""]', '"capture.sh"', "schedule.jobs.capture.command"),
        ('"capture.sh"', '"../capture.sh"', "schedule.jobs.capture.command"),
        ("credentials = false", "credentials = 1", "schedule.jobs.capture.credentials"),
        ("credentials = false", "credentials = false\ntimeout = 0", "schedule.jobs.capture.timeout"),
        ("schedule.jobs", "schedule.job", "schedule.job: unknown key"),
        ("[schedule]", '[schedule]\npath = "/bin"', "schedule.path: expected list"),
        ("[schedule]", '[schedule]\npath = ["relative/bin"]', "schedule.path: expected an absolute directory"),
        ("[schedule]", '[schedule]\npath = ["/one/bin:/two/bin"]', "schedule.path: expected an absolute directory"),
    ],
)
def test_bad_schedule_rows_name_the_problem(settings_path: Path, original: str, replacement: str, message: str) -> None:
    settings_path.write_text(settings_path.read_text() + SCHEDULE.replace(original, replacement))
    with pytest.raises(SettingsError, match=message):
        load(settings_path)


def test_home_relative_paths_resolve_under_the_account(settings_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(settings_path.parent))
    content = settings_path.read_text(encoding="utf-8")
    home = str(settings_path.parent)
    settings_path.write_text(content.replace(f'"{home}/', '"~/'), encoding="utf-8")
    assert '"~/' in settings_path.read_text(encoding="utf-8")
    settings = load(settings_path)
    assert settings.root == settings_path.parent / "hub"
    assert settings.state == settings_path.parent / "state"


@pytest.mark.parametrize(
    ("old", "new", "key"),
    [
        ('name = "example"\n', "", "hub.name"),
        ('name = "example"', "name = 42", "hub.name"),
        ('root = "{root}"', 'root = "relative"', "hub.root"),
        ('state = "{state}"', 'state = "{root}/state"', "hub.state"),
        ('shared = "The organization"', 'scope-c = "A scope not named"', "scopes.roots"),
        ("[hub]", '[hub]\nbrief = "brief.toml"', "hub.brief"),
        ("[adapter]", '[health.gaps]\nmeeting = "2 days"\n[adapter]', "health.gaps.meeting"),
    ],
)
def test_bad_settings_name_the_key_and_exit_two(
    settings_path: Path, capsys: pytest.CaptureFixture[str], old: str, new: str, key: str
) -> None:
    paths = {"root": str(settings_path.parent / "hub"), "state": str(settings_path.parent / "state")}
    content = settings_path.read_text(encoding="utf-8")
    settings_path.write_text(content.replace(old.format(**paths), new.format(**paths)), encoding="utf-8")
    with pytest.raises(SettingsError, match=key):
        load(settings_path)
    assert main(["--settings", str(settings_path), "health"]) == 2
    output = capsys.readouterr()
    assert key in output.out
    assert output.out.strip() and "\n" not in output.out.strip()
    assert output.err == ""


def test_librarian_settings_are_typed_and_optional(settings_path: Path) -> None:
    assert load(settings_path).librarian.command == ()
    with settings_path.open("a") as stream:
        stream.write(
            '\n[librarian]\ncommand = ["/model", "--flag"]\nworkers = 3\ntimeout = 20\npart_chars = 100\n'
            'writer_prompt = "/writer.md"\nnightly_prompt = "/nightly.md"\n'
        )
    settings = load(settings_path)
    assert settings.librarian.command == ("/model", "--flag")
    assert settings.librarian.workers == 3 and settings.librarian.timeout == 20
    assert settings.librarian.part_chars == 100 and settings.librarian.writer_prompt == Path("/writer.md")
    assert settings.librarian.nightly_prompt == Path("/nightly.md")
    assert "librarian" not in settings.extra


@pytest.mark.parametrize(
    "field,value",
    [
        ("command", "[]"),
        ("command", '"/model"'),
        ("command", '["/model", 2]'),
        ("workers", "0"),
        ("timeout", "false"),
        ("part_chars", "-1"),
        ("writer_prompt", '"relative.md"'),
    ],
)
def test_bad_librarian_settings_name_the_key(settings_path: Path, field: str, value: str) -> None:
    with settings_path.open("a") as stream:
        stream.write(f"\n[librarian]\n{field} = {value}\n")
    with pytest.raises(SettingsError, match=f"librarian.{field}"):
        load(settings_path)


def test_sample_prompt_must_be_absolute(settings_path: Path) -> None:
    with settings_path.open("a", encoding="utf-8") as stream:
        stream.write('\n[sample]\nprompt = "relative.md"\n')
    with pytest.raises(SettingsError, match=r"sample\.prompt: must be absolute"):
        load(settings_path)


def test_writers_are_read_in_order_with_the_default_worker_count(settings_path: Path) -> None:
    with settings_path.open("a") as stream:
        stream.write(
            '\n[librarian]\ncommand = ["/default"]\nworkers = 3\n'
            '[[librarian.writers]]\nprefixes = ["slack:", "files:"]\ncommand = ["/chat"]\nworkers = 2\n'
            '[[librarian.writers]]\nprefixes = ["meeting:"]\ncommand = ["/meetings"]\n'
        )
    writers = load(settings_path).librarian.writers
    assert [(w.prefixes, w.command, w.workers) for w in writers] == [
        (("slack:", "files:"), ("/chat",), 2),
        (("meeting:",), ("/meetings",), 3),
    ]


@pytest.mark.parametrize(
    "entry,key",
    [
        ('[[librarian.writers]]\nprefixes = []\ncommand = ["/chat"]', "librarian.writers"),
        ('[[librarian.writers]]\nprefixes = ["slack:"]\ncommand = ["/chat"]\nmodel = "a"', "librarian.writers"),
        ('[[librarian.writer]]\nprefixes = ["slack:"]\ncommand = ["/chat"]', "librarian: unknown key writer"),
    ],
)
def test_a_bad_writer_is_refused_with_one_line(
    settings_path: Path, capsys: pytest.CaptureFixture[str], entry: str, key: str
) -> None:
    with settings_path.open("a") as stream:
        stream.write(f'\n[librarian]\ncommand = ["/default"]\n{entry}\n')
    assert main(["--settings", str(settings_path), "status"]) == 2
    output = capsys.readouterr().out.strip()
    assert output.startswith(key) and "\n" not in output


@pytest.mark.parametrize(
    "default_fallback,entry_fallback,family,problem",
    [
        ("missing", "", "other-family", "unknown writer"),
        ("default", "", "other-family", "cannot fall back to itself"),
        ("backup", "", "main-family", "different model_family"),
        ("", "missing", "other-family", "unknown writer"),
        ("", "backup", "other-family", "cannot fall back to itself"),
        ("", "default", "main-family", "different model_family"),
    ],
)
def test_invalid_writer_fallbacks_are_refused(
    settings_path: Path, default_fallback: str, entry_fallback: str, family: str, problem: str
) -> None:
    with settings_path.open("a") as stream:
        stream.write('\n[librarian]\ncommand = ["/default"]\nmodel_family = "main-family"\n')
        if default_fallback:
            stream.write(f'fallback = "{default_fallback}"\n')
        stream.write(f'[[librarian.writers]]\nname = "backup"\ncommand = ["/backup"]\nmodel_family = "{family}"\n')
        if entry_fallback:
            stream.write(f'fallback = "{entry_fallback}"\n')
    with pytest.raises(SettingsError, match=problem):
        load(settings_path)
