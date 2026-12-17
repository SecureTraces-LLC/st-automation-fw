"""Operating-system file lock ensuring one recorded run at a time per work folder."""

from __future__ import annotations

import contextlib
import errno
import os
import sys
from collections.abc import Iterator
from pathlib import Path
from types import TracebackType
from typing import Self

from sta_fw.files import check_unlinked_path, open_verified
from sta_fw.runs import is_run_id

LOCK_FILENAME = "run.lock"
RESERVATION_FILENAME = "run-start.lock"

_WINDOWS_LOCK_OFFSET = 1 << 30
_MAX_LOCK_READ_BYTES = 256
_HELD_LOCK_FDS: set[int] = set()

if sys.platform != "win32":

    def _close_held_locks_in_child() -> None:
        # A child forked without exec shares each lock's open file. Closing (not unlocking) its
        # copy leaves the parent's lock in place and lets it end with the parent.
        for fd in _HELD_LOCK_FDS:
            with contextlib.suppress(OSError):
                os.close(fd)
        _HELD_LOCK_FDS.clear()

    os.register_at_fork(after_in_child=_close_held_locks_in_child)


def run_in_progress_message(holder: str | None) -> str:
    return f"A run is already in progress in this work folder: {holder or 'unknown run'}"


class RunLockHeldError(Exception):
    """Raised when another recorded run already holds the work folder's run lock."""

    holder: str | None

    def __init__(self, holder: str | None = None, message: str | None = None) -> None:
        self.holder = holder
        super().__init__(run_in_progress_message(holder) if message is None else message)


# Every lock takes `base`, the framework folder its path starts from (by default the lock file's
# own folder); folders between it and the lock file must not be links, as in `open_verified`.


def _open_lock_file(path: Path, *, create: bool, base: Path | None) -> int:
    return open_verified(
        path, base=path.parent if base is None else base, write=True, create=create
    )


def _prepare_lock_folder(path: Path, base: Path | None) -> None:
    # Checked before any folder is created, so a redirected path never gets new folders.
    if base is not None:
        check_unlinked_path(base.absolute(), path.absolute().parent)
    path.parent.mkdir(parents=True, exist_ok=True)


