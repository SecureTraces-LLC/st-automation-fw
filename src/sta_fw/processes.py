"""Owned child process trees that can be ended as a whole on Linux, macOS and Windows."""

from __future__ import annotations

import contextlib
import ctypes
import os
import shutil
import signal
import subprocess
import sys
import time
from collections import deque
from collections.abc import Mapping, Sequence
from pathlib import Path
from types import TracebackType
from typing import IO, NamedTuple, Self

_PROC_ROOT = Path("/proc")
_MAX_STOP_PASSES = 50
_DESCENDANT_WAIT_TIMEOUT_S = 5.0
_POLL_INTERVAL_S = 0.01

_JOB_OBJECT_BASIC_ACCOUNTING_INFORMATION = 1
_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
_PROCESS_TERMINATE = 0x0001
_PROCESS_SET_QUOTA = 0x0100
_CREATE_SUSPENDED = 0x00000004
_TH32CS_SNAPTHREAD = 0x00000004
_THREAD_SUSPEND_RESUME = 0x0002
_RESUME_FAILED = 0xFFFFFFFF


class _JobObjectBasicAccountingInformation(ctypes.Structure):
    _fields_ = (
        ("TotalUserTime", ctypes.c_int64),
        ("TotalKernelTime", ctypes.c_int64),
        ("ThisPeriodTotalUserTime", ctypes.c_int64),
        ("ThisPeriodTotalKernelTime", ctypes.c_int64),
        ("TotalPageFaultCount", ctypes.c_uint32),
        ("TotalProcesses", ctypes.c_uint32),
        ("ActiveProcesses", ctypes.c_uint32),
        ("TotalTerminatedProcesses", ctypes.c_uint32),
    )


class _JobObjectBasicLimitInformation(ctypes.Structure):
    _fields_ = (
        ("PerProcessUserTimeLimit", ctypes.c_int64),
        ("PerJobUserTimeLimit", ctypes.c_int64),
        ("LimitFlags", ctypes.c_uint32),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", ctypes.c_uint32),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", ctypes.c_uint32),
        ("SchedulingClass", ctypes.c_uint32),
    )


class _ThreadEntry32(ctypes.Structure):
    _fields_ = (
        ("dwSize", ctypes.c_uint32),
        ("cntUsage", ctypes.c_uint32),
        ("th32ThreadID", ctypes.c_uint32),
        ("th32OwnerProcessID", ctypes.c_uint32),
        ("tpBasePri", ctypes.c_int32),
        ("tpDeltaPri", ctypes.c_int32),
        ("dwFlags", ctypes.c_uint32),
    )


class _IoCounters(ctypes.Structure):
    _fields_ = (
        ("ReadOperationCount", ctypes.c_uint64),
        ("WriteOperationCount", ctypes.c_uint64),
        ("OtherOperationCount", ctypes.c_uint64),
        ("ReadTransferCount", ctypes.c_uint64),
        ("WriteTransferCount", ctypes.c_uint64),
        ("OtherTransferCount", ctypes.c_uint64),
    )


class _JobObjectExtendedLimitInformation(ctypes.Structure):
    _fields_ = (
        ("BasicLimitInformation", _JobObjectBasicLimitInformation),
        ("IoInfo", _IoCounters),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    )


def descendants(root: int, parents: Mapping[int, int]) -> list[int]:
    """Return every descendant pid of `root` in top-down order from a pid-to-ppid table."""
    children: dict[int, list[int]] = {}
    for pid, ppid in parents.items():
        children.setdefault(ppid, []).append(pid)

    result: list[int] = []
    visited: set[int] = {root}
    queue: deque[int] = deque([root])
    while queue:
        current = queue.popleft()
        for child in children.get(current, ()):
            if child in visited:
                continue
            visited.add(child)
            result.append(child)
            queue.append(child)
    return result


class _LinuxProcess(NamedTuple):
    state: str
    parent: int
    group: int
    starttime: str | None


def _parse_proc_stat(text: str) -> _LinuxProcess | None:
    # Command names in /proc/<pid>/stat may hold spaces and parentheses; anchor on the last ')'.
    close_paren = text.rfind(")")
    if close_paren == -1:
        return None
    fields = text[close_paren + 1 :].split()
    if len(fields) < 3:
        return None
    try:
        ppid = int(fields[1])
        group = int(fields[2])
    except ValueError:
        return None
    starttime = fields[19] if len(fields) > 19 else None
    return _LinuxProcess(fields[0], ppid, group, starttime)


