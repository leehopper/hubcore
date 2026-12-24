from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_the_sample_hub_runs_and_shows_what_the_front_page_says() -> None:
    command = [sys.executable, "-S", str(ROOT / "examples/sample-hub/run.py")]
    result = subprocess.run(command, capture_output=True, text=True, check=True)
    front_page = (ROOT / "README.md").read_text(encoding="utf-8")
    shown = front_page.split("```text\n", 1)[1].split("```", 1)[0]
    for line in shown.splitlines():
        assert line == "  ..." or line in result.stdout

    assert "silent: nothing is wrong" in result.stdout
