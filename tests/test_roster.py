from __future__ import annotations

import json
import os
import stat
import sys
from pathlib import Path

import pytest

from hubcore.settings import SettingsError, load
from hubhost.people_settings import PeopleSettings, read_people_settings
from hubhost.roster import load_roster, normalize_key, refresh_roster


@pytest.mark.parametrize("command", ['"list"', "[]", '["list"]', '["/bin/list", 1]', '["/bin/list"]'])
def test_command_requires_absolute_program_string_arguments_and_destination(settings_path: Path, command: str) -> None:
    with settings_path.open("a") as stream:
        stream.write(f"\n[people]\nroster_command = {command}\n")
        if command != '["/bin/list"]':
            stream.write(f'roster_path = "{settings_path.parent / "people.json"}"\n')
    with pytest.raises(SettingsError, match="roster_command"):
        read_people_settings(load(settings_path))


def test_refresh_saves_the_organizations_roster(tmp_path: Path) -> None:
    path = tmp_path / "roster.json"
    command = tmp_path / "directory"
    command.write_text(f"""#!{sys.executable}
import os, sys
assert os.environ["PATH"].split(os.pathsep)[0] == sys.argv[1]
assert sys.stdin.read() == ""
print('{{"source":"directory","people":{{"jo-example":{{"name":"Jo Example"}}}}}}')
""")
    command.chmod(0o755)
    roster = PeopleSettings((), path, (str(command), str(tmp_path)))
    assert refresh_roster(roster, bin_dir=str(tmp_path)) == ""
    data = json.loads(path.read_text())
    assert data["synced"] and data["source"] == "directory"
    assert data["people"] == load_roster(path) == {"jo-example": {"name": "Jo Example", "role": ""}}
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    command.unlink()
    assert refresh_roster(roster) == ""


@pytest.mark.parametrize(
    "output",
    [
        "sensitive",
        "[]",
        '{"people":{}}',
        '{"people":{"a":{"name":"Jo Example"},"b":{"name":1}}}',
        '{"people":{"a":{"name":"Jo Example","role":false}}}',
        '{"source":1,"people":{"a":{"name":"Jo Example"}}}',
        "exit",
    ],
)
def test_failed_refresh_keeps_previous_file_and_hides_output(tmp_path: Path, output: str) -> None:
    path = tmp_path / "roster.json"
    old = b'{"people":{"jo-example":{"name":"Jo Example"}}}'
    path.write_bytes(old)
    os.utime(path, (1, 1))
    code = "import sys; print('sensitive', file=sys.stderr); print(sys.argv[1])"
    if output == "exit":
        code = "import sys; print(sys.argv[1]); sys.exit('sensitive')"
        output = old.decode()
    problem = refresh_roster(PeopleSettings((), path, (sys.executable, "-c", code, output)))
    assert "did not refresh" in problem and len(problem.splitlines()) == 1
    assert "sensitive" not in problem and "Jo Example" not in problem
    assert path.read_bytes() == old and path.stat().st_mtime == 1


def test_normalize_key() -> None:
    assert normalize_key("  J.R. Example ") == normalize_key("j.r.example") == "j-r-example"