def _linux_proc_snapshot(
    proc_root: Path = _PROC_ROOT,
) -> dict[int, _LinuxProcess]:
    snapshot: dict[int, _LinuxProcess] = {}
    try:
        with os.scandir(proc_root) as entries:
            pid_names = [
                entry.name for entry in entries if entry.name.isascii() and entry.name.isdigit()
            ]
    except OSError:
        return snapshot
    for name in pid_names:
        try:
            stat_text = (proc_root / name / "stat").read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        parsed = _parse_proc_stat(stat_text)
        if parsed is not None:
            snapshot[int(name)] = parsed
    return snapshot


def _parse_ps_output(text: str) -> dict[int, int]:
    parents: dict[int, int] = {}
    for line in text.splitlines():
        parts = line.split()
        if len(parts) != 2:
            continue
        try:
            pid = int(parts[0])
            ppid = int(parts[1])
        except ValueError:
            continue
        parents[pid] = ppid
    return parents


def _ps_id_table(column: str) -> dict[int, int]:
    ps_bin = shutil.which("ps")
    if ps_bin is None:
        return {}
    try:
        completed = subprocess.run(  # noqa: S603
            [ps_bin, "-A", "-o", "pid=", "-o", f"{column}="],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5.0,
            check=False,
        )
    except OSError, subprocess.TimeoutExpired:
        return {}
    if completed.returncode != 0:
        return {}
    return _parse_ps_output(completed.stdout)


def _signal_pid(pid: int, sig: int) -> None:
    if pid <= 0:
        return
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.kill(pid, sig)


def _is_linux_pid_still_same_alive(
    pid: int,
    expected_starttime: str | None,
    proc_root: Path = _PROC_ROOT,
) -> bool:
    try:
        stat_text = (proc_root / str(pid) / "stat").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    parsed = _parse_proc_stat(stat_text)
    if parsed is None:
        return False
    if parsed.state in {"Z", "X", "x"}:
        return False
    return not (
        expected_starttime is not None
        and parsed.starttime is not None
        and parsed.starttime != expected_starttime
    )


def _signal_process(pid: int, starttime: str | None, sig: int) -> None:
    """Signals `pid` only while it is still the process that was seen with `starttime`."""
    if sys.platform == "linux" and starttime is not None:
        # A pid read from /proc may be reused before the signal; a pidfd pins one process, and
        # its start time, read after the pidfd is open, proves it is the one that was seen.
        pidfd: int | None
        try:
            pidfd = os.pidfd_open(pid)
        except ProcessLookupError:
            return
        except OSError:
            # No pidfd (an old kernel, no free descriptor): checked just before the signal.
            pidfd = None
        if pidfd is not None:
            try:
                if _is_linux_pid_still_same_alive(pid, starttime):
                    with contextlib.suppress(ProcessLookupError, PermissionError):
                        signal.pidfd_send_signal(pidfd, sig)
            finally:
                os.close(pidfd)
            return
        if not _is_linux_pid_still_same_alive(pid, starttime):
            return
    _signal_pid(pid, sig)


def _wait_for_posix_descendants_gone(
    descendant_pids: Sequence[int],
    starttimes: Mapping[int, str | None],
) -> list[int]:
    """Waits a bounded time for the processes to end; returns those still alive."""
    remaining = list(descendant_pids)
    deadline = time.monotonic() + _DESCENDANT_WAIT_TIMEOUT_S
    while remaining:
        if sys.platform.startswith("linux"):
            remaining = [
                pid for pid in remaining if _is_linux_pid_still_same_alive(pid, starttimes.get(pid))
            ]
        else:
            alive: list[int] = []
            for pid in remaining:
                try:
                    os.kill(pid, 0)
                except ProcessLookupError:
                    continue
                except PermissionError:
                    pass
                alive.append(pid)
            remaining = alive
        if not remaining or time.monotonic() >= deadline:
            return remaining
        time.sleep(_POLL_INTERVAL_S)
    return remaining


def _win_error(action: str) -> OSError:
    if sys.platform == "win32":
        err = ctypes.get_last_error()
        detail = ctypes.FormatError(err).strip() if err else "unknown error"
        return OSError(err, f"{action}: {detail}")
    return OSError(action)


