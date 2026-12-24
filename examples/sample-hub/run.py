#!/usr/bin/env python3
"""Build a small made-up hub in a temporary folder and show what it does. Needs Python 3.11+ and git.

python3 examples/sample-hub/run.py [--keep FOLDER]
"""

from __future__ import annotations

import argparse
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
SOURCE = HERE.parents[1] / "src"
SCOPES = {
    "1": "harbor-museum",
    "2": "harbor-museum",
    "3": "elm-street-garden",
    "4": "harbor-museum",
    "5": "harbor-museum",
}

ENTRY = "import sys; from hubcore.cli import main; sys.exit(main())"
SETTINGS = """\
[hub]
name = "sample"
root = {root}
state = {state}
branch = "main"
timezone = "Etc/UTC"
[owner]
name = "Tom Alder"
agent = "Assistant"
[scopes]
names = ["harbor-museum", "elm-street-garden"]
[scopes.roots]
"harbor-museum" = "Harbor Museum"
"elm-street-garden" = "Elm Street Garden"
[librarian]
command = {command}
model_family = "scripted"
"""


class Hub:
    def __init__(self, folder: Path) -> None:
        self.root = folder / "hub"
        self.settings = folder / "hub.toml"
        command = [sys.executable, str(HERE / "writer.py")]
        self.settings.write_text(
            SETTINGS.format(
                root=json.dumps(str(self.root)), state=json.dumps(str(folder / "state")), command=json.dumps(command)
            )
        )
        self.env = os.environ | {"PYTHONPATH": str(SOURCE)}
        self.env |= {f"GIT_{who}_{what}": f"sample{'@example.com' if what == 'EMAIL' else ''}"
                     for who in ("AUTHOR", "COMMITTER") for what in ("NAME", "EMAIL")}  # fmt: skip

    def __call__(self, *args: str, show: bool = False) -> str:
        if show:
            print(f"\n$ hub {shlex.join(args)}")
        command = [sys.executable, "-c", ENTRY, "--settings", str(self.settings), *args]
        result = subprocess.run(command, env=self.env, capture_output=True, text=True, check=False)
        if result.returncode:
            sys.exit(f"hub {args[0]} failed: {result.stderr or result.stdout}")
        return result.stdout.strip()

    def git(self, *args: str) -> str:
        command = ["git", "-C", str(self.root), *args]
        return subprocess.run(command, env=self.env, capture_output=True, text=True, check=True).stdout.strip()


def say(text: str) -> None:
    print(f"\n{text}")


def capture(hub: Hub, path: Path) -> None:
    target = hub.root / "sources" / path.name
    shutil.copy(path, target)
    hub.git("add", "--", str(target))
    hub.git("commit", "-qm", f"Capture {path.stem}")
    title, day = (line.split(": ", 1)[1].strip('"') for line in path.read_text().splitlines()[1:3])
    hub("enqueue", "--family", "sample", "--source-id", f"sample:{path.stem}", "--path", f"sources/{path.name}",
        "--scope", SCOPES[path.name[0]], "--context", f"title: {title}\ndate: {day}")  # fmt: skip


def show(hub: Hub) -> None:
    hub("init")
    hub("subject", "add", "--title", "Ticketing page", "--type", "project", "--scope", "harbor-museum",
                    "--about", "The museum's new online ticketing page")  # fmt: skip
    hub("subject", "add", "--title", "Garden watering", "--type", "project", "--scope", "elm-street-garden",
        "--about", "Taps, hoses and the watering rota at the community garden")  # fmt: skip
    for path in sorted((HERE / "sources").glob("*.md")):
        capture(hub, path)
    say(
        "Five made-up sources are filed: a call, an email, two chat threads and a thank-you, from the owner's\n"
        "job and the garden they help run."
    )

    stats = json.loads(hub("intake", "--stats", show=True))
    say(
        f"The writer was called {stats['calls']} times. {stats['landed']} sources gave records and {stats['skipped']} "
        f"had nothing worth keeping.\n{stats['refused']} first tries were refused and written again: one had changed "
        "the words of a quote, and one\nfiled the garden's work under the museum's project."
    )

    records = json.loads(
        hub("timeline", "Ticketing page", "--since", "2026-03-01", "--until", "2026-03-31", show=True)
    )["records"]
    for record in records:
        print(f'  {record["day"]}  {record["kind"]:<10}  {record["statement"]}\n{"":14}"{record["quote"]}"')
        print(f"{'':14}{record['source_id']}@{record['version']}")
    say("Both launch dates are there. The later one is what holds now, and the earlier one shows what changed.")

    hub("index")
    found = json.loads(hub("search", "when does ticketing launch", "--k", "3", show=True))
    for hit in found["hits"]:
        print(f"  {hit['title']} ({hit['kind']})\n    {' '.join(hit['excerpt'].split())[:150]}")

    say("Every step is a git commit, so any page can be read as it stood on any day.")
    print("\n$ git log --format=%s -n 8")
    print("\n".join(f"  {line}" for line in hub.git("log", "--format=%s", "-n", "8").splitlines()))
    problems = hub("health", show=True)
    print(f"  {problems or '(silent: nothing is wrong)'}")


def main() -> None:
    if sys.version_info < (3, 11):  # noqa: UP036 - the check is for people whose python3 is older
        found = ".".join(map(str, sys.version_info[:2]))
        sys.exit(f"This needs Python 3.11 or newer, and python3 here is {found}. Try python3.11 or a later one.")
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--keep", type=Path, metavar="FOLDER", help="build the hub in this new folder and leave it")
    args = parser.parse_args()
    if args.keep:
        args.keep.mkdir(parents=True)
        show(Hub(args.keep.resolve()))
        print(f"\nThe hub is in {args.keep}/hub.")
        return
    with tempfile.TemporaryDirectory() as folder:
        show(Hub(Path(folder).resolve()))


if __name__ == "__main__":
    main()
