"""Restoring the best usable backup from the output folder into a work folder without a database."""

from __future__ import annotations

import contextlib
import errno
import os
import re
import secrets
import sqlite3
import sys
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from sta_fw.backup_files import (
    _APPLICATION_ID_OFFSET,
    _STALE_TEMP_SECONDS,
    BackupError,
    _check_backups_folder,
    _foreign_backup_message,
    _header_field,
    _is_local_temp,
    _open_regular_file,
    _ordered_migrations,
    _os_error_detail,
    _read_sqlite_header,
    _reclaim_stale_temps,
    _remove_sqlite_temp,
    _safe_user_name,
    backup_name,
)
from sta_fw.database import (
    DatabaseError,
    Migration,
    check_database_files,
    connect_database,
    connect_readonly,
    database_path,
    ensure_database,
    has_table,
    owner_clash_message,
    project_application_id,
    read_project_owner,
    read_user_version,
    sidecar_paths,
)

_BACKUP_FILENAME_RE = re.compile(r"^[A-Za-z0-9-]+_[A-Za-z0-9-]+\.sqlite$")
_COPY_CHUNK_SIZE = 1024 * 1024
_REFUSED_CANDIDATE_REASON = "not a regular file with one name"
_LOCAL_STORAGE_SQLITE_CODES = frozenset(
    {sqlite3.SQLITE_FULL, sqlite3.SQLITE_IOERR, sqlite3.SQLITE_CANTOPEN}
)


@dataclass(frozen=True)
class RestoreResult:
    restored_from: str | None
    skipped: tuple[tuple[str, str], ...]


def _refuse_leftover_sidecars(db_path: Path) -> None:
    # SQLite would replay a stale log into a restored file installed under the same name.
    leftovers = sorted(p.name for p in sidecar_paths(db_path) if os.path.lexists(p))
    if leftovers:
        raise BackupError(
            f"The work folder has leftover database files ({', '.join(leftovers)}); "
            "remove them before restoring"
        )


def _is_local_storage_error(exc: sqlite3.Error) -> bool:
    code = getattr(exc, "sqlite_errorcode", None)
    return isinstance(code, int) and (code & 0xFF) in _LOCAL_STORAGE_SQLITE_CODES


def _local_staging_error(exc: OSError) -> BackupError:
    return BackupError(
        f"Could not stage the restored database in the work folder{_os_error_detail(exc)}"
    )


def _local_migration_error(detail: str) -> BackupError:
    return BackupError(f"Could not migrate the restored database in the work folder{detail}")


def _copy_regular_file_to_local(src: Path, dst: Path) -> bool:
    """Copy src to dst: OSError for the source, BackupError for the local side."""
    fd = _open_regular_file(src)
    if fd is None:
        return False
    try:
        reader = os.fdopen(fd, "rb")
    except BaseException:
        with contextlib.suppress(OSError):
            os.close(fd)
        raise
    with reader:
        try:
            writer = dst.open("xb")
        except OSError as exc:
            raise _local_staging_error(exc) from None
        try:
            while chunk := reader.read(_COPY_CHUNK_SIZE):
                try:
                    writer.write(chunk)
                except OSError as exc:
                    raise _local_staging_error(exc) from None
        finally:
            try:
                writer.close()
            except OSError as exc:
                raise _local_staging_error(exc) from None
    return True


def _list_backup_candidates(
    backups_folder: Path,
    *,
    user: str,
    machine: str,
) -> list[tuple[str, Path]]:
    _check_backups_folder(backups_folder)
    try:
        with os.scandir(backups_folder) as scandir_iter:
            entries = list(scandir_iter)
    except FileNotFoundError:
        return []
    except OSError as exc:
        raise BackupError(
            f"Could not read backups from the output folder{_os_error_detail(exc)}"
        ) from None

    candidates: list[tuple[str, int, Path]] = []
    for entry in entries:
        if _BACKUP_FILENAME_RE.fullmatch(entry.name) is None:
            continue
        try:
            mtime = entry.stat(follow_symlinks=False).st_mtime_ns
        except OSError:
            mtime = 0
        candidates.append((entry.name, mtime, Path(entry.path)))

    user_prefix = f"{_safe_user_name(user)}_"
    own_name = backup_name(user, machine)
    candidates.sort(
        key=lambda item: (
            0 if item[0].startswith(user_prefix) else 1,
            -item[1],
            0 if item[0] == own_name else 1,
            item[0],
        )
    )
    return [(name, path) for name, _mtime, path in candidates]


