"""File reading and writing helpers shared across the package."""

from __future__ import annotations

import os
import shutil
import stat
import sys
import tempfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from io import BufferedReader, FileIO
from pathlib import Path
from typing import Literal

DEFAULT_MAX_FILE_BYTES = 5_000_000

type FileReadReason = Literal["missing", "not_a_file", "too_large", "unreadable"]


class FileReadError(Exception):
    def __init__(self, reason: FileReadReason, message: str) -> None:
        super().__init__(message)
        self.reason = reason


def read_bytes_bounded(path: Path, *, max_bytes: int = DEFAULT_MAX_FILE_BYTES) -> bytes:
    if max_bytes < 0:
        raise ValueError("max_bytes must not be negative")
    try:
        stat_result = path.stat()
    except FileNotFoundError:
        raise FileReadError("missing", "File not found") from None
    except OSError:
        raise FileReadError("unreadable", "File could not be read") from None
    if not stat.S_ISREG(stat_result.st_mode):
        raise FileReadError("not_a_file", "Path is not a regular file")
    if stat_result.st_size > max_bytes:
        raise FileReadError("too_large", f"File exceeds the {max_bytes}-byte size limit")
    try:
        # Read one byte past the limit in case the file grew after stat.
        with path.open("rb") as handle:
            raw = handle.read(max_bytes + 1)
    except FileNotFoundError:
        raise FileReadError("missing", "File not found") from None
    except OSError:
        raise FileReadError("unreadable", "File could not be read") from None
    if len(raw) > max_bytes:
        raise FileReadError("too_large", f"File exceeds the {max_bytes}-byte size limit")
    return raw


def write_bytes_atomic(path: Path, data: bytes) -> None:
    # The temp file sits next to the target so os.replace stays on one filesystem.
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.stem}-", suffix=".tmp", dir=path.parent)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        os.replace(tmp_path, path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def copy_file_synced(src: Path, dst: Path, *, base: Path) -> None:
    """Copy to a new file and flush its contents before returning; `base` as in `open_verified`."""
    with open_unlinked_file(src, base=base) as reader, dst.open("xb") as writer:
        shutil.copyfileobj(reader, writer)
        writer.flush()
        os.fsync(writer.fileno())


class PathOutsideBaseError(OSError):
    """Raised when a target path resolves outside its allowed base folder."""


