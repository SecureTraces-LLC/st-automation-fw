from __future__ import annotations

import contextlib
import ctypes
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from sta_fw import processes
from sta_fw.catalogue import child_environment
from sta_fw.processes import ProcessTree, _linux_proc_snapshot, _signal_process

pytestmark = pytest.mark.integration

_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_PROCESS_TERMINATE = 0x0001
_STILL_ACTIVE = 259

_GRANDCHILD_CODE = (
    "import os, pathlib, sys, time\n"
    "pid_file = pathlib.Path(sys.argv[1])\n"
    "tmp = pid_file.with_suffix('.tmp')\n"
    "tmp.write_text(str(os.getpid()), encoding='utf-8')\n"
    "os.replace(tmp, pid_file)\n"
    "while True:\n"
    "    time.sleep(60)\n"
)

_CHILD_WITH_DETACHED_GRANDCHILD_CODE = (
    "import os, pathlib, subprocess, sys, time\n"
    "child_pid_file = pathlib.Path(sys.argv[1])\n"
    "grandchild_pid_file = pathlib.Path(sys.argv[2])\n"
    "grandchild_code = sys.argv[3]\n"
    "kwargs = {\n"
    "    'stdin': subprocess.DEVNULL,\n"
    "    'stdout': subprocess.DEVNULL,\n"
    "    'stderr': subprocess.DEVNULL,\n"
    "}\n"
    "if sys.platform == 'win32':\n"
    "    kwargs['creationflags'] = subprocess.CREATE_NEW_PROCESS_GROUP\n"
    "else:\n"
    "    kwargs['start_new_session'] = True\n"
    "subprocess.Popen(\n"
    "    [sys.executable, '-c', grandchild_code, str(grandchild_pid_file)],\n"
    "    **kwargs,\n"
    ")\n"
    "tmp = child_pid_file.with_suffix('.tmp')\n"
    "tmp.write_text(str(os.getpid()), encoding='utf-8')\n"
    "os.replace(tmp, child_pid_file)\n"
    "while True:\n"
    "    time.sleep(60)\n"
)


def _is_process_alive(pid: int) -> bool:
    if sys.platform == "win32":
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        open_process = kernel32.OpenProcess
        open_process.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
        open_process.restype = ctypes.c_void_p
        get_exit_code = kernel32.GetExitCodeProcess
        get_exit_code.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32)]
        get_exit_code.restype = ctypes.c_int
        close_handle = kernel32.CloseHandle
        close_handle.argtypes = [ctypes.c_void_p]
        close_handle.restype = ctypes.c_int

        handle = open_process(_PROCESS_QUERY_LIMITED_INFORMATION, 0, pid)
        if not handle:
            return False
        try:
            code = ctypes.c_uint32()
            if not get_exit_code(handle, ctypes.byref(code)):
                return False
            return code.value == _STILL_ACTIVE
        finally:
            close_handle(handle)

    if sys.platform.startswith("linux"):
        try:
            stat_text = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
        except OSError:
            return False
        close_paren = stat_text.rfind(")")
        if close_paren == -1:
            return False
        fields = stat_text[close_paren + 1 :].split()
        if not fields:
            return False
        return fields[0] not in {"Z", "X", "x"}

    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _force_kill_pid(pid: int) -> None:
    if sys.platform != "win32":
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.kill(pid, signal.SIGKILL)
    else:
        with contextlib.suppress(OSError):
            os.kill(pid, signal.SIGTERM)


class _WatchedProcess:
    """A process a test may have to end itself, held by identity rather than by pid: on Linux a
    pidfd, on Windows a process handle, so a pid reused by another process is never killed."""

    def __init__(self, pid: int) -> None:
        self.pid = pid
        self._handle: int | None = None
        if sys.platform == "linux":
            with contextlib.suppress(ProcessLookupError):
                self._handle = os.pidfd_open(pid)
        elif sys.platform == "win32":
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
            kernel32.OpenProcess.restype = ctypes.c_void_p
            handle = kernel32.OpenProcess(
                _PROCESS_TERMINATE | _PROCESS_QUERY_LIMITED_INFORMATION, 0, pid
            )
            self._handle = int(handle) if handle else None

    def force_kill(self) -> None:
        if self._handle is None:
            if sys.platform not in ("linux", "win32"):
                # No process handle on macOS: the pid is checked just before the signal.
                if _is_process_alive(self.pid):
                    _force_kill_pid(self.pid)
            return
        if sys.platform == "linux":
            with contextlib.suppress(ProcessLookupError):
                signal.pidfd_send_signal(self._handle, signal.SIGKILL)
        elif sys.platform == "win32":
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.TerminateProcess.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
            kernel32.TerminateProcess.restype = ctypes.c_int
            kernel32.TerminateProcess(self._handle, 1)

    def close(self) -> None:
        if self._handle is None:
            return
        handle, self._handle = self._handle, None
        if sys.platform == "win32":
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
            kernel32.CloseHandle(handle)
        else:
            os.close(handle)


