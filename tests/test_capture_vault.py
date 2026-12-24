from __future__ import annotations

import subprocess
import threading
from pathlib import Path

import pytest

from hubcore.scope import Key, settle
from hubcore.settings import Settings
from hubhost import vault_lock
from hubhost.hub_thread import Version, core_settles, held_messages, locked_writer, read_header
from hubhost.vault_commit import BUSY, BUSY_LINE, FAILED, REFUSED, Committed, commit, commit_held, held, secret_findings


def git(vault: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(vault), *args], capture_output=True, text=True, check=True).stdout.strip()


def test_capture_waits_for_publish_and_leaves_other_staged_files(hub: Settings) -> None:
    vault, lock = hub.root, hub.state / "publish.lock"
    (vault / "publishing.md").write_text("publication in flight\n")
    (vault / "other.md").write_text("staged independently\n")
    (vault / "capture.md").write_text("captured\n")
    attempted = threading.Event()
    results: list[Committed] = []

    def capture() -> None:
        attempted.set()
        results.append(commit(vault, ["capture.md"], "capture", lock, bin_dir=None))

    with held(lock):
        git(vault, "add", "publishing.md", "other.md")
        worker = threading.Thread(target=capture, daemon=True)
        worker.start()
        assert attempted.wait(5)
        worker.join(0.2)
        assert worker.is_alive()
        git(vault, "commit", "-qm", "publish", "--", "publishing.md")
    worker.join(5)
    assert results == [Committed()]
    assert git(vault, "log", "-1", "--name-only", "--format=") == "capture.md"
    assert git(vault, "diff", "--cached", "--name-only") == "other.md"


def test_locked_index_is_retryable_and_reports_no_path(hub: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    vault = hub.root
    (vault / "capture.md").write_text("captured\n")
    index_lock = vault / ".git" / "index.lock"
    index_lock.touch()
    monkeypatch.setattr(vault_lock, "LOCK_SLEEP_SECONDS", 0.001)
    result = commit(vault, ["capture.md"], "capture", hub.state / "publish.lock", bin_dir=None)
    assert (result.reason, result.said) == (BUSY, BUSY_LINE)
    index_lock.unlink()
    assert commit(vault, ["capture.md"], "capture", hub.state / "publish.lock", bin_dir=None).ok


def test_a_failed_cleanup_is_named_in_the_reason(hub: Settings) -> None:
    vault = hub.root
    (vault / "capture.md").write_text("captured\n")
    hook = vault / ".git/hooks/pre-commit"
    # The hook leaves the index unreadable, so the commit and then the unstaging both fail.
    hook.write_text('#!/bin/sh\nprintf broken > "$(git rev-parse --git-dir)/index"\nexit 1\n')
    hook.chmod(0o755)
    result = commit(vault, ["capture.md"], "capture", hub.state / "publish.lock", bin_dir=None)
    assert result.reason == FAILED
    assert result.said.startswith("files still staged; ")


def test_secret_scan_withholds_content_without_storing_a_git_blob(hub: Settings) -> None:
    vault = hub.root
    sample = b"ghp_" + b"A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
    (vault / "artifact.txt").write_bytes(b"\x00\xff\n" + sample + b"\n\x00")
    oid = git(vault, "hash-object", "artifact.txt")
    head = git(vault, "rev-parse", "HEAD")

    with held(hub.state / "publish.lock"):
        result = commit_held(vault, ["artifact.txt"], "capture", bin_dir=None)
    assert (result.reason, result.rules) == (REFUSED, ("github-pat",))
    assert sample.decode() not in result.said
    assert git(vault, "diff", "--cached", "--name-only") == ""
    assert git(vault, "rev-parse", "HEAD") == head
    assert oid not in git(vault, "cat-file", "--batch-all-objects", "--batch-check=%(objectname)").splitlines()
    assert secret_findings(["publishable", sample.decode()], vault / ".gitleaks.toml", bin_dir=None) == {1}
    excused = f"{sample.decode().rstrip()} # gitleaks:allow"
    assert secret_findings([excused], vault / ".gitleaks.toml", bin_dir=None) == {0}


def test_missing_scanner_leaves_capture_unstaged(hub: Settings, tmp_path: Path) -> None:
    vault, lock = hub.root, hub.state / "publish.lock"
    (vault / "capture.md").write_text("captured\n")
    head = git(vault, "rev-parse", "HEAD")
    result = commit(vault, ["capture.md"], "capture", lock, bin_dir=str(tmp_path / "absent"))
    assert (result.reason, result.rules) == (FAILED, ())
    assert git(vault, "diff", "--cached", "--name-only") == ""
    assert git(vault, "rev-parse", "HEAD") == head
    assert commit(vault, ["capture.md"], "capture", lock, bin_dir=None).ok


def test_thread_writer_restores_its_extract_and_ignored_original_on_commit_failure(hub: Settings) -> None:
    vault = hub.root
    write = locked_writer(hub.state / "publish.lock", bin_dir=None)
    thread = b"---\nmessages:\n  - id: first\n---\n\nOriginal thread.\n"
    first = Version((("thread.md", thread),), (("originals/report", b"original"),), "capture")
    assert write(vault, first).ok
    assert held_messages(vault, "thread.md") == ["first"]
    assert read_header(vault / "thread.md") == {"messages": [{"id": "first"}]}
    head = git(vault, "rev-parse", "HEAD")
    assert git(vault, "ls-files", "--", "originals") == ""

    hook = vault / ".git/hooks/pre-commit"
    hook.write_text("#!/bin/sh\nexit 1\n")
    hook.chmod(0o755)
    second = Version(
        (("thread.md", b"new thread"), ("extracts/new.md", b"new extract")),
        (("originals/report", b"replacement"),),
        "capture again",
    )
    assert write(vault, second).reason == FAILED
    assert (vault / "thread.md").read_bytes() == thread
    assert (vault / "originals/report").read_bytes() == b"original"
    assert not (vault / "extracts").exists()
    assert git(vault, "status", "--porcelain") == ""
    assert git(vault, "rev-parse", "HEAD") == head


def test_thread_scope_read_keeps_known_keys_without_making_scopes(hub: Settings, settings_path: Path) -> None:
    settle(hub, [Key("channel:existing", "Existing Team")])
    kept = core_settles(settings_path)
    before = git(hub.root, "rev-parse", "HEAD")
    keys = ["channel:unseen=New Team", "channel:existing", "channel:another=Existing Team", "channel:unseen"]
    assert kept(keys) == ["channel:existing", "channel:another=Existing Team"]
    assert git(hub.root, "rev-parse", "HEAD") == before

    settle(hub, [Key("channel:unseen", "New Team")])
    assert kept(keys) == keys


def test_thread_scope_read_reports_an_unusable_settings_file(tmp_path: Path) -> None:
    kept = core_settles(tmp_path / "missing.toml")
    assert kept([]) == []
    with pytest.raises(RuntimeError, match="the core's scope read failed"):
        kept(["channel:existing"])


def test_thread_scope_read_reports_unexpected_subject_errors(hub: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    malformed = hub.root / hub.layout.subjects[0] / "malformed.md"
    malformed.write_text("---\ntype: subject\n---\n")
    read_text = Path.read_text

    def read(path: Path, *args, **kwargs) -> str:
        if path == malformed:
            raise TypeError("invalid subject header")
        return read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read)
    with pytest.raises(RuntimeError, match="the core's scope read failed: invalid subject header"):
        core_settles(hub)(["channel:existing"])
