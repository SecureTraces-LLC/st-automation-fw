"""Preview and remove old run files while retaining the local history."""

from __future__ import annotations

import errno
import hashlib
import os
import shutil
import sqlite3
import stat
import sys
from collections.abc import Iterator
from contextlib import closing, contextmanager, nullcontext, suppress
from dataclasses import dataclass
from datetime import UTC, date, datetime, time
from pathlib import Path
from typing import Literal

from sta_fw.cleanup_claims import OWNER_DIGITS, CleanupClaim
from sta_fw.config import ConfigError, Project, resolve_inside
from sta_fw.database import (
    DatabaseError,
    check_database_files,
    connect_database,
    connect_readonly,
    database_path,
    load_migrations,
    read_user_version,
    write_transaction,
)
from sta_fw.files import (
    PathOutsideBaseError,
    check_regular_file,
    is_link_or_reparse,
    open_unlinked_file,
)
from sta_fw.folders import Folders, folder_problems, linux_mount_points, safe_folder_name
from sta_fw.publish import (
    DamagedRunError,
    SyncingRunError,
    mark_published_files_removed,
    read_published_snapshot,
)
from sta_fw.runlock import (
    LOCK_FILENAME,
    RESERVATION_FILENAME,
    RunLockHeldError,
    WorkRunLock,
    run_lock_is_free,
)
from sta_fw.runs import (
    current_machine,
    is_run_in_month,
    is_run_month,
    run_files_dir,
    run_started_at,
)

type CleanupScope = Literal["local", "published"]


class CleanupError(Exception):
    """The configured folders or the local history cannot be used for cleanup."""


@dataclass(frozen=True)
class _Directory:
    path: Path
    device: int
    inode: int

    @property
    def identity(self) -> tuple[int, int]:
        return self.device, self.inode


@dataclass(frozen=True)
class CleanupRun:
    folder: Path
    size_bytes: int
    _month: _Directory
    _fingerprint: bytes


@dataclass(frozen=True)
class CleanupSkip:
    folder: Path
    reason: str


@dataclass(frozen=True)
class CleanupPlan:
    before: date | datetime
    scope: CleanupScope
    runs: tuple[CleanupRun, ...]
    skipped: tuple[CleanupSkip, ...]
    _project: Project
    _folders: Folders
    _root: _Directory | None
    _months: tuple[_Directory, ...]

    @property
    def count(self) -> int:
        return len(self.runs)

    @property
    def total_bytes(self) -> int:
        return sum(run.size_bytes for run in self.runs)

    @property
    def months(self) -> tuple[Path, ...]:
        return tuple(month.path for month in self._months)


def _check_scope(scope: CleanupScope) -> None:
    if scope not in ("local", "published"):
        raise ValueError("Cleanup scope must be 'local' or 'published'")


def _check_folders(project: Project, folders: Folders, scope: CleanupScope) -> None:
    if scope == "published" and folders.output != folders.output_root / safe_folder_name(
        project.settings.name
    ):
        raise CleanupError("The published folder does not belong to this project")
    for problem in folder_problems(folders, project.root):
        if problem.blocks_work or (scope == "published" and problem.blocks_output):
            raise CleanupError(problem.message)


def _directory_stat(path: Path) -> os.stat_result:
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or is_link_or_reparse(info):
        raise PathOutsideBaseError("Cleanup requires a directory without links")
    return info


def _directory(path: Path, base: Path | None = None) -> _Directory:
    if base is None:
        # A work or output folder, whose real path resolve_folders gives; the user's folders
        # above it may be links.
        info = _directory_stat(path)
        path = path.resolve(strict=True)
    else:
        info = _directory_stat(path)
        if info.st_dev != _directory_stat(base).st_dev:
            raise PathOutsideBaseError("A directory is on a different volume")
        try:
            resolved = resolve_inside(path, base)
        except ConfigError as exc:
            raise PathOutsideBaseError("A directory leaves the run storage folder") from exc
        if resolved != path:
            raise PathOutsideBaseError("A directory points elsewhere")
    return _Directory(path, info.st_dev, info.st_ino)


