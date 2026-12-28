from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
from test_openlist import call as hub_call
from test_openlist import capture, configure, file_source, ledger_path

from hubcore.settings import Settings, SettingsError, load

WEEK = "2026-01-05"
NOW = "2026-01-12T09:00Z"
ANSWERS = """import json, re, sys
from pathlib import Path
prompt = sys.stdin.read()
here = Path(__file__).parent
with (here / "misses.jsonl").open("a") as log:
    log.write(json.dumps(prompt) + "\\n")
answers = json.loads((here / "misses.json").read_text())
if "===== THE WHOLE LIST =====" in prompt:
    found = [json.loads(line) for line in prompt.split("ASKS =====\\n")[1].split("\\n\\n=====")[0].splitlines()]
    lines = answers["lines"]
    print(json.dumps({"matches": [{"n": row["n"], "line": lines.get(row["quote"], ""), "why": ""} for row in found]}))
else:
    print(json.dumps({"found": [row for row in answers["found"] if row["conversation"] in prompt]}))
"""


def judged(path: Path, found: list[dict[str, str]], lines: dict[str, str] | None = None) -> None:
    (path.parent / "misses.json").write_text(json.dumps({"found": found, "lines": lines or {}}), encoding="utf-8")


def setup(path: Path, command: str = ANSWERS) -> None:
    configure(path, options='families = ["texts", "chat", "mail"]\n')
    script = path.parent / "misses.py"
    script.write_text(command, encoding="utf-8")
    with path.open("a", encoding="utf-8") as stream:
        stream.write(
            f"[open.misses]\ncommand = {json.dumps([sys.executable, str(script)])}\nmodel_family = 'judge'\n"
            "[mail]\nown_addresses = ['owner@example.com']\n"
        )


def listed(path: Path, capsys: pytest.CaptureFixture[str], statement: str) -> str:
    capsys.readouterr()
    add = ("add", "--now", "2026-01-09T09:00Z", "--kind", "owes", "--statement", statement)
    assert hub_call(path, "open", *add) == 0
    return json.loads(capsys.readouterr().out)["added"]


def row(conversation: str, quote: str, **fields: str) -> dict[str, str]:
    return {
        "conversation": conversation,
        "kind": "promise",
        "what": f"Owner: {quote}",
        "quote": quote,
        "if_forgotten": "x",
        **fields,
    }


def count(path: Path, capsys: pytest.CaptureFixture[str], *args: str) -> dict:
    capsys.readouterr()
    assert hub_call(path, "open", "misses", "--now", NOW, "--stats", *args) == 0, capsys.readouterr().out
    return json.loads(capsys.readouterr().out)


def test_the_week_counts_what_the_owner_sent_and_no_line_carries(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    setup(settings_path)
    carried = listed(settings_path, capsys, "Send Jamie the form.")
    capture(
        hub,
        "jamie",
        "2026-01-06T20:00:00+00:00",
        "10:00 Owner Name: I will send the form\n10:05 Jamie: I will bring cake\n"
        "11:00 Owner Name: Back at noon\n11:05 Owner Name: Nice hat?",
    )
    chat = "**Owner Name (U123) — 2026-01-07T10:00:00+00:00**\n\nCan you book the room?\n"
    file_source(hub, "sources/chat/team.md", "slack:team", "chat", "2026-01-07T11:00:00+00:00", chat.encode())
    mail = (
        "# The seed list\n\n**Owner <owner@example.com>** — 2026-01-08T10:00:00+00:00\n\nI will bring the seeds\n"
        "\n---\n\n"
        "**Jamie <jamie@example.com>** — 2026-01-08T11:00:00+00:00\n\nI will send a receipt\n"
        "\n---\n\n**Owner <owner@example.com> (sender not confirmed)** — 2026-01-08T11:10:00+00:00\n\nI will wire it\n"
        "\n---\n\n**Owner <owner@example.com> — x <evil@example.org>** — 2026-01-08T11:20:00+00:00\n\nI will sign\n"
    )
    file_source(hub, "sources/mail/a.md", "gmail:a", "mail", "2026-01-08T12:00:00+00:00", mail.encode())
    judged(
        settings_path,
        [
            row("texts/texts:jamie", "I will send the form"),
            row("texts/texts:jamie", "I will bring cake"),
            row("texts/texts:jamie", "Back at noon", by="2026-01-06"),
            row("texts/texts:jamie", "Nice hat?", kind="ask", if_forgotten=""),
            row("slack:team", "Can you book the room?", kind="ask"),
            row("gmail:a", "I will bring the seeds", settled="Ready, thanks"),
            row("gmail:a", "I will send a receipt"),
            row("gmail:a", "I will wire it"),
            row("gmail:a", "I will sign"),
        ],
        {"I will send the form": carried},
    )
    before = ledger_path(hub).read_bytes()
    result = count(settings_path, capsys)
    assert result["line"] == (
        "Agent Name, week of 2026-01-05: the open list missed 1 of 2 promises and asks in 5 sent messages"
        " (promises 0, asks 1); 4 more could not be used"
    )
    assert [(r["quote"], r["line"]) for r in result["found"]] == [
        ("I will send the form", carried),
        ("Can you book the room?", ""),
    ]
    assert [r["quote"] for r in result["left_out"]] == ["Back at noon", "Nice hat?", "I will bring the seeds"]
    assert result["unusable"] == 4, "what anyone else promised, or an unproven sender, is never the owner's"
    assert json.loads((hub.state / "misses" / f"{WEEK}.json").read_text()) == result
    assert ledger_path(hub).read_bytes() == before


@pytest.mark.parametrize(
    ("command", "said"),
    [
        ("raise SystemExit('usage limit')", "1 of 1 reads failed (usage limit)"),
        (ANSWERS.replace('{"matches"', '{"other"'), "the list could not be matched (bad_reply)"),
        (ANSWERS.replace('lines.get(row["quote"], "")', '"no-such-line"'), "the list could not be matched (bad_reply)"),
        (ANSWERS.replace('lines.get(row["quote"], "")', '["a"]'), "the list could not be matched (bad_reply)"),
    ],
)
def test_a_failed_read_or_match_gives_no_number(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str], command: str, said: str
) -> None:
    setup(settings_path, command)
    listed(settings_path, capsys, "Send Jamie the form.")
    capture(hub, "jamie", "2026-01-06T20:00:00+00:00", "10:00 Owner Name: I will send the form")
    judged(settings_path, [row("texts/texts:jamie", "I will send the form")])
    assert hub_call(settings_path, "open", "misses", "--now", NOW) == 2
    assert said in capsys.readouterr().out
    assert not (hub.state / "misses").exists()


