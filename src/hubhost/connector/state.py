"""Private files, atomic publication, and locks for connector state."""

from __future__ import annotations

import fcntl
import json
import os
import stat
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any


def connector_off(directory: Path) -> bool:
    path = directory / "OFF"
    return path.exists() or path.is_symlink()


def private_directory(path: Path) -> None:
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    mode = path.lstat().st_mode
    if not stat.S_ISDIR(mode) or mode & 0o077:
        raise PermissionError("Connector state directory must be private (0700)")


def private_file(path: Path) -> None:
    mode = path.lstat().st_mode
    if not stat.S_ISREG(mode) or mode & 0o077:
        raise PermissionError("Connector state file must be private (0600)")


@contextmanager
def file_lock(path: Path, *, blocking: bool = True) -> Iterator[None]:
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "a") as lock:
        private_file(path)
        fcntl.flock(lock, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        yield


def write_private_json(path: Path, value: Any, *, prefix: str = "connector", replace: bool = True) -> None:
    write_private_text(path, json.dumps(value, separators=(",", ":"), allow_nan=False), prefix=prefix, replace=replace)


def write_private_text(path: Path, value: str, *, prefix: str = "connector", replace: bool = True) -> None:
    temporary_dir = path.parent / ".cache"
    private_directory(temporary_dir)
    fd, temporary = tempfile.mkstemp(dir=temporary_dir, prefix=f".{prefix}-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(value)
            stream.flush()
            os.fsync(stream.fileno())
        if replace:
            Path(temporary).replace(path)
        else:
            os.link(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)