def _runs_root(folders: Folders, scope: CleanupScope) -> _Directory:
    base = _directory(folders.work if scope == "local" else folders.output_root).path
    if scope == "published":
        base = _directory(base / folders.output.name, base).path
    return _directory(base / "runs", base)


@contextmanager
def _history(folders: Folders, *, writable: bool = False) -> Iterator[sqlite3.Connection | None]:
    db_path = database_path(folders.work)
    try:
        _directory(folders.work)
    except FileNotFoundError:
        yield None
        return
    except OSError as exc:
        raise CleanupError("The local history folder cannot be opened") from exc
    try:
        exists = check_database_files(db_path)
    except DatabaseError:
        raise CleanupError("Cleanup requires a local history file without links") from None
    except OSError as exc:
        raise CleanupError("The local history folder cannot be opened") from exc
    if not exists:
        yield None
        return

    try:
        with closing(connect_readonly(db_path)) as reader:
            if read_user_version(reader) > load_migrations()[-1].version:
                raise CleanupError("The local history was created by a newer framework")
            if not writable:
                yield reader
                return
        with closing(connect_database(db_path)) as writer:
            yield writer
    except sqlite3.Error as exc:
        raise CleanupError("The local history cannot be used for cleanup") from exc


def _old_run(folder: Path, cutoff: datetime) -> bool:
    return is_run_in_month(folder.name, folder.parent.name) and run_started_at(folder.name) < cutoff


def _run_row(conn: sqlite3.Connection | None, run_id: str) -> sqlite3.Row | None:
    if conn is None:
        return None
    row: sqlite3.Row | None = conn.execute(
        "SELECT state, publish_state FROM runs WHERE run_id = ?", (run_id,)
    ).fetchone()
    return row


def _history_reason(conn: sqlite3.Connection | None, run_id: str) -> str | None:
    row = _run_row(conn, run_id)
    if row is None:
        return "Run has not been imported into local history"
    if row["state"] == "running":
        return "Run is still going"
    if row["publish_state"] not in {"published", "files removed"}:
        return "Run has not been published"
    return None


def _run_is_idle(folders: Folders, run_id: str) -> bool:
    try:
        root = _runs_root(folders, "local").path
        local = run_files_dir(root.parent, run_id)
        _directory(local.parent, root)
        _directory(local, local.parent)
        check_regular_file((local / LOCK_FILENAME).lstat())
        return run_lock_is_free(local, base=root.parent)
    except FileNotFoundError:
        return True
    except OSError:
        return False


def _tree(directory: _Directory, root: Path) -> Iterator[tuple[Path, os.stat_result]]:
    if sys.platform == "linux" and any(
        point.is_relative_to(directory.path)
        or (point.is_relative_to(root) and directory.path.is_relative_to(point))
        for point in linux_mount_points()
    ):
        raise PathOutsideBaseError("A run directory crosses a mount")
    pending = [directory.path]
    while pending:
        path = pending.pop()
        info = path.lstat()
        if is_link_or_reparse(info) or info.st_dev != directory.device:
            raise PathOutsideBaseError("A run entry is a link, reparse point, or different volume")
        if path == directory.path and (info.st_dev, info.st_ino) != directory.identity:
            raise PathOutsideBaseError("The run directory changed")
        if stat.S_ISDIR(info.st_mode):
            pending.extend(sorted(path.iterdir(), reverse=True))
        elif not stat.S_ISREG(info.st_mode):
            raise PathOutsideBaseError("Cleanup requires ordinary files and directories")
        yield path, info


def _inspect_run(directory: _Directory, month: _Directory, project_name: str | None) -> CleanupRun:
    folder = directory.path
    size_bytes = 0
    fingerprint = hashlib.sha256()
    for path, info in _tree(directory, month.path.parent):
        if stat.S_ISREG(info.st_mode):
            size_bytes += info.st_size
            with open_unlinked_file(path, base=directory.path) as stream:
                fingerprint.update(hashlib.file_digest(stream, "sha256").digest())
        metadata = (
            path.relative_to(folder).parts,
            info.st_ino,
            info.st_mode,
            info.st_size,
            info.st_mtime_ns,
            info.st_ctime_ns,
        )
        fingerprint.update(repr(metadata).encode("utf-8", errors="surrogatepass"))
    if project_name is not None:
        read_published_snapshot(folder, project_name, month.path.name, folder.name)
    return CleanupRun(folder, size_bytes, month, fingerprint.digest())


