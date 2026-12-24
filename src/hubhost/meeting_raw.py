"""Raw meeting durability: fail closed on scans and commit failures."""

from __future__ import annotations

import hashlib
import json
import sys
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import yaml

from hubhost.hub_thread import Version, Writer
from hubhost.meeting_text import safe_commit_title
from hubhost.vault_commit import REFUSED, held, vault_git, write_file


def sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


@dataclass(frozen=True)
class RawLayout:
    raw: str
    state: str
    commit_type: str
    hash_text: Callable[[str], str] = sha


class Transient(Exception):
    """A failed write leaves the meeting due for retry."""


class QuarantineWriteError(Transient):
    """A refused capture could not be saved outside the vault."""


def synthesis_source_hash(note_text: str | None, tr_text: str | None) -> str | None:
    """Fingerprint source content, titles and identities, excluding cosmetic enrichment.

    Return None when a present page lacks a content stamp.
    """
    sources = []
    for text in (note_text, tr_text):
        if text is None:
            sources.append(None)
            continue
        fm = yaml.safe_load(text.split("\n---\n", 1)[0].removeprefix("---\n"))
        if not isinstance(fm, dict) or not fm.get("content_sha"):
            return None
        attendees = []
        for attendee in fm.get("attendees") or []:
            if isinstance(attendee, dict):
                attendees.append(
                    (
                        str(attendee.get("label") or ""),
                        str(attendee.get("slug") or ""),
                        attendee.get("tier") == "exact",
                    )
                )
            else:
                attendees.append((str(attendee), "", False))
        sources.append((fm["content_sha"], fm.get("title"), sorted(attendees)))
    return sha(json.dumps(sources, sort_keys=True))


def _state_object(text: str) -> dict:
    loaded = json.loads(text)
    if not isinstance(loaded, dict):
        raise ValueError("state root is not an object")  # retain the state recovery contract
    return loaded


def load_state(vault: Path, layout: RawLayout, *, bin_dir: str | None = None) -> dict:
    path = vault / layout.state
    st: dict = {}
    if path.exists():
        try:
            st = _state_object(path.read_text())
        except (json.JSONDecodeError, ValueError) as exc:
            result = vault_git(vault, "show", f"HEAD:{layout.state}", bin_dir=bin_dir)
            if result.returncode == 0:
                try:
                    st = _state_object(result.stdout)
                    lane = layout.commit_type.removesuffix("-raw")
                    print(
                        f"{lane}-fetch: recovered corrupt state from HEAD ({exc})",
                        file=sys.stderr,
                    )
                except (json.JSONDecodeError, ValueError):
                    st = {}
    st.setdefault("cursor", None)
    st.setdefault("meetings", {})
    st.setdefault("quarantined", {})
    return st


def prepare_worktree(vault: Path, publish_lock: Path, layout: RawLayout, *, bin_dir: str | None) -> None:
    """Restore our own paths from the index. Another writer's staged paths are left alone:
    every commit names its paths, so they are never swept in."""
    with held(publish_lock):
        vault_git(vault, "checkout", "--", layout.raw, layout.state, bin_dir=bin_dir)
    dirty = vault_git(vault, "status", "--porcelain", "--", layout.raw, layout.state, bin_dir=bin_dir).stdout.strip()
    if dirty:
        raise SystemExit(
            f"vault dirty under our paths after heal:\n{dirty}\n— resolve manually (untracked/foreign content)"
        )


