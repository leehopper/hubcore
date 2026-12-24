"""Safe raw meeting filenames and commit titles."""

from __future__ import annotations

import re

FILENAME_BYTE_BUDGET = 200
RESERVED_SUFFIX = "-transcript"
_SANITIZE_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f\x7f\u2028\u2029]')


def sanitize_title(title: str) -> str:
    """Fit the title within the filename byte budget and reserve the transcript suffix."""
    out = _SANITIZE_RE.sub("_", title.strip())
    enc = out.encode("utf-8")
    if len(enc) > FILENAME_BYTE_BUDGET:
        out = enc[:FILENAME_BYTE_BUDGET].decode("utf-8", "ignore")
    out = out.strip()
    if out.endswith(RESERVED_SUFFIX):
        out += "_"
    return out


def safe_commit_title(title: str, limit: int = 60) -> str:
    """Commit-subject-safe title: control/line-sep chars stripped (a hook
    can read structure from the message, so content must not add any), whitespace collapsed, length-capped."""
    t = re.sub(r"[\x00-\x1f\x7f\u2028\u2029]", " ", title)
    t = re.sub(r"\s+", " ", t).strip()
    return t[:limit].strip() or "(untitled)"
