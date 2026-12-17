from __future__ import annotations

import os
from pathlib import Path

import pytest

from sta_fw.runlock import (
    LOCK_FILENAME,
    RunLock,
    RunLockHeldError,
    read_lock_holder,
    run_lock_is_free,
    try_file_lock,
    wait_for_file_lock,
)

_RUN_1 = "20261216T101500Z_HOST_abc123"
_RUN_2 = "20261216T101600Z_HOST_def456"


def test_acquire_release_and_reacquire(tmp_path: Path) -> None:
    work = tmp_path / "missing_work"
    assert run_lock_is_free(work)
    assert not work.exists()

    lock = RunLock(work)
    lock.acquire(_RUN_1)
    assert (work / LOCK_FILENAME).is_file()
    assert read_lock_holder(work) == _RUN_1
    assert not run_lock_is_free(work)

    lock.release()
    assert run_lock_is_free(work)
    assert read_lock_holder(work) is None

    lock.acquire(_RUN_2)
    assert read_lock_holder(work) == _RUN_2
    assert not run_lock_is_free(work)

    lock.release()
    assert run_lock_is_free(work)
    assert read_lock_holder(work) is None


def test_second_lock_in_same_process_raises_with_holder(tmp_path: Path) -> None:
    first = RunLock(tmp_path)
    second = RunLock(tmp_path)
    first.acquire(_RUN_1)
    try:
        with pytest.raises(RunLockHeldError) as exc_info:
            second.acquire(_RUN_2)
        assert exc_info.value.holder == _RUN_1
        assert _RUN_1 in str(exc_info.value)
        assert str(tmp_path) not in str(exc_info.value)
        assert read_lock_holder(tmp_path) == _RUN_1
    finally:
        first.release()
        second.release()

    second.acquire(_RUN_2)
    try:
        assert read_lock_holder(tmp_path) == _RUN_2
    finally:
        second.release()


def test_acquire_twice_on_same_instance_raises_without_releasing(tmp_path: Path) -> None:
    lock = RunLock(tmp_path)
    lock.acquire(_RUN_1)
    try:
        with pytest.raises(RunLockHeldError) as exc_info:
            lock.acquire(_RUN_2)
        assert exc_info.value.holder == _RUN_1
        assert not run_lock_is_free(tmp_path)
        assert read_lock_holder(tmp_path) == _RUN_1
    finally:
        lock.release()
    assert run_lock_is_free(tmp_path)


def test_release_is_idempotent(tmp_path: Path) -> None:
    lock = RunLock(tmp_path)
    lock.release()

    lock.acquire(_RUN_1)
    lock.release()
    lock.release()
    assert run_lock_is_free(tmp_path)


def test_context_manager_acquires_and_releases_on_normal_and_error_exit(tmp_path: Path) -> None:
    with RunLock(tmp_path, _RUN_1) as lock:
        assert isinstance(lock, RunLock)
        assert read_lock_holder(tmp_path) == _RUN_1
        assert not run_lock_is_free(tmp_path)

    assert run_lock_is_free(tmp_path)
    assert read_lock_holder(tmp_path) is None

    def _raise_inside_lock() -> None:
        with RunLock(tmp_path, _RUN_2):
            assert read_lock_holder(tmp_path) == _RUN_2
            raise RuntimeError("boom")

    with pytest.raises(RuntimeError, match="boom"):
        _raise_inside_lock()

    assert run_lock_is_free(tmp_path)
    assert read_lock_holder(tmp_path) is None


def test_context_manager_without_run_id_raises_value_error(tmp_path: Path) -> None:
    lock = RunLock(tmp_path)
    with pytest.raises(ValueError, match="run_id"):
        lock.__enter__()
    assert run_lock_is_free(tmp_path)


def test_lock_descriptor_is_not_inheritable(tmp_path: Path) -> None:
    lock = RunLock(tmp_path)
    lock.acquire(_RUN_1)
    try:
        assert lock._fd is not None
        assert os.get_inheritable(lock._fd) is False
    finally:
        lock.release()


def test_read_lock_holder_on_missing_and_empty_and_valid_files(tmp_path: Path) -> None:
    missing_dir = tmp_path / "does_not_exist"
    assert read_lock_holder(missing_dir) is None
    assert read_lock_holder(tmp_path) is None

    lock_file = tmp_path / LOCK_FILENAME
    lock_file.write_bytes(b"")
    assert read_lock_holder(tmp_path) is None

    lock_file.write_bytes(f"{_RUN_1}\n".encode())
    assert read_lock_holder(tmp_path) == _RUN_1

    lock_file.write_bytes(f"{_RUN_2}\r\n".encode())
    assert read_lock_holder(tmp_path) == _RUN_2


