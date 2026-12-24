"""Read committed hub files in batches without touching the vault index."""

from __future__ import annotations

import subprocess
from pathlib import Path


def read_git(vault: Path, *args: str, stdin: bytes = b"") -> bytes:
    command = ["git", "-C", str(vault), *args]
    try:
        result = subprocess.run(command, input=stdin, capture_output=True, check=False, timeout=300)
    except subprocess.TimeoutExpired as error:
        raise OSError(f"git {args[0]} ran out of time") from error
    if result.returncode:
        raise OSError(" ".join(result.stderr.decode(errors="replace").split())[-200:] or "git failed")
    return result.stdout


def read_blobs(vault: Path, names: list[str]) -> list[bytes]:
    """The content git holds under each name, empty for a name it does not know."""
    out = read_git(vault, "cat-file", "--batch", stdin="".join(name + "\n" for name in names).encode())
    found: list[bytes] = []
    at = 0
    for _ in names:
        line_end = out.index(b"\n", at)
        fields = out[at:line_end].split()
        at = line_end + 1
        if fields[-1] == b"missing":
            found.append(b"")
            continue
        size = int(fields[-1])
        found.append(out[at : at + size])
        at += size + 1
    return found


def dirty_paths(vault: Path, *trees: str) -> set[str]:
    """Files whose working bytes are not the committed source."""
    status = read_git(vault, "status", "--porcelain=v1", "-z", "--no-renames", "--untracked-files=all", "--", *trees)
    return {row[3:].decode() for row in status.split(b"\0") if row}
