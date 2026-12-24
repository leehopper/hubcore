"""Capture commits to the vault: one function, run under the hub's publish lock.

Only capture and the hub's publish commit to the vault, and both hold the same lock, so a
publish in flight delays a capture commit instead of failing it.
"""

from __future__ import annotations

import fcntl
import filecmp
import os
import shutil
import subprocess
import tempfile
from collections.abc import Iterator, Sequence
from contextlib import ExitStack, contextmanager, nullcontext
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from stat import S_IMODE

from hubcore.secret_scan import GITLEAKS_CONFIG as GITLEAKS_CONFIG
from hubcore.secret_scan import ScanInput as ScanInput
from hubcore.secret_scan import path_rules
from hubcore.secret_scan import secret_findings as secret_findings
from hubhost.vault_lock import git_locked, locked_out, new_budget

BUSY = "busy"
REFUSED = "refused"
FAILED = "failed"
# Names no path, so a standing problem reads the same on every run.
BUSY_LINE = "the vault's git index stayed locked by another git process"


@dataclass(frozen=True)
class Committed:
    """An empty reason is success. Rule IDs are present only for a secret refusal."""

    reason: str = ""
    said: str = ""
    rules: tuple[str, ...] = ()

    @property
    def ok(self) -> bool:
        return not self.reason


@contextmanager
def held(publish_lock: Path, *, readonly: bool = False) -> Iterator[None]:
    """Hold the hub's publish lock, waiting while a publish holds it."""
    if not readonly:
        publish_lock.parent.mkdir(parents=True, exist_ok=True)
    with publish_lock.open("rb" if readonly else "a+b") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def vault_git(vault: Path, *args: str, bin_dir: str | None) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    if bin_dir is not None:
        env["PATH"] = f"{bin_dir}{os.pathsep}{env.get('PATH', '')}"
    return subprocess.run(["git", "-C", str(vault), *args], capture_output=True, text=True, env=env, check=False)


def commit_held(vault: Path, relatives: Sequence[str], message: str, *, bin_dir: str | None) -> Committed:
    """Stage and commit only these paths; the caller holds the publish lock.

    Another writer's staged paths are never swept in, because the commit names its paths. A
    failed commit unstages these paths, or says it could not, and leaves the working tree to
    the caller.
    """
    # Git add writes blobs before the commit hook can reject them.
    scan = _scan_paths(vault, relatives, vault / GITLEAKS_CONFIG, bin_dir)
    if not scan.ok:
        return scan
    return _commit_scanned(vault, relatives, message, bin_dir)


def _commit_scanned(vault: Path, relatives: Sequence[str], message: str, bin_dir: str | None) -> Committed:
    budget = new_budget()

    def git(*args: str, exempt: bool = False) -> subprocess.CompletedProcess[str]:
        return git_locked(partial(vault_git, bin_dir=bin_dir), vault, *args, budget=budget, exempt=exempt)

    done = git("add", "--", *relatives)
    if done.returncode == 0:
        done = git("commit", "-q", "-m", message, "--", *relatives)
        if done.returncode == 0:
            return Committed()
    undone = git("reset", "-q", "HEAD", "--", *relatives, exempt=True)
    said = " ".join(f"{done.stdout} {done.stderr}".split())
    if locked_out(done):
        return Committed(BUSY, BUSY_LINE)
    # First, because some callers report only the head of this text.
    still_staged = "files still staged; " if undone.returncode else ""
    return Committed(FAILED, still_staged + (said[-200:] or "git failed"))


def commit(
    vault: Path, relatives: Sequence[str], message: str, publish_lock: Path, *, bin_dir: str | None
) -> Committed:
    """Commit only these paths under the hub's publish lock."""
    with held(publish_lock):
        return commit_held(vault, relatives, message, bin_dir=bin_dir)


def write_file(path: Path, data: bytes | Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        if isinstance(data, Path):
            with data.open("rb") as source:
                shutil.copyfileobj(source, stream)
        else:
            stream.write(data)
    Path(stream.name).replace(path)


def commit_files(
    vault: Path,
    files: Sequence[tuple[str, bytes]],
    message: str,
    publish_lock: Path,
    *,
    originals: Sequence[tuple[str, bytes | Path]] = (),
    bin_dir: str | None,
    lock_held: bool = False,
) -> Committed:
    """Scan the proposed files, then write and commit them under the publish lock.

    With bin_dir=None, the scanner is found on PATH. A directory also goes on Git's PATH.
    Use lock_held=True when the caller already holds the publish lock.
    """
    relatives = [relative for relative, _ in files]
    kept_paths = [relative for relative, _ in originals]
    # A sibling staging directory keeps publication and rollback on the vault's filesystem.
    with (
        nullcontext() if lock_held else held(publish_lock),
        tempfile.TemporaryDirectory(prefix=".vault-capture-", dir=vault.parent) as scratch,
        ExitStack() as undo,
    ):
        incoming = Path(scratch) / "incoming"
        if any(
            vault_git(vault, "check-ignore", "--quiet", "--", path, bin_dir=bin_dir).returncode for path in kept_paths
        ):
            return Committed(FAILED, "originals/ must be ignored before capture")
        for relative, data in (*originals, *files):
            path = vault / relative
            if not path.resolve().is_relative_to(vault.resolve()) or path.is_symlink():
                return Committed(FAILED, f"capture needs a confined regular file: {relative}")
            write_file(incoming / relative, data)
        scan = _scan_paths(incoming, [*relatives, *kept_paths], vault / GITLEAKS_CONFIG, bin_dir)
        if not scan.ok:
            return scan
        for relative in (*kept_paths, *relatives):
            _install_staged(vault / relative, incoming / relative, Path(scratch) / "kept" / relative, undo)
        done = (
            _commit_scanned(vault, relatives, message, bin_dir)
            if relatives and _needs_commit(vault, relatives, bin_dir)
            else Committed()
        )
        if done.ok:
            undo.pop_all()
        return done


def _install_staged(path: Path, staged: Path, kept: Path, undo: ExitStack) -> None:
    existed = path.exists()
    if existed and filecmp.cmp(path, staged, shallow=False):
        return
    for directory in reversed([parent for parent in path.parents if not parent.exists()]):
        directory.mkdir()
        undo.callback(directory.rmdir)
    if existed:
        kept.parent.mkdir(parents=True, exist_ok=True)
        kept.hardlink_to(path)
        staged.chmod(S_IMODE(path.stat().st_mode))
        undo.callback(kept.replace, path)
    else:
        undo.callback(path.unlink, missing_ok=True)
    staged.replace(path)


def _needs_commit(vault: Path, relatives: Sequence[str], bin_dir: str | None) -> bool:
    return bool(
        vault_git(vault, "ls-files", "--error-unmatch", "--", *relatives, bin_dir=bin_dir).returncode
        or vault_git(vault, "diff", "--quiet", "HEAD", "--", *relatives, bin_dir=bin_dir).returncode
    )


def _scan_paths(root: Path, relatives: Sequence[str], config: Path, bin_dir: str | None) -> Committed:
    try:
        rules = tuple(sorted(path_rules(root, relatives, config, bin_dir)))
    except OSError as error:
        return Committed(FAILED, str(error))
    if rules:
        return Committed(REFUSED, f"gitleaks flagged content: {', '.join(rules)}", rules)
    return Committed()