def _wait_for_pid_file(path: Path, *, timeout_s: float = 20.0) -> int:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            raw = path.read_text(encoding="utf-8").strip()
        except OSError:
            raw = ""
        if raw.isascii() and raw.isdigit():
            return int(raw)
        time.sleep(0.05)
    raise TimeoutError(f"Timed out waiting for pid file {path.name}")


def _spawn_tree_with_grandchild(tmp_path: Path) -> tuple[ProcessTree, Path, Path]:
    child_pid_file = tmp_path / "child.pid"
    grandchild_pid_file = tmp_path / "grandchild.pid"
    tree = ProcessTree.start(
        [
            sys.executable,
            "-c",
            _CHILD_WITH_DETACHED_GRANDCHILD_CODE,
            str(child_pid_file),
            str(grandchild_pid_file),
            _GRANDCHILD_CODE,
        ],
        cwd=tmp_path,
        env=child_environment(),
    )
    return tree, child_pid_file, grandchild_pid_file


def test_kill_tree_ends_child_and_detached_grandchild(tmp_path: Path) -> None:
    tree, child_pid_file, grandchild_pid_file = _spawn_tree_with_grandchild(tmp_path)
    grandchild_pid: int | None = None
    try:
        child_pid = _wait_for_pid_file(child_pid_file)
        grandchild_pid = _wait_for_pid_file(grandchild_pid_file)

        assert _is_process_alive(tree.pid)
        assert _is_process_alive(child_pid)
        assert _is_process_alive(grandchild_pid)

        tree.kill_tree()

        assert tree.poll() is not None
        assert not _is_process_alive(tree.pid)
        assert not _is_process_alive(child_pid)
        assert not _is_process_alive(grandchild_pid)
    finally:
        tree.kill_tree()
        tree.close()
        if grandchild_pid is not None and _is_process_alive(grandchild_pid):
            _force_kill_pid(grandchild_pid)


def test_kill_tree_is_idempotent_and_safe_after_exit(tmp_path: Path) -> None:
    running = ProcessTree.start(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        cwd=tmp_path,
        env=child_environment(),
    )
    try:
        running.kill_tree()
        running.kill_tree()
        assert running.poll() is not None
    finally:
        running.close()
        running.close()

    finished = ProcessTree.start(
        [sys.executable, "-c", "print('ok')"],
        cwd=tmp_path,
        env=child_environment(),
    )
    try:
        assert finished.wait(timeout=20.0) == 0
        assert finished.stdout is not None
        assert finished.stdout.read().strip() == b"ok"
        finished.kill_tree()
        finished.kill_tree()
    finally:
        finished.close()


def test_context_manager_ends_still_running_tree(tmp_path: Path) -> None:
    grandchild_pid: int | None = None
    tree, child_pid_file, grandchild_pid_file = _spawn_tree_with_grandchild(tmp_path)
    try:
        with tree:
            child_pid = _wait_for_pid_file(child_pid_file)
            grandchild_pid = _wait_for_pid_file(grandchild_pid_file)
            assert _is_process_alive(child_pid)
            assert _is_process_alive(grandchild_pid)

        assert grandchild_pid is not None
        assert tree.poll() is not None
        assert not _is_process_alive(child_pid)
        assert not _is_process_alive(grandchild_pid)
    finally:
        if grandchild_pid is not None and _is_process_alive(grandchild_pid):
            _force_kill_pid(grandchild_pid)


def test_wait_timeout_and_missing_executable_os_error(tmp_path: Path) -> None:
    missing = tmp_path / "no-such-executable"
    with pytest.raises(FileNotFoundError):
        ProcessTree.start([str(missing)], cwd=tmp_path, env=child_environment())

    with (
        ProcessTree.start(
            [sys.executable, "-c", "import time; time.sleep(60)"],
            cwd=tmp_path,
            env=child_environment(),
        ) as tree,
        pytest.raises(subprocess.TimeoutExpired),
    ):
        tree.wait(timeout=0.05)


def test_close_can_leave_the_output_stream_open(tmp_path: Path) -> None:
    tree = ProcessTree.start(
        [sys.executable, "-c", "print('done')"],
        cwd=tmp_path,
        env=child_environment(),
    )
    assert tree.wait(timeout=30.0) == 0
    stdout = tree.stdout
    assert stdout is not None

    tree.close(close_streams=False)
    assert not stdout.closed
    assert stdout.read().strip() == b"done"

    tree.close()
    assert stdout.closed


@pytest.mark.skipif(
    sys.platform == "win32", reason="POSIX process groups; on Windows closing the job ends them"
)
def test_kill_leftovers_ends_same_group_processes_after_the_root_exits(tmp_path: Path) -> None:
    pid_file = tmp_path / "leftover.pid"
    parent_code = (
        "import subprocess, sys\n"
        "subprocess.Popen([sys.executable, '-c', sys.argv[1], sys.argv[2]],"
        " stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
    )
    tree = ProcessTree.start(
        [sys.executable, "-c", parent_code, _GRANDCHILD_CODE, str(pid_file)],
        cwd=tmp_path,
        env=child_environment(),
    )
    leftover_pid: int | None = None
    try:
        assert tree.wait(timeout=30.0) == 0
        leftover_pid = _wait_for_pid_file(pid_file)
        assert _is_process_alive(leftover_pid)

        tree.kill_leftovers()
        assert not _is_process_alive(leftover_pid)
    finally:
        tree.close()
        if leftover_pid is not None and _is_process_alive(leftover_pid):
            _force_kill_pid(leftover_pid)