def is_link_or_reparse(info: os.stat_result) -> bool:
    attributes = getattr(info, "st_file_attributes", 0)
    return stat.S_ISLNK(info.st_mode) or bool(attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def check_unlinked_path(base: Path, path: Path) -> None:
    """Refuse links below an established base, including dangling links."""
    try:
        relative = path.relative_to(base)
    except ValueError:
        raise PathOutsideBaseError("Path leaves its allowed folder") from None
    if ".." in relative.parts:
        raise PathOutsideBaseError("Path leaves its allowed folder")
    current = base
    for part in relative.parts:
        current /= part
        try:
            info = current.lstat()
        except FileNotFoundError:
            return
        if is_link_or_reparse(info):
            raise PathOutsideBaseError("Path contains a link or reparse point")


def check_regular_file(info: os.stat_result) -> None:
    if is_link_or_reparse(info) or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise PathOutsideBaseError("Expected a regular file without links")


def open_verified(path: Path, *, base: Path, write: bool = False, create: bool = False) -> int:
    """Open a regular file with one name and return its descriptor; PathOutsideBaseError if not.

    The file must not be a link, a reparse point or a second hard link, and every folder between
    `base` and the file must not be a link or reparse point, before and after the open. `base` is
    the framework folder the path starts from (a work or output folder, which `resolve_folders`
    made canonical); the user's folders above it are not checked. The file opened must be the one
    checked. With `create`, a missing file is created for this user only. POSIX opens never follow
    a link or block on a FIFO.
    """
    path = path.absolute()
    root = base.absolute()
    check_unlinked_path(root, path.parent)
    try:
        before: os.stat_result | None = path.lstat()
    except FileNotFoundError:
        if not create:
            raise
        before = None
    if before is not None:
        check_regular_file(before)
    flags = os.O_RDWR if write else os.O_RDONLY
    if sys.platform == "win32":
        flags |= os.O_BINARY
    else:
        flags |= os.O_NOFOLLOW | os.O_NONBLOCK
    if before is None:
        try:
            fd = os.open(path, flags | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            return open_verified(path, base=base, write=write)
    else:
        fd = os.open(path, flags)
    try:
        opened = os.fstat(fd)
        check_regular_file(opened)
        check_unlinked_path(root, path.parent)
        after = path.lstat()
        check_regular_file(after)
        if not os.path.samestat(opened, after) or (
            before is not None and not os.path.samestat(before, opened)
        ):
            raise PathOutsideBaseError("File changed while it was opened")
    except BaseException:
        os.close(fd)
        raise
    return fd


@contextmanager
def open_unlinked_file(path: Path, *, base: Path) -> Iterator[BufferedReader[FileIO]]:
    """Open a regular file for reading under the rules of `open_verified`."""
    fd = open_verified(path, base=base)
    with BufferedReader(FileIO(fd, "rb")) as stream:
        yield stream


def read_unlinked_bounded(base: Path, relative: Path, *, max_bytes: int) -> bytes:
    """A file below `base`, read under the rules of `open_verified` (no link, no second hard
    link, not swapped while opened), at most `max_bytes`. FileReadError when it is larger."""
    with open_unlinked_file(unlinked_file(base, relative), base=base) as stream:
        data = stream.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise FileReadError("too_large", "File is too large")
    return data


def unlinked_file(base: Path, relative: Path) -> Path:
    """Check every component below a trusted base and return the exact file path."""
    if relative.anchor or not relative.parts or ".." in relative.parts:
        raise PathOutsideBaseError("File path leaves its allowed folder")
    current = base
    for component in relative.parts[:-1]:
        current /= component
        info = current.lstat()
        if is_link_or_reparse(info) or not stat.S_ISDIR(info.st_mode):
            raise PathOutsideBaseError("A directory in the file path is redirected or unavailable")
    path = current / relative.name
    info = path.lstat()
    if is_link_or_reparse(info):
        raise PathOutsideBaseError("The file is a link or reparse point")
    if not stat.S_ISREG(info.st_mode):
        raise FileNotFoundError("File is missing")
    return path


def _prepare_write_inside(target: Path, base: Path) -> Path:
    try:
        rel = target.relative_to(base)
    except ValueError:
        raise PathOutsideBaseError("Target path leaves the allowed folder") from None
    if not rel.parts or ".." in rel.parts:
        raise PathOutsideBaseError("Target path leaves the allowed folder")

    base.mkdir(parents=True, exist_ok=True)
    try:
        resolved_base = base.resolve(strict=True)
    except OSError, RuntimeError:
        raise PathOutsideBaseError("Base folder cannot be resolved") from None
    if not resolved_base.is_dir():
        raise PathOutsideBaseError("Base path is not a folder")

    current = resolved_base
    for part in rel.parts[:-1]:
        candidate = current / part
        if candidate.is_symlink() or candidate.is_junction():
            try:
                resolved_dir = candidate.resolve(strict=True)
            except OSError, RuntimeError:
                raise PathOutsideBaseError("Target folder leaves the allowed folder") from None
        else:
            candidate.mkdir(exist_ok=True)
            try:
                resolved_dir = candidate.resolve(strict=True)
            except OSError, RuntimeError:
                raise PathOutsideBaseError("Target folder cannot be resolved") from None
        if not resolved_dir.is_relative_to(resolved_base) or not resolved_dir.is_dir():
            raise PathOutsideBaseError("Target folder leaves the allowed folder")
        current = resolved_dir

    final_target = current / rel.parts[-1]
    if final_target.is_symlink() or final_target.is_junction() or final_target.exists():
        try:
            resolved_target = final_target.resolve(strict=True)
        except OSError, RuntimeError:
            raise PathOutsideBaseError("Target path leaves the allowed folder") from None
        if not resolved_target.is_relative_to(resolved_base) or resolved_target.is_dir():
            raise PathOutsideBaseError("Target path leaves the allowed folder")
        return resolved_target

    try:
        resolved_target = final_target.resolve(strict=False)
    except OSError, RuntimeError:
        raise PathOutsideBaseError("Target path cannot be resolved") from None
    if not resolved_target.is_relative_to(resolved_base):
        raise PathOutsideBaseError("Target path leaves the allowed folder")
    return resolved_target


def write_inside(target: Path, base: Path, writer: Callable[[Path], object]) -> Path:
    """Create missing folders inside base, refuse paths leaving base, then run writer."""
    safe_target = _prepare_write_inside(target, base)
    writer(safe_target)
    return safe_target
