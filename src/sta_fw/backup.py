"""Consistent SQLite backup to the output folder and automatic restore on a fresh work folder."""

from __future__ import annotations

import contextlib
import errno
import os
import re
import secrets
import sqlite3
import sys
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

from sta_fw.backup_files import (
    _APPLICATION_ID_OFFSET,
    _STALE_TEMP_SECONDS,
    _USER_VERSION_OFFSET,
    BackupError,
    _check_backups_folder,
    _foreign_backup_message,
    _header_field,
    _is_local_temp,
    _ordered_migrations,
    _os_error_detail,
    _read_sqlite_header,
    _reclaim_stale_temps,
    _remove_sqlite_temp,
    backup_name,
)
from sta_fw.backup_restore import _list_backup_candidates, restore_backup
from sta_fw.database import (
    DatabaseError,
    check_database_files,
    connect_database,
    connect_readonly,
    database_path,
    ensure_database,
    has_table,
    project_application_id,
    read_user_version,
    write_transaction,
)
from sta_fw.files import copy_file_synced as _copy_file_synced
from sta_fw.folders import Folders, folder_problems
from sta_fw.masking import Masker
from sta_fw.runlock import wait_for_file_lock
from sta_fw.runs import current_machine, current_os_user

BACKUPS_DIRNAME = "backups"

_REMOTE_TEMP_SUFFIX_RE = re.compile(r"^\.tmp-[0-9a-f]{16}$")
_BACKUP_LOCK_FILENAME = "backup.lock"
_SNAPSHOT_DEADLINE_SECONDS = 60.0
_RESTORE_LOCK_DEADLINE_SECONDS = 300.0
BACKUP_WRITE_FALLBACK = "Could not write backup to the output folder"
BACKUP_RESTORE_FALLBACK = "Could not restore database from the output folder"


@dataclass(frozen=True)
class BackupOutcome:
    """What saving the backup did: the file written, or why it was skipped or failed."""

    path: Path | None = None
    skipped: str | None = None
    failed: str | None = None


def backup_error_detail(exc: BaseException, fallback: str) -> str:
    """A one-line, path-free reason for a failed backup or restore."""
    if isinstance(exc, OSError):
        return exc.strerror if exc.errno is not None and exc.strerror else fallback
    if isinstance(exc, BackupError | sqlite3.Error):
        return str(exc) or fallback
    return fallback


def _check_existing_backup(target: Path, max_version: int, project_name: str | None) -> None:
    """Keep a backup this one must not replace; an unreadable or unnamed one is replaced."""
    header = _read_sqlite_header(target)
    if header is None:
        return
    # A newer framework's backup could not be restored here, only lost.
    if _header_field(header, _USER_VERSION_OFFSET) > max_version:
        raise BackupError(
            f"The existing backup {target.name} was made by a newer framework; "
            "upgrade st-automation-fw to replace it"
        )
    owner_id = _header_field(header, _APPLICATION_ID_OFFSET)
    if project_name is not None and owner_id not in (0, project_application_id(project_name)):
        raise BackupError(
            _foreign_backup_message(
                target.name, project_name, advice="set output_folder for one of them"
            )
        )


def _sync_folder(folder: Path) -> None:
    """Flush a folder entry so a rename in it survives a crash; Windows has no such call."""
    if sys.platform != "win32":
        fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        except OSError as exc:
            # Some network file systems refuse fsync on a folder; the file itself is synced.
            if exc.errno not in (errno.EINVAL, errno.ENOTSUP, errno.EOPNOTSUPP, errno.EBADF):
                raise
        finally:
            os.close(fd)