class MeetingWriter:
    def __init__(
        self,
        vault: Path,
        state: dict,
        quarantine_dir: Path,
        layout: RawLayout,
        writer: Writer,
        *,
        dry_run: bool = False,
        preview: bool = True,
        on_capture: Callable[[Path], None] | None = None,
    ) -> None:
        self.layout = layout
        self.vault = vault
        self.state = state
        self.quarantine_dir = quarantine_dir
        self.writer = writer
        self.dry_run = dry_run
        self.preview = preview
        self.on_capture = on_capture
        self.quarantined_n = 0
        self.state_dirty = False

    def _version(self, message: str, changed: list[tuple[Path, str]]) -> Version:
        state = (json.dumps(self.state, indent=1, sort_keys=True) + "\n").encode()
        files = tuple((str(path.relative_to(self.vault)), text.encode()) for path, text in changed)
        return Version(((self.layout.state, state), *files), (), message)

    def _record(self, mid: str, meta: dict, rel_stem: str, note_text: str | None, tr_text: str | None) -> None:
        self.state["meetings"][mid] = {
            "api_id": meta.get("api_id") or mid,
            "path": rel_stem,
            "updated": meta["updated"],
            "note_hash": self.layout.hash_text(note_text) if note_text is not None else None,
            "transcript_hash": self.layout.hash_text(tr_text) if tr_text is not None else None,
            "private_hash": None,
        }
        if "identity_hash" in meta:
            self.state["meetings"][mid]["identity_hash"] = meta["identity_hash"]
        source_hash = synthesis_source_hash(note_text, tr_text)
        if source_hash:
            self.state["meetings"][mid]["source_hash"] = source_hash
        self.state_dirty = True

    def _unrecord(self, mid: str, prior: dict | None, prior_dirty: bool) -> None:
        """Rollback must undo the in-memory hashes as well as the files."""
        if prior is None:
            self.state["meetings"].pop(mid, None)
        else:
            self.state["meetings"][mid] = prior
        self.state_dirty = prior_dirty

    def _quarantine(self, mid: str, rel_stem: str, changed: list[tuple[Path, str]], reason: str) -> None:
        try:
            qdir = self.quarantine_dir / mid
            qdir.mkdir(parents=True, exist_ok=True)
            qdir.chmod(0o700)
            for p, text in changed:
                write_file(qdir / p.name, text.encode())
        except OSError as exc:
            raise QuarantineWriteError("could not write quarantine") from exc
        self.state["quarantined"][mid] = {
            "reason": reason.splitlines()[0][:160] if reason else "blocked",
            "path": rel_stem,
            "at": datetime.now(UTC).isoformat(),
        }
        try:
            done = self.writer(self.vault, self._version(f"{self.layout.commit_type}: quarantine {mid[:8]}", []))
        except OSError:
            del self.state["quarantined"][mid]
            raise
        if not done.ok:
            del self.state["quarantined"][mid]
            raise Transient(f"quarantine commit blocked ({mid[:8]})")
        self.quarantined_n += 1
        self.state_dirty = False

    def _targets(self, mid: str, rel_stem: str, note_text: str | None, tr_text: str | None) -> list[tuple[Path, str]]:
        raw_dir = self.vault / self.layout.raw
        targets: list[tuple[Path, str]] = []
        if note_text is not None:
            if len(note_text.encode()) == 0:
                raise Transient(f"0-byte note refused ({mid[:8]})")
            targets.append((raw_dir / f"{rel_stem}.md", note_text))
        if tr_text is not None:
            if len(tr_text.encode()) == 0:
                raise Transient(f"0-byte transcript refused ({mid[:8]})")
            targets.append((raw_dir / f"{rel_stem}-transcript.md", tr_text))
        return targets

    def apply(self, mid: str, meta: dict, rel_stem: str, note_text: str | None, tr_text: str | None) -> None:
        targets = self._targets(mid, rel_stem, note_text, tr_text)
        if not targets:
            return

        is_replace = any(p.exists() for p, _ in targets)
        changed = [(p, t) for p, t in targets if not p.exists() or p.read_text(errors="replace") != t]
        if not changed:
            self._record(mid, meta, rel_stem, note_text, tr_text)
            return
        if self.dry_run and self.preview:
            verb = "replace" if is_replace else "add"
            print(f"  DRY-RUN {verb}: {rel_stem} ({', '.join(p.name for p, _ in changed)})")

        prior_record = self.state["meetings"].get(mid)
        prior_dirty = self.state_dirty
        self._record(mid, meta, rel_stem, note_text, tr_text)
        verb = "update" if is_replace else "add"
        message = f"{self.layout.commit_type}: {verb} {safe_commit_title(meta.get('title') or '')} ({mid[:8]})"
        try:
            done = self.writer(self.vault, self._version(message, changed))
        except OSError:
            self._unrecord(mid, prior_record, prior_dirty)
            raise
        if done.ok:
            self.state_dirty = False
            if self.on_capture is not None and not self.dry_run:
                self.on_capture(self.vault / self.layout.raw / f"{rel_stem}.md")
            return

        # The shared writer restores the files. Restore memory before retrying or quarantining.
        self._unrecord(mid, prior_record, prior_dirty)
        if done.reason == REFUSED:
            self._quarantine(mid, rel_stem, changed, done.said)
            return
        raise Transient(done.said)

    def commit_state_if_dirty(self, cursor_changed: bool) -> None:
        if not (self.state_dirty or cursor_changed):
            return
        done = self.writer(self.vault, self._version(f"{self.layout.commit_type}: advance sync cursor", []))
        if not done.ok:
            raise Transient(done.said)
        self.state_dirty = False
