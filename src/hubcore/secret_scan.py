"""Scan captured files with the vault's Gitleaks rules before Git sees them."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

GITLEAKS_CONFIG = ".gitleaks.toml"
_LEAK_EXIT = 42


@dataclass(frozen=True)
class _Finding:
    path: str
    rule: str


def _scan(target: str, config: Path, cwd: Path, bin_dir: str | None) -> list[_Finding]:
    """Fail closed on an unavailable scanner or an unreadable report."""
    command = [
        os.path.join(bin_dir, "gitleaks") if bin_dir is not None else "gitleaks",
        "dir",
        "--no-banner",
        "--redact",
        # A captured message must not be able to excuse itself from the scan.
        "--ignore-gitleaks-allow",
        "--exit-code",
        str(_LEAK_EXIT),
        "--report-format",
        "json",
        "--report-path",
        "-",
    ]
    if config.is_file():
        command += ["--config", str(config.resolve())]
    try:
        done = subprocess.run([*command, "--", target], cwd=cwd, capture_output=True, text=True, check=False)
    except OSError as error:
        raise OSError(f"gitleaks could not run: {error.strerror or type(error).__name__}") from error
    if done.returncode not in (0, _LEAK_EXIT):
        raise OSError(f"gitleaks scan failed (exit {done.returncode})")
    try:
        findings = [_Finding(row["File"], row["RuleID"]) for row in json.loads(done.stdout)]
    except (ValueError, KeyError, TypeError) as error:
        raise OSError("gitleaks gave no readable report") from error
    if bool(findings) != (done.returncode == _LEAK_EXIT):
        raise OSError("gitleaks gave an inconsistent report")
    return findings


def path_rules(root: Path, relatives: Sequence[str], config: Path, bin_dir: str | None) -> set[str]:
    rules: set[str] = set()
    for relative in relatives:
        path = root / relative
        # Gitleaks skips missing paths and symlinks with a successful exit.
        if path.is_symlink() or not path.is_file() or not os.access(path, os.R_OK):
            raise OSError(f"gitleaks needs a readable file: {relative}")
        rules.update(finding.rule for finding in _scan(relative, config, root, bin_dir))
    return rules


ScanInput = str | tuple[str, bytes | Path]


def secret_findings(inputs: Sequence[ScanInput], config: Path, *, bin_dir: str | None) -> set[int]:
    """Return the positions gitleaks flags. Named files retain their paths for path-based rules."""
    with tempfile.TemporaryDirectory(prefix="vault-scan-") as scratch:
        root = Path(scratch).resolve()
        positions: dict[str, int] = {}
        for at, item in enumerate(inputs):
            relative, data = (f"{at}.md", item.encode()) if isinstance(item, str) else item
            path = (root / relative).resolve()
            if not path.is_relative_to(root) or path.exists():
                raise ValueError("invalid path for the secret scan")
            positions[path.relative_to(root).as_posix()] = at
            path.parent.mkdir(parents=True, exist_ok=True)
            if isinstance(data, Path):
                shutil.copyfile(data, path)
            else:
                path.write_bytes(data)
        try:
            return {positions[Path(finding.path).as_posix()] for finding in _scan(".", config, root, bin_dir)}
        except KeyError as error:
            raise ValueError("unexpected secret scan result") from error