def _claim_owner(project: Project, folders: Folders) -> str:
    # An output folder can sync to machines that cannot see this machine's database commit.
    owner = (current_machine(), os.path.normcase(folders.work.absolute()), project.settings.name)
    digest = hashlib.sha256(repr(owner).encode("utf-8", errors="surrogatepass")).hexdigest()
    return digest[:OWNER_DIGITS]


def _try_root(folders: Folders, scope: CleanupScope) -> _Directory | None:
    try:
        return _runs_root(folders, scope)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise CleanupError("The run storage folder cannot be opened") from exc


@contextmanager
def _work_lock(folders: Folders) -> Iterator[None]:
    work = _directory(folders.work).path
    for name in (LOCK_FILENAME, RESERVATION_FILENAME):
        try:
            check_regular_file((work / name).lstat())
        except FileNotFoundError:
            continue
        except PathOutsideBaseError:
            raise CleanupError("Cleanup requires a work lock file without links") from None
    lock = WorkRunLock(work)
    try:
        lock.acquire("cleanup")
    except RunLockHeldError:
        raise CleanupError("A run is going; try again when it has finished") from None
    try:
        yield
    finally:
        lock.release()


def _remove_empty(root: _Directory, directory: _Directory) -> None:
    try:
        if sys.platform == "linux" and {root.path, directory.path} & linux_mount_points():
            return
        if _directory(root.path) == root and _directory(directory.path, root.path) == directory:
            os.rmdir(directory.path)
    except FileNotFoundError, PathOutsideBaseError:
        return
    except OSError as exc:
        if exc.errno not in {errno.ENOTEMPTY, errno.EEXIST}:
            raise


def _checked_claim(
    root: _Directory, container: _Directory, claim: CleanupClaim, path: Path
) -> _Directory:
    if _directory(root.path) != root or _directory(claim.folder, root.path) != container:
        raise PathOutsideBaseError("The cleanup claim folder changed")
    claimed = _directory(path, container.path)
    if not claim.holds(claimed.identity):
        raise PathOutsideBaseError("The claimed directory is different from the checked run")
    return claimed


@contextmanager
def _open_directory(directory: _Directory, parent_fd: int | None = None) -> Iterator[int]:
    if sys.platform == "win32":
        raise NotImplementedError("Windows cannot open a directory relative to another")
    name = directory.path if parent_fd is None else Path(directory.path.name)
    try:
        fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent_fd)
    except OSError as exc:
        if exc.errno in {errno.ELOOP, errno.ENOTDIR}:
            raise PathOutsideBaseError("A cleanup directory changed") from exc
        raise
    try:
        info = os.fstat(fd)
        if (info.st_dev, info.st_ino) != directory.identity:
            raise PathOutsideBaseError("A cleanup directory changed")
        yield fd
    finally:
        os.close(fd)


def _move_into_claim(
    root: _Directory,
    month: _Directory,
    run: _Directory,
    container: _Directory,
    pending: Path,
) -> None:
    if os.rename not in os.supports_dir_fd:
        if (
            _directory(root.path) != root
            or _directory(container.path, root.path) != container
            or _directory(month.path, root.path) != month
            or _directory(run.path, month.path) != run
        ):
            raise PathOutsideBaseError("A cleanup directory changed")
        run.path.rename(pending)
        return
    with (
        _open_directory(root) as root_fd,
        _open_directory(month, root_fd) as month_fd,
        _open_directory(container, root_fd) as claim_fd,
    ):
        info = os.stat(run.path.name, dir_fd=month_fd, follow_symlinks=False)
        if is_link_or_reparse(info) or (info.st_dev, info.st_ino) != run.identity:
            raise PathOutsideBaseError("The run directory changed before it could be claimed")
        os.rename(run.path.name, pending.name, src_dir_fd=month_fd, dst_dir_fd=claim_fd)


