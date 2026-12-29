"""Backup file names and errors, and the file and SQLite header helpers backup and restore share."""

from __future__ import annotations

import contextlib
import errno
import os
import re
import stat
from collections.abc import Callable, Sequence
from pathlib import Path

from sta_fw.database import (
    SIDECAR_SUFFIXES,
    DatabaseError,
    Migration,
    load_migrations,
    sidecar_paths,
)
from sta_fw.files import (
    PathOutsideBaseError,
    check_unlinked_path,
    is_link_or_reparse,
    open_verified,
)
from sta_fw.runs import safe_machine_name, safe_name_part

_LOCAL_TEMP_RE = re.compile(
    r"^(?:backup|restore)-[0-9a-f]{16}\.sqlite\.tmp(?:"
    + "|".join(re.escape(suffix) for suffix in SIDECAR_SUFFIXES)
    + ")?$"
)
_STALE_TEMP_SECONDS = 24 * 60 * 60
_SQLITE_HEADER = b"SQLite format 3\x00"
_SQLITE_HEADER_LEN = 100
_USER_VERSION_OFFSET = 60
_APPLICATION_ID_OFFSET = 68


class BackupError(Exception):
    """Raised when backing up or restoring the local SQLite database fails."""


def _safe_user_name(name: str) -> str:
    return safe_name_part(name, fallback="user")


def backup_name(user: str, machine: str) -> str:
    return f"{_safe_user_name(user)}_{safe_machine_name(machine)}.sqlite"


def _os_error_detail(exc: OSError) -> str:
    if exc.errno is not None and exc.strerror:
        return f" ({exc.strerror})"
    return ""


def _ordered_migrations(migrations: Sequence[Migration] | None) -> list[Migration]:
    try:
        ordered = (
            load_migrations()
            if migrations is None
            else sorted(migrations, key=lambda item: item.version)
        )
    except DatabaseError as exc:
        raise BackupError(str(exc)) from None
    if not ordered:
        raise BackupError("No schema migration files found")
    return ordered


def _remove_sqlite_temp(path: Path) -> None:
    for candidate in (path, *sidecar_paths(path)):
        with contextlib.suppress(OSError):
            candidate.unlink()


def _open_regular_file(path: Path) -> int | None:
    """A read descriptor for a backup file, or None when it is not a regular file with one name.

    Raises OSError when the file cannot be read. The backups folder is checked by its caller.
    OneDrive files, online-only placeholders included, show Python neither a reparse point nor a
    second hard link, so this strict rule still opens them.
    """
    try:
        return open_verified(path, base=path.parent)
    except PathOutsideBaseError:
        return None
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            return None
        raise


def _check_backups_folder(folder: Path) -> None:
    # `folder` is <output>/<project>/backups; the output folder is canonical (resolve_folders),
    # so the project's folder and the backups folder are the ones to check.
    folder = folder.absolute()
    try:
        check_unlinked_path(folder.parent.parent, folder.parent)
        project_info = folder.parent.lstat()
    except PathOutsideBaseError:
        raise BackupError("The project's output folder must be a folder, not a link") from None
    except FileNotFoundError:
        return
    if not stat.S_ISDIR(project_info.st_mode):
        # Below a file Windows answers "not found" and POSIX "not a directory"; neither may read
        # as "no backup", or a fresh history could replace a good backup later.
        raise BackupError("The project's output folder must be a folder, not a file")
    try:
        info = folder.lstat()
    except FileNotFoundError:
        return
    if is_link_or_reparse(info) or not stat.S_ISDIR(info.st_mode):
        raise BackupError("The backups folder must be a folder, not a link or a file")


def _header_field(header: bytes, offset: int) -> int:
    return int.from_bytes(header[offset : offset + 4], "big", signed=True)


def _read_sqlite_header(path: Path) -> bytes | None:
    """The SQLite header of a backup file, read without opening it as a database.

    None when the file is missing, unreadable or not a database; BackupError for a link. A backup
    is one file, never WAL, so its header holds its user_version and application_id.
    """
    try:
        fd = _open_regular_file(path)
    except OSError:
        return None
    if fd is None:
        raise BackupError(f"The backup {path.name} is a link or not a file")
    with os.fdopen(fd, "rb") as handle:
        header = handle.read(_SQLITE_HEADER_LEN)
    if len(header) != _SQLITE_HEADER_LEN or not header.startswith(_SQLITE_HEADER):
        return None
    return header


def _foreign_backup_message(name: str, project_name: str, *, advice: str) -> str:
    # The header holds only a hash, so the other project cannot be named.
    return (
        f"The backup {name} belongs to another project with the same folder name, not "
        f"'{project_name}'; {advice}"
    )


def _reclaim_stale_temps(
    folder: Path, is_temp: Callable[[str], bool], *, older_than: float
) -> None:
    """Remove temporary files a killed backup or restore left behind."""
    try:
        with os.scandir(folder) as entries:
            stale = [
                Path(entry.path)
                for entry in entries
                if is_temp(entry.name)
                and entry.is_file(follow_symlinks=False)
                and entry.stat(follow_symlinks=False).st_mtime < older_than
            ]
    except OSError:
        return
    for path in stale:
        with contextlib.suppress(OSError):
            path.unlink()


def _is_local_temp(name: str) -> bool:
    return _LOCAL_TEMP_RE.fullmatch(name) is not None
