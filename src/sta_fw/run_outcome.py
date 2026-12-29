"""A run's final state and its reason, from its case counts and pytest's exit code."""

from __future__ import annotations

from dataclasses import dataclass

from sta_fw.masking import Masker
from sta_fw.records import RunState

_EXIT_OK = 0
_EXIT_TESTS_FAILED = 1
_EXIT_INTERRUPTED = 2
_EXIT_USAGE_ERROR = 4
_EXIT_NO_TESTS_COLLECTED = 5


@dataclass(frozen=True)
class RunCounts:
    total: int = 0
    passed: int = 0
    failed: int = 0
    error: int = 0
    skipped: int = 0
    stopped: int = 0
    not_run: int = 0


def compute_run_outcome(
    counts: RunCounts,
    exit_code: int,
    *,
    masker: Masker,
    output_tail: str | None = None,
    stopped: bool = False,
    interrupted: bool | None = None,
    collection_failed: bool = False,
) -> tuple[RunState, str | None]:
    if stopped:
        return "stopped", None
    if interrupted is True:
        return "interrupted", None
    if exit_code == _EXIT_USAGE_ERROR:
        # A run refused before it could record its end (lock taken, bad selection) says why only
        # in pytest's output, which the runner passes here.
        if output_tail and output_tail.strip():
            return "error", masker.mask_error(output_tail.strip())
        return "error", "Usage error (exit code 4)"
    if collection_failed:
        return "error", "Collection failed"
    if interrupted is None and exit_code == _EXIT_INTERRUPTED:
        return "interrupted", None
    if exit_code == _EXIT_NO_TESTS_COLLECTED:
        return "error", "No cases were collected"
    # xdist ends a run stopped by -x or --maxfail with exit code 2 and no message; it is judged by
    # its cases. Ctrl-C sets interrupted, and pytest.exit() leaves its message in output_tail.
    stopped_by_maxfail = exit_code == _EXIT_INTERRUPTED and interrupted is False and not output_tail
    if exit_code not in (_EXIT_OK, _EXIT_TESTS_FAILED) and not stopped_by_maxfail:
        reason = (
            masker.mask_error(output_tail.strip())
            if output_tail and output_tail.strip()
            else f"pytest exited with code {exit_code}"
        )
        return "error", reason

    if counts.failed > 0 or counts.error > 0:
        return "failed", None
    if counts.stopped > 0:
        return "failed", "One or more cases stopped before finishing"
    if counts.total == 0 or (counts.passed == 0 and counts.skipped == 0):
        return "error", "No cases ran"
    if counts.passed == 0 and counts.skipped > 0:
        return "error", "Every case was skipped"
    return "passed", None
