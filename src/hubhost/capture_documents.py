"""Shared extraction headers, kept originals and document capture results."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from pathlib import Path

import yaml

from hubhost.extractor import ExtractResult
from hubhost.vault_commit import commit_files, vault_git

UPLOADS = {
    "application/pdf": "pdf",
    "text/html": "html",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": "docx",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation": "pptx",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": "xlsx",
}


@dataclass(frozen=True)
class Captured:
    original: bytes | Path
    ext: str
    text: str
    extractor: str

    @property
    def sha(self) -> str:
        if isinstance(self.original, Path):
            with self.original.open("rb") as stream:
                return hashlib.file_digest(stream, "sha256").hexdigest()
        return hashlib.sha256(self.original).hexdigest()


def extracted(original: bytes | Path, ext: str, result: ExtractResult) -> Captured:
    if result.ok:
        return Captured(original, ext, result.text, result.extractor)
    text = result.text or f"Text extraction unavailable ({result.reason})."
    return Captured(original, ext, text, "unavailable")


def render_extract(fields: dict, body: str) -> str:
    front = yaml.safe_dump(fields, sort_keys=False, allow_unicode=True, default_flow_style=False, width=4096)
    return f"---\n{front}---\n\n{body.rstrip()}\n"


def ensure_ignored(vault: Path, publish_lock: Path, *, bin_dir: str | None, originals: str = "originals") -> str:
    """Make the vault ignore kept originals, committing `.gitignore` once. Empty, or what went wrong."""
    if vault_git(vault, "check-ignore", "-q", "--", f"{originals}/probe", bin_dir=bin_dir).returncode == 0:
        return ""
    ignore = vault / ".gitignore"
    text = ignore.read_text(encoding="utf-8") if ignore.exists() else ""
    pattern = "originals/" if Path(originals).parts[0] == "originals" else "/" + re.escape(originals) + "/"
    text += ("" if not text or text.endswith("\n") else "\n") + pattern + "\n"
    return commit_files(
        vault,
        [(".gitignore", text.encode())],
        "hub: ignore kept originals",
        publish_lock,
        bin_dir=bin_dir,
    ).said
