"""The project's git commit and whether its working tree has uncommitted changes."""

from __future__ import annotations

import shutil
import subprocess
from collections.abc import Callable, Sequence
from pathlib import Path

from sta_fw.catalogue import child_environment

type WhichLookup = Callable[[str], str | None]
type GitCommandRunner = Callable[[Sequence[str], Path], subprocess.CompletedProcess[str]]

_GIT_TIMEOUT_SECONDS = 5.0


def _default_git_runner(args: Sequence[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603
        list(args),
        cwd=cwd,
        env=child_environment(),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=_GIT_TIMEOUT_SECONDS,
        check=False,
    )


def read_git_revision(
    project_root: Path,
    *,
    which: WhichLookup = shutil.which,
    run_command: GitCommandRunner = _default_git_runner,
) -> tuple[str | None, bool | None]:
    git_bin = which("git")
    if git_bin is None:
        return None, None
    try:
        head = run_command([git_bin, "rev-parse", "--verify", "HEAD"], project_root)
    except OSError, subprocess.TimeoutExpired:
        return None, None
    commit = head.stdout.strip()
    if head.returncode != 0 or not commit:
        return None, None
    try:
        status = run_command(
            [git_bin, "--no-optional-locks", "status", "--porcelain"],
            project_root,
        )
    except OSError, subprocess.TimeoutExpired:
        return commit, None
    if status.returncode != 0:
        return commit, None
    return commit, bool(status.stdout.strip())