def _snapshot(db_path: Path, local_tmp: Path, max_version: int, clock: Callable[[], float]) -> None:
    deadline = clock() + _SNAPSHOT_DEADLINE_SECONDS

    def give_up_when_late(status: int, remaining: int, total: int) -> None:
        del remaining, total
        # The online backup retries a locked source forever; raising here ends it.
        if status in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED) and clock() >= deadline:
            raise BackupError("The local database stayed locked; no backup was taken")

    try:
        with (
            contextlib.closing(connect_readonly(db_path)) as src,
            contextlib.closing(connect_database(local_tmp)) as dst,
        ):
            src.backup(dst, progress=give_up_when_late)
            journal_row = dst.execute("PRAGMA journal_mode = DELETE").fetchone()
            if journal_row is None or str(journal_row[0]).lower() != "delete":
                raise BackupError("Could not switch backup snapshot out of WAL mode")
            check_rows = dst.execute("PRAGMA integrity_check").fetchall()
            if len(check_rows) != 1 or str(check_rows[0][0]).lower() != "ok":
                raise BackupError("Backup snapshot failed integrity check")
            if not 1 <= read_user_version(dst) <= max_version or not has_table(dst, "runs"):
                raise BackupError("The local database holds no usable run history")
    except BackupError:
        raise
    except sqlite3.Error:
        raise BackupError("Could not snapshot the local database") from None
    except OSError as exc:
        raise BackupError(f"Could not write local backup snapshot{_os_error_detail(exc)}") from None


