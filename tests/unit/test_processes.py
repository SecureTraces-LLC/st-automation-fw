from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from sta_fw import processes
from sta_fw.processes import ProcessTree, _parse_proc_stat, _parse_ps_output, descendants


def test_descendants_follows_deep_chain_top_down() -> None:
    parents = {10: 1, 20: 10, 30: 20, 40: 30, 50: 40}

    assert descendants(10, parents) == [20, 30, 40, 50]


def test_descendants_collects_siblings_and_nested_branches() -> None:
    parents = {
        10: 1,
        20: 10,
        21: 10,
        30: 20,
        31: 20,
        32: 21,
        40: 32,
    }

    result = descendants(10, parents)

    assert set(result) == {20, 21, 30, 31, 32, 40}
    assert result.index(20) < result.index(30)
    assert result.index(20) < result.index(31)
    assert result.index(21) < result.index(32)
    assert result.index(32) < result.index(40)


def test_descendants_excludes_unrelated_processes() -> None:
    parents = {
        1: 0,
        10: 1,
        20: 10,
        30: 20,
        99: 1,
        100: 99,
        101: 100,
    }

    assert descendants(10, parents) == [20, 30]


@pytest.mark.parametrize(
    ("root", "parents", "expected"),
    [
        (10, {10: 10, 20: 10}, [20]),
        (10, {10: 30, 20: 10, 30: 20}, [20, 30]),
        (10, {10: 1, 20: 10, 99: 99}, [20]),
        (10, {10: 1, 50: 60, 60: 50}, []),
        (10, {10: 1, 20: 10, 30: 40, 40: 30}, [20]),
    ],
    ids=[
        "self-parented-root",
        "cycle-back-to-root",
        "unrelated-self-parented",
        "unrelated-cycle",
        "disconnected-cycle-with-child",
    ],
)
def test_descendants_handles_cycles_without_looping(
    root: int,
    parents: dict[int, int],
    expected: list[int],
) -> None:
    assert descendants(root, parents) == expected


@pytest.mark.parametrize(
    ("root", "parents", "expected"),
    [
        (10, {}, []),
        (999, {1: 0, 2: 1, 3: 2}, []),
        (10, {20: 10, 30: 20}, [20, 30]),
    ],
    ids=["empty-table", "root-absent-no-children", "root-absent-with-children"],
)
def test_descendants_when_root_missing_from_table(
    root: int,
    parents: dict[int, int],
    expected: list[int],
) -> None:
    assert descendants(root, parents) == expected


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ("123 (python3) S 100 123 123 0 -1", ("S", 100, 123, None)),
        (
            "456 (chrome (gpu) worker) Z 789 789 789 0 -1 0 0 0 0 0 0 0 0 0 20 0 1 0 987654",
            ("Z", 789, 789, "987654"),
        ),
        ("no closing paren at all", None),
        ("123 (only-state) S", None),
        ("123 (bad-ppid) S notanint", None),
    ],
    ids=[
        "standard-stat",
        "spaces-and-parens-with-starttime",
        "missing-paren",
        "too-few-fields",
        "non-integer-ppid",
    ],
)
def test_parse_proc_stat(line: str, expected: tuple[str, int, int, str | None] | None) -> None:
    assert _parse_proc_stat(line) == expected


def test_parse_ps_output_reads_pairs_and_skips_malformed_lines() -> None:
    raw = "\n  10   1\n  20  10\n  bad line\n  30\n  40  20\n"

    assert _parse_ps_output(raw) == {10: 1, 20: 10, 40: 20}


class _SuspendedPopen:
    pid = 4242
    stdout = None
    stderr = None
    creationflags: object = None
    killed = False

    def __init__(self, args: list[str], **kwargs: object) -> None:
        del args
        _SuspendedPopen.creationflags = kwargs["creationflags"]

    def kill(self) -> None:
        _SuspendedPopen.killed = True

    def wait(self, timeout: float | None = None) -> int:
        del timeout
        return 1


@pytest.mark.parametrize("resume_fails", [False, True], ids=["resumed", "resume-failed"])
def test_windows_start_puts_the_suspended_child_in_its_job_before_it_runs(
    monkeypatch: pytest.MonkeyPatch, resume_fails: bool
) -> None:
    calls: list[str] = []

    def resume(pid: int) -> None:
        calls.append(f"resume {pid}")
        if resume_fails:
            raise OSError("ResumeThread failed")

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x200, raising=False)

    def create_job() -> int:
        calls.append("create job")
        return 7

    monkeypatch.setattr(subprocess, "Popen", _SuspendedPopen)
    monkeypatch.setattr(processes, "_win_create_job", create_job)
    monkeypatch.setattr(
        processes, "_win_assign_process", lambda job, pid: calls.append(f"assign {pid} to {job}")
    )
    monkeypatch.setattr(processes, "_win_resume_process", resume)
    monkeypatch.setattr(
        processes, "_win_close_handle", lambda handle: calls.append(f"close {handle}")
    )
    _SuspendedPopen.killed = False

    if resume_fails:
        with pytest.raises(OSError, match="ResumeThread failed"):
            ProcessTree.start(["child"], cwd=Path("."), env={})
    else:
        ProcessTree.start(["child"], cwd=Path("."), env={})

    # CREATE_SUSPENDED: nothing the child starts can run before it is in the job.
    assert isinstance(_SuspendedPopen.creationflags, int)
    assert _SuspendedPopen.creationflags & 0x4
    assert calls[:3] == ["create job", "assign 4242 to 7", "resume 4242"]
    assert _SuspendedPopen.killed is resume_fails
    assert calls[3:] == (["close 7"] if resume_fails else [])