def _restore_claim(root: _Directory, container: _Directory, run_id: str, pending: Path) -> None:
    if _directory(root.path) != root or _directory(container.path, root.path) != container:
        raise PathOutsideBaseError("The cleanup claim folder changed")
    original = run_files_dir(root.path.parent, run_id)
    try:
        _directory(original.parent, root.path)
    except FileNotFoundError:
        original.parent.mkdir(exist_ok=True)
        _directory(original.parent, root.path)
    try:
        original.lstat()
    except FileNotFoundError:
        pending.rename(original)
        _remove_empty(root, container)


def _purge_claim(root: _Directory, container: _Directory, claim: CleanupClaim, path: Path) -> None:
    try:
        claimed = _checked_claim(root, container, claim, path)
        for _ in _tree(claimed, root.path):
            pass
        _checked_claim(root, container, claim, path)
        shutil.rmtree(path)
    except FileNotFoundError:
        pass
    _remove_empty(root, container)


def _recover_claim(
    root: _Directory, claim: CleanupClaim, conn: sqlite3.Connection | None, scope: CleanupScope
) -> None:
    purge: Path | None = None
    with nullcontext() if conn is None else write_transaction(conn):
        try:
            if _directory(root.path) != root:
                return
            container = _directory(claim.folder, root.path)
            pending = claim.folder / "pending"
            committed = claim.folder / "committed"
            if scope == "local" and committed.exists(follow_symlinks=False):
                path = committed
            elif pending.exists(follow_symlinks=False):
                path = pending
            else:
                _remove_empty(root, container)
                return
            _checked_claim(root, container, claim, path)
            row = _run_row(conn, claim.run_id)
            if path == committed or (
                row is not None
                and row["state"] != "running"
                and row["publish_state"] == "files removed"
            ):
                purge = path
            else:
                _restore_claim(root, container, claim.run_id, path)
        except FileNotFoundError, PathOutsideBaseError:
            return
    if purge is not None:
        _purge_claim(root, container, claim, purge)


def _recover_claims(
    project: Project, folders: Folders, scope: CleanupScope, root: _Directory, *, locked: bool
) -> None:
    owner = _claim_owner(project, folders)
    claims = [
        claim
        for path in sorted(root.path.iterdir())
        if (claim := CleanupClaim.parse(path)) is not None and claim.owner == owner
    ]
    if not claims:
        return
    if scope == "local":
        with nullcontext() if locked else _work_lock(folders):
            for claim in claims:
                _recover_claim(root, claim, None, scope)
    else:
        with _history(folders, writable=True) as conn:
            for claim in claims:
                _recover_claim(root, claim, conn, scope)


def plan_cleanup(
    project: Project, folders: Folders, *, before: date | datetime, scope: CleanupScope
) -> CleanupPlan:
    """Preview cleanup before an aware instant or the start of a UTC date."""
    _check_scope(scope)
    if isinstance(before, datetime):
        if before.utcoffset() is None:
            raise ValueError("Cleanup cutoff must include a time zone")
        cutoff = before.astimezone(UTC)
    else:
        cutoff = datetime.combine(before, time.min, UTC)
    _check_folders(project, folders, scope)
    root = _try_root(folders, scope)
    if root is None:
        return CleanupPlan(before, scope, (), (), project, folders, None, ())
    _recover_claims(project, folders, scope, root, locked=False)

    runs: list[CleanupRun] = []
    skipped: list[CleanupSkip] = []
    empty_months: list[_Directory] = []
    project_name = project.settings.name if scope == "published" else None
    mounts = linux_mount_points() if sys.platform == "linux" else set()
    with _history(folders) as conn:
        for path in sorted(root.path.iterdir()):
            if not is_run_month(path.name):
                continue
            try:
                month = _directory(path, root.path)
                entries = sorted(path.iterdir())
            except OSError:
                continue
            run_count = len(runs)
            for folder in entries:
                if not _old_run(folder, cutoff):
                    continue
                try:
                    run = _inspect_run(_directory(folder, month.path), month, project_name)
                except (DamagedRunError, SyncingRunError) as exc:
                    skipped.append(CleanupSkip(folder, str(exc)))
                    continue
                except OSError:
                    skipped.append(CleanupSkip(folder, "Run folder could not be inspected safely"))
                    continue
                reason = _history_reason(conn, folder.name)
                if reason is not None:
                    skipped.append(CleanupSkip(folder, reason))
                elif _run_is_idle(folders, folder.name):
                    runs.append(run)
                else:
                    skipped.append(
                        CleanupSkip(folder, "Run is still going or its lock is unreadable")
                    )
            if (
                scope == "published"
                and not {root.path, month.path} & mounts
                and len(entries) == len(runs) - run_count
            ):
                empty_months.append(month)
    return CleanupPlan(
        before, scope, tuple(runs), tuple(skipped), project, folders, root, tuple(empty_months)
    )