def write_backup(
    db_path: Path,
    backups_folder: Path,
    *,
    work_folder: Path,
    user: str,
    machine: str,
    project_name: str | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> Path:
    """Write this user's backup; with `project_name`, never over another project's backup."""
    try:
        check_database_files(db_path)
    except DatabaseError as exc:
        raise BackupError(str(exc)) from None
    if not db_path.is_file():
        raise BackupError("Local database does not exist")
    max_version = _ordered_migrations(None)[-1].version
    name = backup_name(user, machine)

    try:
        work_folder.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise BackupError(
            f"Could not prepare the work folder for backup{_os_error_detail(exc)}"
        ) from None

    with contextlib.ExitStack() as stack:
        try:
            locked = stack.enter_context(wait_for_file_lock(work_folder / _BACKUP_LOCK_FILENAME))
        except OSError as exc:
            raise BackupError(
                f"Could not lock the work folder for backup{_os_error_detail(exc)}"
            ) from None
        if not locked:
            raise BackupError("Another backup of this work folder is still running")
        # Held from snapshot to swap, so two backups at once never publish the older one last.
        return _write_backup_locked(
            db_path, backups_folder, work_folder, name, max_version, project_name, clock
        )


def _write_backup_locked(
    db_path: Path,
    backups_folder: Path,
    work_folder: Path,
    name: str,
    max_version: int,
    project_name: str | None,
    clock: Callable[[], float],
) -> Path:
    target = backups_folder / name
    _check_backups_folder(backups_folder)
    _check_existing_backup(target, max_version, project_name)
    older_than = time.time() - _STALE_TEMP_SECONDS
    _reclaim_stale_temps(work_folder, _is_local_temp, older_than=older_than)
    _reclaim_stale_temps(
        backups_folder,
        lambda entry: (
            entry.startswith(name)
            and _REMOTE_TEMP_SUFFIX_RE.fullmatch(entry[len(name) :]) is not None
        ),
        older_than=older_than,
    )

    token = secrets.token_hex(8)
    local_tmp = work_folder / f"backup-{token}.sqlite.tmp"
    remote_tmp = backups_folder / f"{name}.tmp-{token}"
    replaced = False
    try:
        _snapshot(db_path, local_tmp, max_version, clock)
        try:
            backups_folder.mkdir(parents=True, exist_ok=True)
            _copy_file_synced(local_tmp, remote_tmp, base=work_folder)
            os.replace(remote_tmp, target)
            replaced = True
            _sync_folder(backups_folder)
        except OSError as exc:
            raise BackupError(
                f"Could not write backup {name} to the output folder{_os_error_detail(exc)}"
            ) from None
    finally:
        _remove_sqlite_temp(local_tmp)
        if not replaced:
            with contextlib.suppress(OSError):
                remote_tmp.unlink()

    return target


def save_backup(
    db_path: Path,
    folders: Folders,
    project_root: Path,
    *,
    masker: Masker | None = None,
    environ: Mapping[str, str] = os.environ,
) -> BackupOutcome:
    """Writes this user's backup to the output folder; never raises, a failure is a short reason.

    Every reason is path-free, and masked with `masker` when one is given.
    """
    mask = (lambda text: text) if masker is None else masker.mask
    try:
        # The snapshot is made in the work folder, so a problem there blocks it as well.
        blocking = [
            problem.message
            for problem in folder_problems(folders, project_root, environ=environ)
            if problem.blocks_output or problem.blocks_work
        ]
        if blocking:
            return BackupOutcome(skipped=mask("; ".join(blocking)))
        path = write_backup(
            db_path,
            folders.output / BACKUPS_DIRNAME,
            work_folder=folders.work,
            user=current_os_user(),
            machine=current_machine(),
            project_name=folders.project_name,
        )
    except Exception as exc:
        return BackupOutcome(failed=mask(backup_error_detail(exc, BACKUP_WRITE_FALLBACK)))
    return BackupOutcome(path=path)


def backup_note(outcome: BackupOutcome) -> str | None:
    """The note a run shows when its backup was skipped or failed; None when it was written."""
    if outcome.skipped is not None:
        return f"Backup skipped: {outcome.skipped}"
    if outcome.failed is not None:
        return f"Backup failed: {outcome.failed}"
    return None


def save_run_backup(
    db_path: Path,
    run_id: str,
    folders: Folders,
    project_root: Path,
    *,
    masker: Masker | None = None,
    environ: Mapping[str, str] = os.environ,
) -> str | None:
    """Writes the backup after a run and keeps its masked note on the run's row; returns the note.

    Never raises. The note is cleared when the backup is written; when the history cannot take
    it, the returned note is the only report.
    """
    outcome = save_backup(db_path, folders, project_root, masker=masker, environ=environ)
    note = backup_note(outcome)
    if note is not None:
        note = (Masker(()) if masker is None else masker).mask(note)
    with contextlib.suppress(DatabaseError, OSError, sqlite3.Error):
        check_database_files(db_path)
        # Connecting would create a missing database.
        if db_path.is_file():
            with contextlib.closing(connect_database(db_path)) as conn, write_transaction(conn):
                conn.execute("UPDATE runs SET backup_note = ? WHERE run_id = ?", (note, run_id))
    return note


def restore_project_database(folders: Folders) -> None:
    """Restore existing history before callers create an empty database."""
    db_path = database_path(folders.work)
    try:
        if check_database_files(db_path):
            return
        backups_folder = folders.output / BACKUPS_DIRNAME
        user = current_os_user()
        machine = current_machine()
        if not folders.work.exists() and not _list_backup_candidates(
            backups_folder, user=user, machine=machine
        ):
            return
        deadline = time.monotonic() + _RESTORE_LOCK_DEADLINE_SECONDS
        lock_path = folders.work / _BACKUP_LOCK_FILENAME
        while True:
            with wait_for_file_lock(lock_path) as locked:
                if check_database_files(db_path):
                    return
                if not locked:
                    if time.monotonic() >= deadline:
                        raise BackupError(
                            "Another backup or restore of this work folder is still running"
                        )
                    continue
                try:
                    result = restore_backup(
                        folders.work,
                        backups_folder,
                        user=user,
                        machine=machine,
                        project_name=folders.project_name,
                    )
                    if result.restored_from is None and result.skipped:
                        raise BackupError("No usable database backup")
                except BackupError:
                    if not check_database_files(db_path):
                        raise
                return
    except DatabaseError as exc:
        raise BackupError(str(exc)) from None


def ensure_project_database(folders: Folders) -> Path:
    """Create or upgrade the work folder's database, restoring this project's backup first.

    The one way a database is created. When the restore fails, nothing is created and
    DatabaseError says why, so an empty history never replaces a good backup; every later call
    tries the restore again.
    """
    db_path = database_path(folders.work)
    if not check_database_files(db_path):
        try:
            restore_project_database(folders)
        except Exception as exc:
            reason = backup_error_detail(exc, BACKUP_RESTORE_FALLBACK)
            raise DatabaseError(f"Database restore failed: {reason}") from None
    ensure_database(db_path, project_name=folders.project_name)
    return db_path
