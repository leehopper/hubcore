from __future__ import annotations

import ast
import re
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src"


def modules(package: str) -> list[Path]:
    return sorted((SRC / package).rglob("*.py"))


def test_the_core_never_imports_the_host_package() -> None:
    for path in modules("hubcore"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            names = (
                [alias.name for alias in node.names]
                if isinstance(node, ast.Import)
                else [node.module or ""]
                if isinstance(node, ast.ImportFrom)
                else []
            )
            assert not any(name.split(".")[0] == "hubhost" for name in names), path


def test_the_host_package_holds_no_home_path_or_instance_runtime() -> None:
    # A person's paths and their agent's runtime come from the settings file, never from code.
    # Match absolute home directories at the start of a path, including paths in shell commands.
    instance = re.compile(r"(?<![\w/])/(?:Users|home)/|~/|\.hermes|hermes-agent", re.IGNORECASE)
    for path in modules("hubhost"):
        assert not instance.search(path.read_text(encoding="utf-8")), path