def _matches_preview(plan: CleanupPlan, root: _Directory, run: CleanupRun) -> _Directory | None:
    try:
        if _runs_root(plan._folders, plan.scope) != root:
            return None
        if _directory(run._month.path, root.path) != run._month:
            return None
        current = _directory(run.folder, run._month.path)
        project_name = plan._project.settings.name if plan.scope == "published" else None
        if _inspect_run(current, run._month, project_name) != run or not _run_is_idle(
            plan._folders, run.folder.name
        ):
            return None
        if (
            _runs_root(plan._folders, plan.scope) == root
            and _directory(run._month.path, root.path) == run._month
            and _directory(run.folder, run._month.path) == current
        ):
            return current
    except OSError, DamagedRunError, SyncingRunError:
        pass
    return None


def _remove_run(
    plan: CleanupPlan,
    root: _Directory,
    owner: str,
    run: CleanupRun,
    conn: sqlite3.Connection | None,
) -> bool:
    run_id = run.folder.name
    writer = conn if plan.scope == "published" else None
    claim: CleanupClaim | None = None
    container: _Directory | None = None
    moved = False
    try:
        with nullcontext() if writer is None else write_transaction(writer):
            if _history_reason(conn, run_id) is not None:
                return False
            current = _matches_preview(plan, root, run)
            if current is None:
                return False
            try:
                claim = CleanupClaim.create(root.path, owner, current.identity, run_id)
            except FileExistsError:
                return False
            container = _directory(claim.folder, root.path)
            pending = claim.folder / "pending"
            try:
                _move_into_claim(root, run._month, current, container, pending)
            except FileNotFoundError, PathOutsideBaseError:
                _remove_empty(root, container)
                return False
            moved = True
            try:
                _checked_claim(root, container, claim, pending)
                if _directory(run._month.path, root.path) != run._month:
                    raise PathOutsideBaseError("The run's month folder changed during the claim")
            except PathOutsideBaseError:
                _restore_claim(root, container, run_id, pending)
                return False
            if writer is None:
                # The rename commits local cleanup without changing the publication state.
                purgable = pending.rename(claim.folder / "committed")
            else:
                mark_published_files_removed(writer, (run_id,))
                purgable = pending
    except BaseException:
        try:
            if writer is not None and writer.in_transaction:
                writer.execute("ROLLBACK")
        finally:
            if container is not None:
                if moved:
                    with suppress(FileNotFoundError):
                        _restore_claim(root, container, run_id, container.path / "pending")
                else:
                    _remove_empty(root, container)
        raise

    _purge_claim(root, container, claim, purgable)
    return True


def apply_cleanup(plan: CleanupPlan) -> tuple[Path, ...]:
    """Recover unfinished cleanup and remove the previewed runs that still qualify."""
    _check_scope(plan.scope)
    folders = plan._folders
    _check_folders(plan._project, folders, plan.scope)
    removed: list[Path] = []
    local = plan.scope == "local"
    if local:
        try:
            _directory(folders.work)
        except FileNotFoundError:
            return ()
    with _work_lock(folders) if local else nullcontext():
        root = _try_root(folders, plan.scope)
        if root is None:
            return ()
        _recover_claims(plan._project, folders, plan.scope, root, locked=local)
        if root != plan._root:
            return ()
        owner = _claim_owner(plan._project, folders)
        with _history(folders, writable=not local and bool(plan.runs)) as conn:
            for run in plan.runs:
                if _remove_run(plan, root, owner, run, conn):
                    removed.append(run.folder)
            for month in plan._months:
                _remove_empty(root, month)
    return tuple(removed)
