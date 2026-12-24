"""Own metadata-only audit JSONL, with private mode and thirty-day retention."""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path

from hubhost.connector.state import file_lock, private_file, write_private_text


@dataclass(frozen=True)
class AuditEvent:
    time: float
    tool: str
    status: str
    bytes: int
    duration: float
    path: str | None = None
    run_id: str | None = None


class AuditLog:
    def __init__(self, path: Path, clock: Callable[[], float] = time.time, *, file_prefix: str = "connector") -> None:
        self.path = path
        self.clock = clock
        self.available = True
        self.file_prefix = file_prefix

    def record(self, event: AuditEvent) -> None:
        try:
            self.append(event)
        except Exception:
            self.available = False
            raise
        self.available = True

    def append(self, event: AuditEvent) -> None:
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with file_lock(self.path.with_suffix(".lock")):
            try:
                private_file(self.path)
            except FileNotFoundError:
                rows = []
            else:
                rows = self.path.read_text(encoding="utf-8").splitlines()
            events = [AuditEvent(**json.loads(line)) for line in rows]
            cutoff = self.clock() - 30 * 86400
            kept = [row for row in events if row.time >= cutoff]
            kept.append(event)
            text = "".join(json.dumps(asdict(row), separators=(",", ":")) + "\n" for row in kept)
            write_private_text(self.path, text, prefix=self.file_prefix)