def _win_create_job() -> int:
    if sys.platform == "win32":
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        create_job = kernel32.CreateJobObjectW
        create_job.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p]
        create_job.restype = ctypes.c_void_p
        set_info = kernel32.SetInformationJobObject
        set_info.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32]
        set_info.restype = ctypes.c_int
        close_handle = kernel32.CloseHandle
        close_handle.argtypes = [ctypes.c_void_p]
        close_handle.restype = ctypes.c_int

        job = create_job(None, None)
        if not job:
            raise _win_error("CreateJobObjectW failed")

        info = _JobObjectExtendedLimitInformation()
        info.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        ok = set_info(
            job,
            _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
            ctypes.byref(info),
            ctypes.sizeof(info),
        )
        if not ok:
            error = _win_error("SetInformationJobObject failed")
            close_handle(job)
            raise error
        return int(job)
    raise RuntimeError("Job objects are only available on Windows")


def _win_assign_process(job_handle: int, pid: int) -> None:
    if sys.platform == "win32":
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        open_process = kernel32.OpenProcess
        open_process.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
        open_process.restype = ctypes.c_void_p
        assign = kernel32.AssignProcessToJobObject
        assign.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        assign.restype = ctypes.c_int
        close_handle = kernel32.CloseHandle
        close_handle.argtypes = [ctypes.c_void_p]
        close_handle.restype = ctypes.c_int

        proc_handle = open_process(_PROCESS_SET_QUOTA | _PROCESS_TERMINATE, 0, pid)
        if not proc_handle:
            raise _win_error("OpenProcess failed")
        try:
            if not assign(job_handle, proc_handle):
                raise _win_error("AssignProcessToJobObject failed")
        finally:
            close_handle(proc_handle)
        return
    raise RuntimeError("Job objects are only available on Windows")


def _win_terminate_job(job_handle: int, exit_code: int = 1) -> None:
    if sys.platform == "win32":
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        terminate = kernel32.TerminateJobObject
        terminate.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        terminate.restype = ctypes.c_int
        if not terminate(job_handle, exit_code):
            raise _win_error("TerminateJobObject failed")
        return
    raise RuntimeError("Job objects are only available on Windows")


def _win_resume_process(pid: int) -> None:
    """Resumes the initial thread of a process started with CREATE_SUSPENDED."""
    if sys.platform == "win32":
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        create_snapshot = kernel32.CreateToolhelp32Snapshot
        create_snapshot.argtypes = [ctypes.c_uint32, ctypes.c_uint32]
        create_snapshot.restype = ctypes.c_void_p
        thread_first = kernel32.Thread32First
        thread_next = kernel32.Thread32Next
        for walk in (thread_first, thread_next):
            walk.argtypes = [ctypes.c_void_p, ctypes.POINTER(_ThreadEntry32)]
            walk.restype = ctypes.c_int
        open_thread = kernel32.OpenThread
        open_thread.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
        open_thread.restype = ctypes.c_void_p
        resume_thread = kernel32.ResumeThread
        resume_thread.argtypes = [ctypes.c_void_p]
        resume_thread.restype = ctypes.c_uint32

        # Popen closes the thread handle CreateProcess returns, so the thread is found by its
        # owner; a suspended process has run no code yet, so it has only its initial thread.
        snapshot = create_snapshot(_TH32CS_SNAPTHREAD, 0)
        if snapshot is None or snapshot == ctypes.c_void_p(-1).value:
            raise _win_error("CreateToolhelp32Snapshot failed")
        try:
            entry = _ThreadEntry32()
            entry.dwSize = ctypes.sizeof(_ThreadEntry32)
            found = thread_first(snapshot, ctypes.byref(entry))
            while found:
                if entry.th32OwnerProcessID == pid:
                    thread = open_thread(_THREAD_SUSPEND_RESUME, 0, entry.th32ThreadID)
                    if not thread:
                        raise _win_error("OpenThread failed")
                    try:
                        if resume_thread(thread) == _RESUME_FAILED:
                            raise _win_error("ResumeThread failed")
                    finally:
                        _win_close_handle(thread)
                    return
                entry.dwSize = ctypes.sizeof(_ThreadEntry32)
                found = thread_next(snapshot, ctypes.byref(entry))
        finally:
            _win_close_handle(snapshot)
        raise OSError(f"The started process {pid} has no thread to resume")
    raise RuntimeError("Suspended processes are only resumed on Windows")