@pytest.mark.parametrize(
    "raw_bytes",
    [
        b"not a run id\n",
        b"20261216T101500Z_HOST_ABC123\n",
        b"20261216T101500Z_HOST_abc123\nextra\n",
        b"  20261216T101500Z_HOST_abc123  \n",
        b"\xff\xfe\x00invalid",
        b"../20261216T101500Z_HOST_abc123\n",
    ],
    ids=[
        "plain-garbage",
        "uppercase-suffix",
        "multiple-lines",
        "surrounding-spaces",
        "invalid-utf8",
        "path-prefix",
    ],
)
def test_read_lock_holder_rejects_garbage(tmp_path: Path, raw_bytes: bytes) -> None:
    (tmp_path / LOCK_FILENAME).write_bytes(raw_bytes)
    assert read_lock_holder(tmp_path) is None


def test_run_lock_held_default_message_when_holder_unknown() -> None:
    exc = RunLockHeldError(None)
    assert exc.holder is None
    assert "unknown run" in str(exc)


def test_linked_lock_file_is_refused_and_its_target_left_alone(tmp_path: Path) -> None:
    work = tmp_path / "work"
    work.mkdir()
    target = tmp_path / "precious.txt"
    target.write_bytes(b"keep me")
    try:
        (work / LOCK_FILENAME).symlink_to(target)
    except OSError:
        pytest.skip("creating a symbolic link needs a privilege this account lacks")

    with pytest.raises(OSError, match="regular file"):
        RunLock(work).acquire(_RUN_1)

    assert target.read_bytes() == b"keep me"
    assert read_lock_holder(work) is None
    assert not run_lock_is_free(work)


def _linked_folder(tmp_path: Path) -> tuple[Path, Path]:
    (real := tmp_path / "real").mkdir()
    linked = tmp_path / "linked"
    try:
        linked.symlink_to(real, target_is_directory=True)
    except OSError:
        pytest.skip("creating a symbolic link needs a privilege this account lacks")
    return real, linked


def test_lock_below_its_base_through_a_linked_folder_is_refused_and_creates_nothing(
    tmp_path: Path,
) -> None:
    # As <work>/runs planted as a link: the lock and every folder above it stay where they were.
    real, _ = _linked_folder(tmp_path)
    work = tmp_path / "work"
    work.mkdir()
    (work / "runs").symlink_to(real, target_is_directory=True)

    with pytest.raises(OSError, match="link or reparse point"):
        RunLock(work / "runs" / "2026-12" / _RUN_1, base=work).acquire(_RUN_1)
    with (
        pytest.raises(OSError, match="link or reparse point"),
        wait_for_file_lock(work / "runs" / "backup.lock", base=work),
    ):
        pass
    with (
        pytest.raises(OSError, match="link or reparse point"),
        try_file_lock(work / "runs" / "publish.lock", base=work),
    ):
        pass
    assert not run_lock_is_free(work / "runs", base=work)
    assert list(real.iterdir()) == []


def test_folders_above_the_base_are_not_checked(tmp_path: Path) -> None:
    # A linked parent is the user's layout (macOS /tmp, a linked /home); resolve_folders follows it.
    real, linked = _linked_folder(tmp_path)
    work = linked / "work"

    lock = RunLock(work / "runs" / "2026-12" / _RUN_1, base=work)
    lock.acquire(_RUN_1)
    try:
        assert read_lock_holder(real / "work" / "runs" / "2026-12" / _RUN_1) == _RUN_1
    finally:
        lock.release()
    with wait_for_file_lock(work / "backup.lock") as locked:
        assert locked


def test_hard_linked_lock_file_is_refused_by_every_lock(tmp_path: Path) -> None:
    work = tmp_path / "work"
    work.mkdir()
    for name in (LOCK_FILENAME, "backup.lock", "publish.lock"):
        (work / name).write_bytes(b"")
        try:
            os.link(work / name, tmp_path / f"second-{name}")
        except OSError:
            pytest.skip("this file system has no hard links")

    with pytest.raises(OSError, match="without links"):
        RunLock(work).acquire(_RUN_1)
    with pytest.raises(OSError, match="without links"), wait_for_file_lock(work / "backup.lock"):
        pass
    with pytest.raises(OSError, match="without links"), try_file_lock(work / "publish.lock"):
        pass
