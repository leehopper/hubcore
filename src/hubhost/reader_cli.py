"""`hub-read`: one search, read, folder list or header of a hub, printed as one JSON object.

The object has `code` and `text`. The query or path comes after `--`, so text from a model is
never read as an option. A call the core cannot answer prints code `unavailable` and exits 1; a
refused request prints code `refused` and exits 0.
"""

from __future__ import annotations

import argparse
import io
import json
import sys
from collections.abc import Callable
from contextlib import closing, redirect_stderr
from dataclasses import asdict, replace
from pathlib import Path

from hubcore import index
from hubcore.settings import SettingsError, load
from hubhost import reader


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="hub-read", exit_on_error=False)
    parser.add_argument("--settings", type=Path, required=True)
    commands = parser.add_subparsers(dest="command", required=True)
    find = commands.add_parser("search", exit_on_error=False)
    find.add_argument("--scope", default="")
    find.add_argument("--k", type=int, default=10)
    find.add_argument("query")
    read = commands.add_parser("read", exit_on_error=False)
    read.add_argument("--offset", type=int, default=1)
    read.add_argument("--limit", type=int, default=0)
    read.add_argument("--version", default="")
    read.add_argument("--view", default="")
    read.add_argument("path")
    for name in ("list", "header"):
        commands.add_parser(name, exit_on_error=False).add_argument("path")
    return parser


def open_hub(settings_path: Path) -> reader.Hub:
    """The hub a settings file names, with its index open read-only. The caller closes `db`."""
    settings = load(settings_path.resolve())
    refused = reader.refused_parts(settings)
    return reader.Hub(settings, index.open_db(settings), refused)


def call(hub: reader.Hub, args: argparse.Namespace) -> reader.Answer:
    """One parsed call against an open hub; a refused request comes back as code `refused`."""
    try:
        if args.command == "search":
            answer = reader.Answer("ok", reader.search(hub, args.query, args.scope, args.k))
        elif args.command == "list":
            answer = reader.list_folder(hub, args.path)
        elif args.command == "header":
            answer = reader.header(hub, args.path)
        else:
            answer = reader.read_page(hub, args.path, args.offset, args.limit, args.version, args.view)
    except reader.Refused as error:
        return reader.Answer("refused", str(error))
    return replace(answer, paths=tuple(dict.fromkeys(path for path in hub.named if path)))


def main(argv: list[str] | None = None, out: Callable[[str], object] = print) -> int:
    try:
        with redirect_stderr(io.StringIO()):
            try:
                args = _parser().parse_args(argv)
            except SystemExit as error:
                raise ValueError("usage: invalid arguments; see hub-read --help") from error
    except (ValueError, argparse.ArgumentError) as error:
        out(json.dumps({"code": "usage", "text": str(error)}))
        return 2
    try:
        hub = open_hub(args.settings)
        with closing(hub.db):
            answer = call(hub, args)
    except (reader.Unavailable, SettingsError, *reader.FAILURES) as error:
        out(json.dumps({"code": "unavailable", "text": type(error).__name__}))
        return 1
    out(json.dumps(asdict(answer)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
