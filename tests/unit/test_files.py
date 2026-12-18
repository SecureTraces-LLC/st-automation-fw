from __future__ import annotations

import os
import stat
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from sta_fw.files import (
    DEFAULT_MAX_FILE_BYTES,
    FileReadError,
    PathOutsideBaseError,
    open_unlinked_file,
    open_verified,
    read_bytes_bounded,
    read_unlinked_bounded,
    write_bytes_atomic,
)


def test_writes_bytes_and_creates_missing_folder(tmp_path: Path) -> None:
    target = tmp_path / "sub" / "out.json"

    write_bytes_atomic(target, "naïve\nline".encode())

    assert target.read_bytes() == "naïve\nline".encode()
    assert [p.name for p in target.parent.iterdir()] == ["out.json"]


def test_replaces_existing_file(tmp_path: Path) -> None:
    target = tmp_path / "out.json"
    target.write_text("old", encoding="utf-8")

    write_bytes_atomic(target, b"new")

    assert target.read_text(encoding="utf-8") == "new"


def test_failure_before_replace_keeps_old_file_and_leaves_no_temp_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "out.json"
    target.write_text("old", encoding="utf-8")

    def boom(src: object, dst: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", boom)

    with pytest.raises(OSError, match="disk full"):
        write_bytes_atomic(target, b"new")

    assert target.read_text(encoding="utf-8") == "old"
    assert [p.name for p in tmp_path.iterdir()] == ["out.json"]


def test_failure_while_writing_leaves_no_temp_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "out.json"

    def boom(fd: int, mode: str) -> None:
        os.close(fd)
        raise OSError("no handle")

    monkeypatch.setattr(os, "fdopen", boom)

    with pytest.raises(OSError, match="no handle"):
        write_bytes_atomic(target, b"new")

    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize(
    ("payload", "limit"),
    [
        (b"", 10),
        (b"hello", 10),
        (b"hello", 5),
    ],
    ids=["empty", "under-limit", "exact-limit"],
)
def test_read_bytes_bounded_reads_regular_file_within_limit(
    tmp_path: Path, payload: bytes, limit: int
) -> None:
    target = tmp_path / "data.bin"
    target.write_bytes(payload)

    assert read_bytes_bounded(target, max_bytes=limit) == payload


def test_read_bytes_bounded_uses_default_five_mb_limit(tmp_path: Path) -> None:
    assert DEFAULT_MAX_FILE_BYTES == 5_000_000
    target = tmp_path / "small.bin"
    target.write_bytes(b"ok")

    assert read_bytes_bounded(target) == b"ok"


def test_read_bytes_bounded_missing_raises_missing_reason(tmp_path: Path) -> None:
    with pytest.raises(FileReadError) as exc_info:
        read_bytes_bounded(tmp_path / "missing.bin", max_bytes=100)

    assert exc_info.value.reason == "missing"


def test_read_bytes_bounded_directory_raises_not_a_file_reason(tmp_path: Path) -> None:
    with pytest.raises(FileReadError) as exc_info:
        read_bytes_bounded(tmp_path, max_bytes=100)

    assert exc_info.value.reason == "not_a_file"


def test_read_bytes_bounded_over_limit_raises_too_large_without_leaking(tmp_path: Path) -> None:
    sentinel = b"SENTINEL_BOUNDED_SECRET"
    target = tmp_path / "big.bin"
    target.write_bytes(sentinel * 4)

    with pytest.raises(FileReadError) as exc_info:
        read_bytes_bounded(target, max_bytes=16)

    assert exc_info.value.reason == "too_large"
    assert sentinel.decode("ascii") not in str(exc_info.value)


def test_read_bytes_bounded_detects_growth_after_stat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "growing.bin"
    target.write_bytes(b"0123456789abcdef")

    def _stale_stat(self: Path, *, follow_symlinks: bool = True) -> object:
        del self, follow_symlinks
        return SimpleNamespace(st_mode=stat.S_IFREG | 0o644, st_size=4)

    monkeypatch.setattr(Path, "stat", _stale_stat)

    with pytest.raises(FileReadError) as exc_info:
        read_bytes_bounded(target, max_bytes=8)

    assert exc_info.value.reason == "too_large"


def test_read_bytes_bounded_oserror_raises_unreadable_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "locked.bin"
    target.write_bytes(b"data")

    def _fail_open(self: Path, *args: object, **kwargs: object) -> object:
        del self, args, kwargs
        raise PermissionError("denied")

    monkeypatch.setattr(Path, "open", _fail_open)

    with pytest.raises(FileReadError) as exc_info:
        read_bytes_bounded(target, max_bytes=100)

    assert exc_info.value.reason == "unreadable"


def _hard_link(source: Path, target: Path) -> None:
    try:
        os.link(source, target)
    except OSError:
        pytest.skip("this file system has no hard links")


def _symlink(link: Path, target: Path, *, folder: bool = False) -> None:
    try:
        link.symlink_to(target, target_is_directory=folder)
    except OSError:
        pytest.skip("creating a symbolic link needs a privilege this account lacks")


def test_open_verified_reads_a_regular_file(tmp_path: Path) -> None:
    (path := tmp_path / "file.txt").write_bytes(b"content")
    with open_unlinked_file(path, base=tmp_path) as stream:
        assert stream.read() == b"content"


@pytest.mark.parametrize("write", [False, True], ids=["read", "write"])
def test_open_verified_refuses_a_second_hard_link(tmp_path: Path, write: bool) -> None:
    (path := tmp_path / "file.txt").write_bytes(b"content")
    _hard_link(path, tmp_path / "other-name.txt")
    with pytest.raises(PathOutsideBaseError, match="without links"):
        open_verified(path, base=tmp_path, write=write)


def test_open_verified_refuses_a_symbolic_link(tmp_path: Path) -> None:
    (target := tmp_path / "target.txt").write_bytes(b"keep me")
    _symlink(link := tmp_path / "link.txt", target)
    with pytest.raises(PathOutsideBaseError):
        open_verified(link, base=tmp_path, write=True, create=True)
    assert target.read_bytes() == b"keep me"


def test_open_verified_refuses_a_linked_folder_below_base(tmp_path: Path) -> None:
    (real := tmp_path / "real").mkdir()
    (real / "file.txt").write_bytes(b"content")
    _symlink(tmp_path / "linked", real, folder=True)
    with pytest.raises(PathOutsideBaseError, match="link or reparse point"):
        open_verified(tmp_path / "linked" / "file.txt", base=tmp_path)


def test_open_verified_trusts_folders_at_and_above_base(tmp_path: Path) -> None:
    (real := tmp_path / "real").mkdir()
    (real / "file.txt").write_bytes(b"content")
    _symlink(linked := tmp_path / "linked", real, folder=True)
    fd = open_verified(linked / "file.txt", base=linked)
    with os.fdopen(fd, "rb") as stream:
        assert stream.read() == b"content"


def test_open_verified_creates_a_missing_file_for_this_user_only(tmp_path: Path) -> None:
    path = tmp_path / "new.lock"
    os.close(open_verified(path, base=tmp_path, write=True, create=True))
    assert path.is_file()
    if sys.platform != "win32":
        assert stat.S_IMODE(path.stat().st_mode) & 0o077 == 0


def test_open_verified_without_create_raises_for_a_missing_file(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        open_verified(tmp_path / "missing.txt", base=tmp_path)


def test_open_verified_refuses_a_file_swapped_during_the_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (path := tmp_path / "file.txt").write_bytes(b"first")
    (other := tmp_path / "other.txt").write_bytes(b"second")
    real_open = os.open

    def swap_then_open(target: object, flags: int, mode: int = 0o777) -> int:
        # Swapped after the check and before the open; Windows refuses to rename an open file.
        path.rename(tmp_path / "moved.txt")
        other.rename(path)
        return real_open(target, flags, mode)  # type: ignore[arg-type]

    monkeypatch.setattr(os, "open", swap_then_open)
    with pytest.raises(PathOutsideBaseError, match="changed while it was opened"):
        open_verified(path, base=tmp_path)


def test_read_unlinked_bounded_reads_a_regular_file_up_to_the_limit(tmp_path: Path) -> None:
    (tmp_path / "file.bin").write_bytes(b"12345")

    assert read_unlinked_bounded(tmp_path, Path("file.bin"), max_bytes=5) == b"12345"


def test_read_unlinked_bounded_refuses_a_file_over_the_limit_without_leaking(
    tmp_path: Path,
) -> None:
    (tmp_path / "file.bin").write_bytes(b"123456")

    with pytest.raises(FileReadError) as exc_info:
        read_unlinked_bounded(tmp_path, Path("file.bin"), max_bytes=5)

    assert exc_info.value.reason == "too_large"
    assert str(tmp_path) not in str(exc_info.value)


def test_read_unlinked_bounded_refuses_a_symbolic_link(tmp_path: Path) -> None:
    (target := tmp_path / "target.bin").write_bytes(b"data")
    _symlink(tmp_path / "link.bin", target)

    with pytest.raises(PathOutsideBaseError):
        read_unlinked_bounded(tmp_path, Path("link.bin"), max_bytes=100)


def test_read_unlinked_bounded_refuses_a_second_hard_link(tmp_path: Path) -> None:
    (path := tmp_path / "file.bin").write_bytes(b"data")
    _hard_link(path, tmp_path / "other-name.bin")

    with pytest.raises(PathOutsideBaseError, match="without links"):
        read_unlinked_bounded(tmp_path, Path("file.bin"), max_bytes=100)