def test_kill_leftovers_is_a_no_op_while_the_root_runs(tmp_path: Path) -> None:
    tree = ProcessTree.start(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        cwd=tmp_path,
        env=child_environment(),
    )
    try:
        tree.kill_leftovers()
        assert tree.poll() is None
    finally:
        tree.kill_tree()
        tree.close()


@pytest.mark.skipif(sys.platform != "linux", reason="checks a pid against its /proc start time")
def test_a_pid_whose_start_time_changed_is_never_signalled(tmp_path: Path) -> None:
    if sys.platform != "linux":
        pytest.skip("checks a pid against its /proc start time")
    with subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"]) as process:
        try:
            starttime = _linux_proc_snapshot()[process.pid].starttime
            assert starttime is not None

            _signal_process(process.pid, f"{starttime}0", signal.SIGKILL)
            with pytest.raises(subprocess.TimeoutExpired):
                process.wait(timeout=0.2)

            _signal_process(process.pid, starttime, signal.SIGKILL)
            assert process.wait(timeout=20.0) == -signal.SIGKILL
        finally:
            process.kill()


@pytest.mark.skipif(
    sys.platform == "win32", reason="POSIX signals; on Windows the job is ended as a whole"
)
def test_kill_tree_reports_processes_it_did_not_see_end_and_tries_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_wait = processes._wait_for_posix_descendants_gone
    signalled: list[int] = []
    real_signal = processes._signal_process
    waits = 0

    def wait_once_in_vain(pids: list[int], starttimes: dict[int, str | None]) -> list[int]:
        nonlocal waits
        waits += 1
        return list(pids) if waits == 1 else real_wait(pids, starttimes)

    def record_signal(pid: int, starttime: str | None, sig: int) -> None:
        signalled.append(pid)
        real_signal(pid, starttime, sig)

    monkeypatch.setattr(processes, "_wait_for_posix_descendants_gone", wait_once_in_vain)
    monkeypatch.setattr(processes, "_signal_process", record_signal)
    tree, child_pid_file, grandchild_pid_file = _spawn_tree_with_grandchild(tmp_path)
    grandchild: _WatchedProcess | None = None
    try:
        assert _wait_for_pid_file(child_pid_file) == tree.pid
        grandchild = _WatchedProcess(_wait_for_pid_file(grandchild_pid_file))

        assert tree.kill_tree() is False
        signalled.clear()
        assert tree.kill_tree() is True

        # Only what was signalled before is tried again; the reaped root's pid never is.
        assert signalled == [grandchild.pid]
        assert not _is_process_alive(grandchild.pid)
        assert tree.kill_tree() is True
    finally:
        tree.close()
        if grandchild is not None:
            grandchild.force_kill()
            grandchild.close()


def _process_state(pid: int) -> str | None:
    try:
        stat_text = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    return stat_text[stat_text.rfind(")") + 1 :].split()[0]


@pytest.mark.skipif(sys.platform != "linux", reason="reads a process's state from /proc")
@pytest.mark.parametrize("interrupted_pass", [1, 2], ids=["first-scan", "second-scan"])
def test_an_interrupted_stop_never_leaves_the_tree_frozen(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, interrupted_pass: int
) -> None:
    if sys.platform != "linux":
        pytest.skip("reads a process's state from /proc")
    real_descendants = processes.descendants
    passes = 0

    def interrupt_on_a_pass(root: int, parents: dict[int, int]) -> list[int]:
        nonlocal passes
        passes += 1
        if passes == interrupted_pass:
            # A second Ctrl-C while the root is already stopped.
            raise KeyboardInterrupt
        return real_descendants(root, parents)

    tree, child_pid_file, grandchild_pid_file = _spawn_tree_with_grandchild(tmp_path)
    grandchild: _WatchedProcess | None = None
    try:
        assert _wait_for_pid_file(child_pid_file) == tree.pid
        grandchild = _WatchedProcess(_wait_for_pid_file(grandchild_pid_file))
        monkeypatch.setattr(processes, "descendants", interrupt_on_a_pass)

        with pytest.raises(KeyboardInterrupt):
            tree.kill_tree()

        assert tree.wait(timeout=20.0) == -signal.SIGKILL
        if interrupted_pass > 1:
            deadline = time.monotonic() + 20.0
            while _is_process_alive(grandchild.pid) and time.monotonic() < deadline:
                time.sleep(0.05)
            assert not _is_process_alive(grandchild.pid)
        else:
            # Not yet found when the scan was cut short, so it was never stopped.
            assert _process_state(grandchild.pid) not in {"T", "t"}
        monkeypatch.undo()
        assert tree.kill_tree() is True
    finally:
        tree.kill_tree()
        tree.close()
        if grandchild is not None:
            grandchild.force_kill()
            grandchild.close()
