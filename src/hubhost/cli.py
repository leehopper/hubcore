"""Install host capture commands alongside the hub core's CLI."""

from __future__ import annotations

import argparse
from pathlib import Path

from hubcore.cli import main as core_main
from hubcore.settings import Settings
from hubhost.people_settings import FAMILIES


def _people_pass(settings: Settings, args: argparse.Namespace) -> int:
    # Ordinary core commands do not require the capture extra.
    from hubhost.people_pass import run

    return run(settings, dry_run=args.dry_run, report=args.report, families=args.family or FAMILIES, quiet=args.quiet)


def _texts_pictures(settings: Settings, args: argparse.Namespace) -> int:
    from hubhost.texts_picture import print_pictures

    return print_pictures(settings, args.text_file)


def _add_commands(commands: argparse._SubParsersAction) -> None:
    texts = commands.add_parser("texts", help="open attachments from filed texts", exit_on_error=False)
    pictures = texts.add_subparsers(required=True).add_parser(
        "pictures", help="list the pictures in a filed text with JPEG paths", exit_on_error=False
    )
    pictures.add_argument("text_file", type=Path, help="absolute or hub-relative path to the filed text")
    pictures.set_defaults(run_command=_texts_pictures)

    people = commands.add_parser("people", help="review and apply person offers from capture", exit_on_error=False)
    commands = people.add_subparsers(required=True)
    passed = commands.add_parser("pass", help="offer people named in filed source pages", exit_on_error=False)
    passed.add_argument("--settings", type=Path, default=argparse.SUPPRESS)
    passed.add_argument("--dry-run", action="store_true", help="preview offers without writing to the hub")
    passed.add_argument("--report", type=Path, help="write the review rows as JSONL outside the hub and its state")
    passed.add_argument(
        "--family", action="append", choices=FAMILIES, help="limit the pass to this family (repeatable)"
    )
    passed.add_argument("--quiet", action="store_true", help="print only problems and dry-run previews")
    passed.set_defaults(run_command=_people_pass)


def main(argv: list[str] | None = None) -> int:
    return core_main(argv, add_commands=_add_commands)
