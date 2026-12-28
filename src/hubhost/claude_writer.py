"""`hub-claude`: one librarian call through the `claude` CLI, prompt on stdin and reply on stdout.

Fails closed: a CLI error, a limit or an empty reply exits nonzero with one line on stderr, so the
core leaves the source due. The prompt's stable instruction, whose length the core names in the
environment, goes in the system prompt so the CLI caches it across calls; without one the prompt is
sent whole. A reply schema the core names there goes to the CLI, which has the model correct a reply
that does not fit it.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from collections.abc import Sequence
from pathlib import Path

from hubcore.librarian import SCHEMA_ENV, STABLE_ENV
from hubhost.process import run_process

SOUL = (
    "You are a careful librarian. Follow the instructions in each message exactly and reply in the format it asks for."
)


def split_prompt(prompt: str, stable: str) -> tuple[str, str]:
    """The prompt as (stable part, source part) at the core's boundary, or ("", prompt) without one.

    The stable part is the first `stable` characters; the source part follows the blank line after it.
    """
    count = int(stable) if stable.isdecimal() else 0
    if count and prompt.startswith("\n\n", count):
        return prompt[:count], prompt[count + 2 :]
    return "", prompt


def build_command(claude: str, model: str, effort: str, addendum: str, stable: str, schema: str = "") -> list[str]:
    system = f"{SOUL}\n\n{stable}" if stable else SOUL
    command = [
        claude, "-p", "--model", model, "--effort", effort, "--tools", "",
        "--strict-mcp-config", "--setting-sources", "", "--no-session-persistence",
        "--system-prompt", system, "--output-format", "json",
    ]  # fmt: skip
    if addendum:
        command += ["--append-system-prompt", addendum]
    return [*command, "--json-schema", schema] if schema else command


def one_line(text: str) -> str:
    return " ".join(text.split())[-300:]


def call(command: Sequence[str], stdin: str, timeout: float) -> tuple[str, dict, str]:
    """Run the CLI. Returns the reply text, its usage record and the failure line, if any."""
    # The CLI reads an @path in the prompt as an attachment; a source's text must stay text.
    env = {**os.environ, "CLAUDE_CODE_DISABLE_ATTACHMENTS": "1"}
    # An empty folder, so the CLI picks up no project files.
    with tempfile.TemporaryDirectory(prefix="hub-claude-") as scratch:
        result = run_process(command, Path(scratch), stdin, env, timeout)
    if result.timed_out:
        return "", {}, f"timed out after {timeout:g} seconds"
    try:
        value = json.loads(result.stdout)
    except ValueError:
        return "", {}, f"exit {result.exit_code}: {one_line(result.stderr or result.stdout)}"
    usage = value.get("usage") or {}
    # The model never met the schema, which is a bad reply and not a failed command: the core counts it
    # against the source, so one source cannot fail every pass unseen.
    if value.get("subtype") == "error_max_structured_output_retries":
        return "no reply in the shape asked for", usage, ""
    if result.exit_code or value.get("is_error"):
        return "", usage, f"exit {result.exit_code}: {one_line(str(value.get('result') or result.stderr))}"
    shaped = value.get("structured_output")
    reply = json.dumps(shaped, ensure_ascii=False) if shaped is not None else str(value.get("result") or "")
    return reply, usage, "" if reply.strip() else "empty reply"


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="hub-claude", description="One librarian call through the claude CLI.")
    parser.add_argument("--model", default="claude-sonnet-5-5")
    parser.add_argument("--effort", default="high")
    parser.add_argument("--addendum", type=Path, help="a file of extra rules appended to the system prompt")
    parser.add_argument("--timeout", type=float, default=900)
    parser.add_argument("--usage-log", type=Path, help="append each call's usage as one JSON line")
    parser.add_argument("--claude-bin", default="claude")
    args = parser.parse_args(argv)
    prompt = sys.stdin.read()
    if not prompt.strip():
        print("hub-claude: empty prompt", file=sys.stderr)
        return 2
    try:
        addendum = args.addendum.read_text(encoding="utf-8").strip() if args.addendum else ""
        stable, stdin = split_prompt(prompt, os.environ.get(STABLE_ENV, ""))
        schema = os.environ.get(SCHEMA_ENV, "")
        command = build_command(args.claude_bin, args.model, args.effort, addendum, stable, schema)
        reply, usage, failure = call(command, stdin, args.timeout)
        if args.usage_log and usage:
            args.usage_log.parent.mkdir(parents=True, exist_ok=True)
            with args.usage_log.open("a", encoding="utf-8") as log:
                log.write(json.dumps({"split": bool(stable), **usage}) + "\n")
    except OSError as error:
        print(f"hub-claude: {one_line(str(error))}", file=sys.stderr)
        return 1
    if failure:
        print(f"hub-claude: {failure}", file=sys.stderr)
        return 1
    sys.stdout.write(reply)
    return 0
