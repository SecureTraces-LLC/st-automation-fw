"""Consistent SQLite backup to the output folder and automatic restore on a fresh work folder."""

from __future__ import annotations

import contextlib
import errno
import os
import re
import secrets
import sqlite3
import stat
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from sta_fw.database import (
    SIDECAR_SUFFIXES,
    DatabaseError,
    Migration,
    check_database_files,
    connect_database,
    connect_readonly,
    database_path,
    ensure_database,
    has_table,
    load_migrations,
    owner_clash_message,
    project_application_id,
    read_project_owner,
    read_user_version,
    sidecar_paths,
    write_transaction,
)
from sta_fw.files import (
    PathOutsideBaseError,
    check_unlinked_path,
    is_link_or_reparse,
    open_verified,
)
from sta_fw.files import copy_file_synced as _copy_file_synced
from sta_fw.folders import Folders, folder_problems
from sta_fw.masking import Masker
from sta_fw.runlock import wait_for_file_lock
from sta_fw.runs import current_machine, current_os_user, safe_machine_name, safe_name_part

BACKUPS_DIRNAME = "backups"

_BACKUP_FILENAME_RE = re.compile(r"^[A-Za-z0-9-]+_[A-Za-z0-9-]+\.sqlite$")
_LOCAL_TEMP_RE = re.compile(
    r"^(?:backup|restore)-[0-9a-f]{16}\.sqlite\.tmp(?:"
    + "|".join(re.escape(suffix) for suffix in SIDECAR_SUFFIXES)
    + ")?$"
)
_REMOTE_TEMP_SUFFIX_RE = re.compile(r"^\.tmp-[0-9a-f]{16}$")
_STALE_TEMP_SECONDS = 24 * 60 * 60
_BACKUP_LOCK_FILENAME = "backup.lock"
_SNAPSHOT_DEADLINE_SECONDS = 60.0
_RESTORE_LOCK_DEADLINE_SECONDS = 300.0
_SQLITE_HEADER = b"SQLite format 3\x00"
_SQLITE_HEADER_LEN = 100
_USER_VERSION_OFFSET = 60
_APPLICATION_ID_OFFSET = 68
_COPY_CHUNK_SIZE = 1024 * 1024
_REFUSED_CANDIDATE_REASON = "not a regular file with one name"
_LOCAL_STORAGE_SQLITE_CODES = frozenset(
    {sqlite3.SQLITE_FULL, sqlite3.SQLITE_IOERR, sqlite3.SQLITE_CANTOPEN}
)
BACKUP_WRITE_FALLBACK = "Could not write backup to the output folder"
BACKUP_RESTORE_FALLBACK = "Could not restore database from the output folder"


class BackupError(Exception):
    """Raised when backing up or restoring the local SQLite database fails."""


@dataclass(frozen=True)
class BackupOutcome:
    """What saving the backup did: the file written, or why it was skipped or failed."""

    path: Path | None = None
    skipped: str | None = None
    failed: str | None = None


@dataclass(frozen=True)
class RestoreResult:
    restored_from: str | None
    skipped: tuple[tuple[str, str], ...]


def _safe_user_name(name: str) -> str:
    return safe_name_part(name, fallback="user")


def backup_name(user: str, machine: str) -> str:
    return f"{_safe_user_name(user)}_{safe_machine_name(machine)}.sqlite"


def _os_error_detail(exc: OSError) -> str:
    if exc.errno is not None and exc.strerror:
        return f" ({exc.strerror})"
    return ""


def backup_error_detail(exc: BaseException, fallback: str) -> str:
    """A one-line, path-free reason for a failed backup or restore."""
    if isinstance(exc, OSError):
        return exc.strerror if exc.errno is not None and exc.strerror else fallback
    if isinstance(exc, BackupError | sqlite3.Error):
        return str(exc) or fallback
    return fallback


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


def _remove_sqlite_temp(path: Path) -> None:
    for candidate in (path, *sidecar_paths(path)):
        with contextlib.suppress(OSError):
            candidate.unlink()


def _local_staging_error(exc: OSError) -> BackupError:
    return BackupError(
        f"Could not stage the restored database in the work folder{_os_error_detail(exc)}"
    )


def _local_migration_error(detail: str) -> BackupError:
    return BackupError(f"Could not migrate the restored database in the work folder{detail}")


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