def restore_backup(
    work_folder: Path,
    backups_folder: Path,
    *,
    user: str,
    machine: str,
    migrations: Sequence[Migration] | None = None,
    project_name: str | None = None,
) -> RestoreResult:
    """Restore the best backup; with `project_name`, never one recorded for another project."""
    db_path = database_path(work_folder)
    if os.path.lexists(db_path):
        try:
            if check_database_files(db_path):
                raise BackupError("The work folder already has a database")
        except DatabaseError as exc:
            raise BackupError(str(exc)) from None

    candidates = _list_backup_candidates(backups_folder, user=user, machine=machine)
    if not candidates:
        return RestoreResult(restored_from=None, skipped=())
    _refuse_leftover_sidecars(db_path)

    ordered = _ordered_migrations(migrations)
    max_version = ordered[-1].version

    work_existed = work_folder.exists()
    try:
        work_folder.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise BackupError(
            f"Could not prepare the work folder for restore{_os_error_detail(exc)}"
        ) from None
    _reclaim_stale_temps(work_folder, _is_local_temp, older_than=time.time() - _STALE_TEMP_SECONDS)

    skipped: list[tuple[str, str]] = []
    other_owner: str | None = None
    foreign_backup: str | None = None
    own_id = None if project_name is None else project_application_id(project_name)
    for name, candidate_path in candidates:
        local_tmp = work_folder / f"restore-{secrets.token_hex(8)}.sqlite.tmp"
        try:
            if own_id is not None:
                # A fast first filter; the name in the database below is the authority.
                try:
                    header = _read_sqlite_header(candidate_path)
                except BackupError:
                    skipped.append((name, _REFUSED_CANDIDATE_REASON))
                    continue
                if header is not None and _header_field(header, _APPLICATION_ID_OFFSET) not in (
                    0,
                    own_id,
                ):
                    skipped.append((name, "made for another project"))
                    foreign_backup = foreign_backup or name
                    continue
            try:
                copied = _copy_regular_file_to_local(candidate_path, local_tmp)
            except OSError:
                skipped.append((name, "damaged"))
                continue
            if not copied:
                skipped.append((name, _REFUSED_CANDIDATE_REASON))
                continue

            try:
                size = local_tmp.stat().st_size
            except OSError as exc:
                raise _local_staging_error(exc) from None
            if size == 0:
                skipped.append((name, "empty"))
                continue

            try:
                with contextlib.closing(connect_readonly(local_tmp)) as conn:
                    check_rows = conn.execute("PRAGMA integrity_check").fetchall()
                    if len(check_rows) != 1 or str(check_rows[0][0]).lower() != "ok":
                        skipped.append((name, "damaged"))
                        continue
                    version = read_user_version(conn)
                    has_runs = has_table(conn, "runs")
                    owner = read_project_owner(conn)
            except sqlite3.Error:
                skipped.append((name, "damaged"))
                continue

            if version == 0:
                skipped.append((name, "empty"))
                continue
            if version < 0:
                skipped.append((name, "damaged"))
                continue
            if version > max_version:
                skipped.append((name, "made by a newer framework"))
                continue
            if not has_runs:
                skipped.append((name, "damaged"))
                continue
            if project_name is not None and owner is not None and owner != project_name:
                skipped.append((name, "made for another project"))
                other_owner = owner
                continue

            try:
                # A backup with no project name yet is claimed for this project here.
                ensure_database(local_tmp, migrations=ordered, project_name=project_name)
                # Flush any migration WAL frames into local_tmp before renaming the single file.
                with contextlib.closing(connect_database(local_tmp)) as conn:
                    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            except OSError as exc:
                raise _local_migration_error(_os_error_detail(exc)) from None
            except sqlite3.Error as exc:
                if _is_local_storage_error(exc):
                    raise _local_migration_error(f" ({exc})" if str(exc) else "") from None
                skipped.append((name, "damaged"))
                continue
            except DatabaseError:
                skipped.append((name, "damaged"))
                continue

            if db_path.exists() or db_path.is_symlink():
                raise BackupError("The work folder already has a database")
            _refuse_leftover_sidecars(db_path)
            try:
                _install_new_file(local_tmp, db_path)
            except FileExistsError:
                raise BackupError("The work folder already has a database") from None
            except OSError as exc:
                raise BackupError(
                    f"Could not place restored database in the work folder{_os_error_detail(exc)}"
                ) from None
            return RestoreResult(restored_from=name, skipped=tuple(skipped))
        finally:
            _remove_sqlite_temp(local_tmp)

    if not work_existed:
        with contextlib.suppress(OSError):
            work_folder.rmdir()
    if project_name is not None and other_owner is not None:
        raise BackupError(owner_clash_message(other_owner, project_name, what="The backup"))
    if project_name is not None and foreign_backup is not None:
        raise BackupError(
            _foreign_backup_message(
                foreign_backup,
                project_name,
                advice="rename the project, or set work_folder and output_folder for one of them",
            )
        )
    return RestoreResult(restored_from=None, skipped=tuple(skipped))


def _install_new_file(src: Path, dst: Path) -> None:
    """Give src the name dst only if dst does not exist; FileExistsError otherwise.

    A run that created the database meanwhile keeps it.
    """
    if sys.platform == "win32":
        # A Windows rename never replaces an existing file.
        os.rename(src, dst)
        return
    try:
        os.link(src, dst)
    except OSError as exc:
        if exc.errno not in (errno.EPERM, errno.ENOTSUP, errno.EOPNOTSUPP, errno.EMLINK):
            raise
        if os.path.lexists(dst):
            raise FileExistsError(errno.EEXIST, "The database already exists") from None
        # A POSIX rename can replace a concurrent database; copying exposes a partial one.
        raise BackupError(
            "Could not place restored database in the work folder: "
            "the filesystem does not support hard links"
        ) from None
    else:
        src.unlink(missing_ok=True)