def _try_lock_fd(fd: int, *, wait: bool = False) -> bool:
    if sys.platform == "win32":
        import msvcrt

        # Lock a single byte far past the run id so other processes can still read the holder.
        os.lseek(fd, _WINDOWS_LOCK_OFFSET, os.SEEK_SET)
        try:
            # LK_LOCK retries once a second and gives up after ten tries.
            msvcrt.locking(fd, msvcrt.LK_LOCK if wait else msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            if exc.errno in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                return False
            raise
        return True
    else:
        import fcntl

        try:
            fcntl.flock(fd, fcntl.LOCK_EX if wait else fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        except OSError as exc:
            if exc.errno in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK):
                return False
            raise
        return True


def _unlock_fd(fd: int) -> None:
    if sys.platform == "win32":
        import msvcrt

        os.lseek(fd, _WINDOWS_LOCK_OFFSET, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    else:
        import fcntl

        fcntl.flock(fd, fcntl.LOCK_UN)


@contextlib.contextmanager
def _file_lock(path: Path, *, wait: bool, base: Path | None) -> Iterator[bool]:
    _prepare_lock_folder(path, base)
    fd = _open_lock_file(path, create=True, base=base)
    owner_pid = os.getpid()
    locked = False
    try:
        locked = _try_lock_fd(fd, wait=wait)
        if locked:
            _HELD_LOCK_FDS.add(fd)
        yield locked
    finally:
        if os.getpid() == owner_pid:
            _HELD_LOCK_FDS.discard(fd)
            if locked:
                with contextlib.suppress(OSError):
                    _unlock_fd(fd)
            os.close(fd)


def try_file_lock(
    path: Path, *, base: Path | None = None
) -> contextlib.AbstractContextManager[bool]:
    """Hold a non-blocking OS lock without changing the contents of the lock file."""
    return _file_lock(path, wait=False, base=base)


def wait_for_file_lock(
    path: Path, *, base: Path | None = None
) -> contextlib.AbstractContextManager[bool]:
    """Wait for an OS lock on path without changing its contents; False when Windows gives up.

    On POSIX the wait lasts until the holder releases; on Windows about ten seconds.
    """
    return _file_lock(path, wait=True, base=base)


def _write_holder(fd: int, run_id: str) -> None:
    data = f"{run_id}\n".encode()
    os.lseek(fd, 0, os.SEEK_SET)
    os.ftruncate(fd, 0)
    view = memoryview(data)
    written = 0
    while written < len(data):
        written += os.write(fd, view[written:])
    os.fsync(fd)


def read_lock_holder(
    work_folder: Path, *, filename: str = LOCK_FILENAME, base: Path | None = None
) -> str | None:
    path = work_folder / filename
    try:
        fd = _open_lock_file(path, create=False, base=base)
    except OSError:
        return None
    try:
        with os.fdopen(fd, "rb") as handle:
            raw = handle.read(_MAX_LOCK_READ_BYTES)
    except OSError:
        return None
    try:
        text = raw.decode("utf-8").rstrip("\r\n")
    except UnicodeDecodeError:
        return None
    return text if is_run_id(text) else None


def run_lock_is_free(
    work_folder: Path, *, filename: str = LOCK_FILENAME, base: Path | None = None
) -> bool:
    path = work_folder / filename
    try:
        fd = _open_lock_file(path, create=False, base=base)
    except FileNotFoundError:
        return True
    except OSError:
        return False
    locked = False
    try:
        locked = _try_lock_fd(fd)
        return locked
    finally:
        if locked:
            with contextlib.suppress(OSError):
                _unlock_fd(fd)
        with contextlib.suppress(OSError):
            os.close(fd)


class RunLock:
    """Non-blocking OS file lock on <work_folder>/run.lock."""

    def __init__(
        self,
        work_folder: Path,
        run_id: str | None = None,
        *,
        filename: str = LOCK_FILENAME,
        base: Path | None = None,
    ) -> None:
        self._work_folder = work_folder
        self._path = work_folder / filename
        self._base = base
        self._default_run_id = run_id
        self._fd: int | None = None
        self._owner_pid: int | None = None
        self._acquired_run_id: str | None = None

    def acquire(self, run_id: str) -> None:
        if self._fd is not None and self._owner_pid == os.getpid():
            raise RunLockHeldError(self._acquired_run_id)
        _prepare_lock_folder(self._path, self._base)
        fd = _open_lock_file(self._path, create=True, base=self._base)
        locked = False
        try:
            locked = _try_lock_fd(fd)
            if not locked:
                os.close(fd)
                fd = -1
                raise RunLockHeldError(
                    read_lock_holder(self._work_folder, filename=self._path.name, base=self._base)
                )
            _write_holder(fd, run_id)
        except BaseException:
            if locked:
                with contextlib.suppress(OSError):
                    _unlock_fd(fd)
            if fd >= 0:
                with contextlib.suppress(OSError):
                    os.close(fd)
            raise
        self._fd = fd
        self._owner_pid = os.getpid()
        self._acquired_run_id = run_id
        _HELD_LOCK_FDS.add(fd)

    def release(self) -> None:
        fd = self._fd
        if fd is None:
            return
        self._fd = None
        self._acquired_run_id = None
        if self._owner_pid != os.getpid():
            # A forked child: the fork hook already closed its copy; the lock is the parent's.
            return
        _HELD_LOCK_FDS.discard(fd)
        try:
            with contextlib.suppress(OSError):
                os.lseek(fd, 0, os.SEEK_SET)
                os.ftruncate(fd, 0)
            with contextlib.suppress(OSError):
                _unlock_fd(fd)
        finally:
            with contextlib.suppress(OSError):
                os.close(fd)

    def __enter__(self) -> Self:
        if self._default_run_id is None:
            raise ValueError("RunLock requires run_id to be used as a context manager")
        self.acquire(self._default_run_id)
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        self.release()


class WorkRunLock(RunLock):
    """Keep new starts out while an owned pytest process takes the work-folder lock."""

    def __init__(self, work_folder: Path, run_id: str | None = None) -> None:
        super().__init__(work_folder, run_id)
        self._reservation = RunLock(work_folder, filename=RESERVATION_FILENAME)

    def acquire(self, run_id: str) -> None:
        self._reservation.acquire(run_id)
        try:
            super().acquire(run_id)
        except BaseException:
            self._reservation.release()
            raise

    def attach(self, run_id: str) -> None:
        if read_lock_holder(
            self._work_folder, filename=RESERVATION_FILENAME
        ) == run_id and not run_lock_is_free(self._work_folder, filename=RESERVATION_FILENAME):
            super().acquire(run_id)
        else:
            self.acquire(run_id)

    def hand_off(self) -> None:
        super().release()

    def release(self) -> None:
        super().release()
        self._reservation.release()