def _win_wait_for_job_empty(job_handle: int) -> bool:
    """Waits a bounded time for the job's processes to end; False when some are still there."""
    if sys.platform == "win32":
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        query = kernel32.QueryInformationJobObject
        query.argtypes = [
            ctypes.c_void_p,
            ctypes.c_int,
            ctypes.c_void_p,
            ctypes.c_uint32,
            ctypes.POINTER(ctypes.c_uint32),
        ]
        query.restype = ctypes.c_int
        deadline = time.monotonic() + _DESCENDANT_WAIT_TIMEOUT_S
        acct = _JobObjectBasicAccountingInformation()
        while True:
            ok = query(
                job_handle,
                _JOB_OBJECT_BASIC_ACCOUNTING_INFORMATION,
                ctypes.byref(acct),
                ctypes.sizeof(acct),
                None,
            )
            if not ok:
                return False
            if acct.ActiveProcesses == 0:
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(_POLL_INTERVAL_S)
    raise RuntimeError("Job objects are only available on Windows")


def _win_close_handle(handle: int) -> None:
    if sys.platform == "win32":
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        close_handle = kernel32.CloseHandle
        close_handle.argtypes = [ctypes.c_void_p]
        close_handle.restype = ctypes.c_int
        if not close_handle(handle):
            raise _win_error("CloseHandle failed")


def _cleanup_failed_start(
    proc: subprocess.Popen[bytes],
    *,
    job_handle: int,
    owns_stdout: bool,
    owns_stderr: bool,
) -> None:
    with contextlib.suppress(OSError):
        proc.kill()
    with contextlib.suppress(OSError):
        proc.wait()
    if owns_stdout and proc.stdout is not None:
        with contextlib.suppress(OSError):
            proc.stdout.close()
    if owns_stderr and proc.stderr is not None:
        with contextlib.suppress(OSError):
            proc.stderr.close()
    with contextlib.suppress(OSError):
        _win_close_handle(job_handle)