def test_an_empty_list_or_an_unfinished_week_is_refused(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    setup(settings_path)
    assert hub_call(settings_path, "open", "misses", "--now", NOW) == 2
    assert "the open list is empty" in capsys.readouterr().out
    assert hub_call(settings_path, "open", "misses", "--now", NOW, "--week", "2026-01-12") == 2
    assert "a week that has ended" in capsys.readouterr().out


def test_a_long_conversation_is_split_between_days_so_a_later_answer_stays_in_view(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    setup(settings_path)
    listed(settings_path, capsys, "Send Jamie the form.")
    long = "x" * 11_000
    for day in ("06", "07"):
        lines = f"10:00 Owner Name: Can you call on {day}?\n10:01 Jamie: {long}\n10:02 Jamie: Answered {day}"
        capture(hub, "jamie", f"2026-01-{day}T20:00:00+00:00", lines)
    judged(settings_path, [])
    count(settings_path, capsys)
    prompts = [json.loads(line) for line in (settings_path.parent / "misses.jsonl").read_text().splitlines()]
    assert len(prompts) == 2
    for prompt, day in zip(sorted(prompts, key=lambda text: "call on 07" in text), ("06", "07"), strict=True):
        messages = prompt.split("===== MESSAGES =====")[1]
        assert f"Can you call on {day}?" in messages and f"Answered {day}" in messages


def test_one_lost_reply_is_asked_for_again(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    flaky = "import pathlib, sys\nmark = pathlib.Path(__file__).with_name('tried')\n"
    setup(settings_path, f"{flaky}if not mark.exists():\n    mark.touch()\n    sys.exit(1)\n{ANSWERS}")
    listed(settings_path, capsys, "Send Jamie the form.")
    capture(hub, "jamie", "2026-01-06T20:00:00+00:00", "10:00 Owner Name: I will call the choir")
    judged(settings_path, [row("texts/texts:jamie", "I will call the choir")])
    assert count(settings_path, capsys, "--dry-run")["missed"] == 1
    assert not (hub.state / "misses").exists()


def test_the_judge_is_never_from_the_family_that_wrote_the_list(settings_path: Path) -> None:
    setup(settings_path)
    settings_path.write_text(settings_path.read_text().replace("model_family = 'judge'", "model_family = 'reader'"))
    with pytest.raises(SettingsError, match=r"open\.misses\.model_family"):
        load(settings_path)


def test_the_match_sees_what_came_after_the_promise_even_past_the_week(
    hub: Settings, settings_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    setup(settings_path)
    listed(settings_path, capsys, "Send Jamie the map.")
    capture(hub, "jamie", "2026-01-06T09:00:00+00:00", "08:00 Jamie: Morning", day="2026-01-06")
    said = "10:00 Owner Name: I will send the form and the map\n15:00 Owner Name: Map is half drawn"
    capture(hub, "jamie", "2026-01-07T20:00:00+00:00", said)
    capture(hub, "jamie", "2026-01-12T08:00:00+00:00", "07:00 Owner Name: Here is the form")
    capture(hub, "robin", "2026-01-07T20:00:00+00:00", "10:00 Owner Name: Lunch was good")
    judged(settings_path, [row("texts/texts:jamie", "I will send the form and the map")])
    assert count(settings_path, capsys)["sent_messages"] == 3, "a later message is shown and not counted"
    prompt = json.loads((settings_path.parent / "misses.jsonl").read_text().splitlines()[-1])
    later = prompt.split("===== WHAT CAME LATER =====")[1].split("===== THE WHOLE LIST =====")[0]
    assert "Map is half drawn" in later and "Here is the form" in later
    assert "Morning" not in later and "Lunch" not in later