class ProcessTree:
    """Child process started as the owner of its whole process tree."""

    def __init__(
        self,
        proc: subprocess.Popen[bytes],
        *,
        job_handle: int | None = None,
        owns_stdout: bool = False,
        owns_stderr: bool = False,
    ) -> None:
        self._proc = proc
        self._job_handle = job_handle
        self._owns_stdout = owns_stdout
        self._owns_stderr = owns_stderr
        self._killed = False
        # Processes signalled by a kill_tree that did not see them end, so another call retries.
        self._leftovers: dict[int, str | None] = {}

    @classmethod
    def start(
        cls,
        args: Sequence[str],
        *,
        cwd: Path,
        env: Mapping[str, str],
        stdout: int | IO[bytes] | None = subprocess.PIPE,
        stderr: int | IO[bytes] | None = subprocess.STDOUT,
    ) -> ProcessTree:
        owns_stdout = stdout == subprocess.PIPE
        owns_stderr = stderr == subprocess.PIPE
        if sys.platform == "win32":
            job = _win_create_job()
            try:
                proc = subprocess.Popen(  # noqa: S603
                    list(args),
                    cwd=cwd,
                    env=dict(env),
                    stdin=subprocess.DEVNULL,
                    stdout=stdout,
                    stderr=stderr,
                    # Started suspended, so nothing it starts can run before it is in the job.
                    creationflags=subprocess.CREATE_NEW_PROCESS_GROUP | _CREATE_SUSPENDED,
                )
            except BaseException:
                with contextlib.suppress(OSError):
                    _win_close_handle(job)
                raise
            try:
                _win_assign_process(job, proc.pid)
                _win_resume_process(proc.pid)
            except BaseException:
                _cleanup_failed_start(
                    proc,
                    job_handle=job,
                    owns_stdout=owns_stdout,
                    owns_stderr=owns_stderr,
                )
                raise
            return cls(
                proc,
                job_handle=job,
                owns_stdout=owns_stdout,
                owns_stderr=owns_stderr,
            )

        proc = subprocess.Popen(  # noqa: S603
            list(args),
            cwd=cwd,
            env=dict(env),
            stdin=subprocess.DEVNULL,
            stdout=stdout,
            stderr=stderr,
            start_new_session=True,
        )
        return cls(
            proc,
            owns_stdout=owns_stdout,
            owns_stderr=owns_stderr,
        )

    @property
    def pid(self) -> int:
        return self._proc.pid

    @property
    def stdout(self) -> IO[bytes] | None:
        return self._proc.stdout

    def poll(self) -> int | None:
        return self._proc.poll()

    def wait(self, timeout: float | None = None) -> int:
        return self._proc.wait(timeout=timeout)

    def kill_tree(self) -> bool:
        """Ends the whole tree; False when some process was still there after a bounded wait, in
        which case another call tries again."""
        if self._killed:
            return True
        if sys.platform == "win32":
            if self._job_handle is not None:
                _win_terminate_job(self._job_handle)
            elif self._proc.poll() is None:
                with contextlib.suppress(OSError):
                    self._proc.kill()
            self._proc.wait()
            if self._job_handle is not None and not _win_wait_for_job_empty(self._job_handle):
                return False
            self._killed = True
            return True

        if self._proc.returncode is not None:
            # The root was reaped, so its pid may belong to another process by now; only what an
            # earlier call signalled is tried again, each checked against its start time.
            for pid, starttime in self._leftovers.items():
                _signal_process(pid, starttime, signal.SIGKILL)
        else:
            self._stop_and_kill_posix_tree()
        remaining = _wait_for_posix_descendants_gone(list(self._leftovers), self._leftovers)
        self._leftovers = {pid: self._leftovers[pid] for pid in remaining}
        if remaining:
            return False
        self._killed = True
        return True

    def _stop_and_kill_posix_tree(self) -> None:
        if sys.platform == "win32":
            raise RuntimeError("POSIX signals are not available on Windows")
        root_pid = self._proc.pid
        # What an interrupted earlier call stopped is still owed its kill.
        collected: dict[int, str | None] = dict(self._leftovers)
        is_linux = sys.platform.startswith("linux")
        try:
            # The root is an unreaped child of this process, so its pid cannot be reused yet.
            _signal_pid(root_pid, signal.SIGSTOP)
            for _ in range(_MAX_STOP_PASSES):
                if is_linux:
                    snapshot = _linux_proc_snapshot()
                    parents = {pid: entry.parent for pid, entry in snapshot.items()}
                else:
                    snapshot = {}
                    parents = _ps_id_table("ppid")
                new_pids = [pid for pid in descendants(root_pid, parents) if pid not in collected]
                if not new_pids:
                    break
                for pid in new_pids:
                    entry = snapshot.get(pid)
                    collected[pid] = None if entry is None else entry.starttime
                    _signal_process(pid, collected[pid], signal.SIGSTOP)
        finally:
            # Also when a second Ctrl-C or a failed scan cuts the pass short: a stopped process
            # nobody kills stays frozen, holding the run lock, since its session gets no signal.
            self._leftovers = collected
            try:
                for pid in reversed(collected):
                    _signal_process(pid, collected[pid], signal.SIGKILL)
            finally:
                _signal_pid(root_pid, signal.SIGKILL)
                if root_pid > 0:
                    with contextlib.suppress(ProcessLookupError, PermissionError):
                        os.killpg(root_pid, signal.SIGKILL)
        self._proc.wait()

    def kill_leftovers(self) -> bool:
        """End the remaining owned processes after the root itself exited; False when some were
        still there after a bounded wait."""
        if self._proc.returncode is None:
            return True
        if sys.platform == "win32":
            return self.kill_tree()
        root_pid = self._proc.pid
        if root_pid <= 0:
            return True
        try:
            os.killpg(root_pid, signal.SIGKILL)
        except ProcessLookupError, PermissionError:
            return True
        if sys.platform.startswith("linux"):
            members = {
                pid: entry.starttime
                for pid, entry in _linux_proc_snapshot().items()
                if entry.group == root_pid
            }
        else:
            members = {
                pid: None for pid, group in _ps_id_table("pgid").items() if group == root_pid
            }
        return not _wait_for_posix_descendants_gone(list(members), members)

    def close(self, *, close_streams: bool = True) -> None:
        if sys.platform == "win32" and self._job_handle is not None:
            handle = self._job_handle
            self._job_handle = None
            _win_close_handle(handle)
        # Closing a pipe that another thread is still reading from blocks until that read ends.
        if not close_streams:
            return
        if self._owns_stdout and self._proc.stdout is not None:
            with contextlib.suppress(OSError):
                self._proc.stdout.close()
        if self._owns_stderr and self._proc.stderr is not None:
            with contextlib.suppress(OSError):
                self._proc.stderr.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        try:
            if self.poll() is None:
                self.kill_tree()
        finally:
            self.close()
