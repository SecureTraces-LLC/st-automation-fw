"""Local SQLite database connections, WAL setup and numbered schema migrations."""

from __future__ import annotations

import contextlib
import hashlib
import os
import re
import sqlite3
import stat
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from importlib.resources import files as resource_files
from importlib.resources.abc import Traversable
from pathlib import Path

from sta_fw.files import PathOutsideBaseError, check_regular_file, is_link_or_reparse

DB_FILENAME = "automation.sqlite"
DEFAULT_BUSY_TIMEOUT_MS = 10_000

_MIGRATION_FILE_RE = re.compile(r"^([0-9]{4})_[a-z0-9_]+\.sql$")
_RESTORE_TEMP_RE = re.compile(r"^restore-[0-9a-f]{16}\.sqlite\.tmp$")
# The files SQLite keeps next to a database; they belong to it.
SIDECAR_SUFFIXES = ("-wal", "-shm", "-journal")
HISTORY_ERROR = "The local run history cannot be read"

type ConnectionFactory = Callable[[Path], sqlite3.Connection]


class DatabaseError(Exception):
    """Raised when the local SQLite database cannot be opened or migrated."""


class DatabaseVersionError(DatabaseError):
    """Raised when the database has a newer user_version than this package supports."""


class DatabaseOwnerError(DatabaseError):
    """Raised when the database belongs to a project with another name."""


def owner_clash_message(owner: str, project_name: str, *, what: str) -> str:
    return (
        f"{what} belongs to project '{owner}', not '{project_name}'; rename the project, "
        "or set work_folder and output_folder for one of them"
    )


@dataclass(frozen=True)
class Migration:
    version: int
    name: str
    sql: str


def database_path(work_folder: Path) -> Path:
    return work_folder / DB_FILENAME


def sidecar_paths(db_path: Path) -> tuple[Path, ...]:
    return tuple(db_path.with_name(db_path.name + suffix) for suffix in SIDECAR_SUFFIXES)


def _remove_restore_aliases(db_path: Path, info: os.stat_result) -> None:
    for candidate in db_path.parent.glob("restore-*.sqlite.tmp"):
        if _RESTORE_TEMP_RE.fullmatch(candidate.name) is None:
            continue
        with contextlib.suppress(FileNotFoundError):
            alias = candidate.lstat()
            if os.path.samestat(info, alias) and not is_link_or_reparse(alias):
                candidate.unlink(missing_ok=True)


def check_database_files(db_path: Path) -> bool:
    """Whether the database exists; DatabaseError when it or a sidecar is unsafe to open.

    Each must be a regular file with one name (no link, reparse point or second hard link) in the
    work folder itself, whose real path `resolve_folders` gives. Recording, backup, publishing and
    Clean up all apply this one rule, so a database that records can also be published.
    """
    path = db_path.absolute()
    exists = False
    for file in (path, *sidecar_paths(path)):
        try:
            info = file.lstat()
            if (
                file.name == DB_FILENAME
                and info.st_nlink > 1
                and stat.S_ISREG(info.st_mode)
                and not is_link_or_reparse(info)
            ):
                _remove_restore_aliases(file, info)
                info = file.lstat()
        except FileNotFoundError:
            continue
        try:
            check_regular_file(info)
        except PathOutsideBaseError:
            raise DatabaseError(
                f"The work folder's {file.name} must be a regular file, not a link or folder"
            ) from None
        exists = exists or file == path
    return exists


def has_table(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)
    ).fetchone()
    return row is not None


def format_utc_timestamp(dt: datetime) -> str:
    utc_dt = dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)
    return utc_dt.isoformat(timespec="microseconds").replace("+00:00", "Z")


def register_utc_timestamp(conn: sqlite3.Connection) -> None:
    # Imported timestamps preserve their original precision.
    def normalize(value: str) -> str:
        return format_utc_timestamp(datetime.fromisoformat(value))

    conn.create_function("utc_timestamp", 1, normalize, deterministic=True)


def _validate_migrations(migrations: Sequence[Migration]) -> list[Migration]:
    ordered = sorted(migrations, key=lambda item: item.version)
    seen: set[int] = set()
    for item in ordered:
        if item.version < 1:
            raise DatabaseError(f"Migration version must be positive: {item.name}")
        if item.version in seen:
            raise DatabaseError(f"Duplicate migration version {item.version}")
        seen.add(item.version)
    expected = list(range(1, len(ordered) + 1))
    actual = [item.version for item in ordered]
    if actual != expected:
        raise DatabaseError(f"Migration versions must be contiguous starting at 1 (got {actual})")
    return ordered


def load_migrations(schema_dir: Path | Traversable | None = None) -> list[Migration]:
    root: Path | Traversable = (
        resource_files("sta_fw").joinpath("schema") if schema_dir is None else schema_dir
    )
    loaded: list[Migration] = []
    for entry in root.iterdir():
        if not entry.is_file():
            continue
        match = _MIGRATION_FILE_RE.fullmatch(entry.name)
        if match is None:
            continue
        version = int(match.group(1))
        loaded.append(
            Migration(
                version=version,
                name=entry.name,
                sql=entry.read_text(encoding="utf-8"),
            )
        )
    if not loaded:
        raise DatabaseError("No schema migration files found")
    return _validate_migrations(loaded)


def _readonly_uri(db_path: Path) -> str:
    return f"{db_path.resolve().as_uri()}?mode=ro"


def connect_readonly(
    db_path: Path,
    *,
    busy_timeout_ms: int = DEFAULT_BUSY_TIMEOUT_MS,
) -> sqlite3.Connection:
    if isinstance(busy_timeout_ms, bool) or busy_timeout_ms < 0:
        raise ValueError("busy_timeout_ms must be a non-negative integer")
    conn = sqlite3.connect(
        _readonly_uri(db_path),
        timeout=busy_timeout_ms / 1000.0,
        # No implicit transactions: every write opens its own, and executescript() runs a
        # migration inside the one write_transaction() holds.
        autocommit=True,
        uri=True,
    )
    conn.row_factory = sqlite3.Row
    conn.execute(f"PRAGMA busy_timeout = {busy_timeout_ms}")
    return conn


def connect_database(
    db_path: Path,
    *,
    busy_timeout_ms: int = DEFAULT_BUSY_TIMEOUT_MS,
) -> sqlite3.Connection:
    if isinstance(busy_timeout_ms, bool) or busy_timeout_ms < 0:
        raise ValueError("busy_timeout_ms must be a non-negative integer")
    conn = sqlite3.connect(
        db_path,
        timeout=busy_timeout_ms / 1000.0,
        # No implicit transactions: every write opens its own, and executescript() runs a
        # migration inside the one write_transaction() holds.
        autocommit=True,
    )
    conn.row_factory = sqlite3.Row
    conn.execute(f"PRAGMA busy_timeout = {busy_timeout_ms}")
    return conn


def read_user_version(conn: sqlite3.Connection) -> int:
    row = conn.execute("PRAGMA user_version").fetchone()
    if row is None:
        return 0
    return int(row[0])


def project_application_id(project_name: str) -> int:
    """The SQLite application_id naming a project: a stable, never-zero hash of its exact name.

    It sits in the file header, so a backup's owner can be read without opening it as a database.
    """
    digest = hashlib.sha256(project_name.encode("utf-8", errors="surrogatepass")).digest()
    return int.from_bytes(digest[:4], "big", signed=True) or 1


def read_application_id(conn: sqlite3.Connection) -> int:
    row = conn.execute("PRAGMA application_id").fetchone()
    return 0 if row is None else int(row[0])


def read_project_owner(conn: sqlite3.Connection) -> str | None:
    """The project name that owns this database, or None before one is recorded."""
    if not has_table(conn, "project_owner"):
        return None
    row = conn.execute("SELECT name FROM project_owner WHERE id = 1").fetchone()
    return None if row is None else str(row[0])


def _refuse_other_owner(conn: sqlite3.Connection, project_name: str) -> str | None:
    owner = read_project_owner(conn)
    if owner is not None and owner != project_name:
        raise DatabaseOwnerError(
            owner_clash_message(owner, project_name, what="The work folder's database")
        )
    return owner


def database_owner(db_path: Path, *, busy_timeout_ms: int = DEFAULT_BUSY_TIMEOUT_MS) -> str | None:
    """Read the owning project name without writing; None when there is no database or owner."""
    if not check_database_files(db_path):
        return None
    with contextlib.closing(connect_readonly(db_path, busy_timeout_ms=busy_timeout_ms)) as conn:
        return read_project_owner(conn)


@contextlib.contextmanager
def write_transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        if conn.in_transaction:
            with contextlib.suppress(sqlite3.Error):
                conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")


def _refuse_newer_version(current_version: int, target_version: int) -> None:
    if current_version > target_version:
        raise DatabaseVersionError(
            f"Local database schema version {current_version} is newer than this package "
            f"supports (maximum version {target_version}); upgrade st-automation-fw"
        )


def ensure_database(
    db_path: Path,
    *,
    migrations: Sequence[Migration] | None = None,
    schema_dir: Path | Traversable | None = None,
    busy_timeout_ms: int = DEFAULT_BUSY_TIMEOUT_MS,
    connection_factory: ConnectionFactory | None = None,
    project_name: str | None = None,
) -> int:
    """Create or upgrade the database.

    With `project_name`, another project's database is refused before anything is written, and a
    database with no owner yet is claimed for this project.
    """
    ordered = (
        load_migrations(schema_dir) if migrations is None else _validate_migrations(migrations)
    )
    target_version = ordered[-1].version if ordered else 0

    def _open(path: Path) -> sqlite3.Connection:
        if connection_factory is not None:
            conn = connection_factory(path)
            # executescript() commits an open transaction unless autocommit is True, which would
            # leave a failed migration half applied.
            if conn.autocommit is not True:
                conn.close()
                raise ValueError("connection_factory must open connections with autocommit=True")
            return conn
        return connect_database(path, busy_timeout_ms=busy_timeout_ms)

    # Read user_version through a read-only URI before any writable open so a newer DB
    # (including one with an uncheckpointed WAL file) is never modified or checkpointed.
    if check_database_files(db_path):
        with contextlib.closing(
            connect_readonly(db_path, busy_timeout_ms=busy_timeout_ms)
        ) as check_conn:
            _refuse_newer_version(read_user_version(check_conn), target_version)
            if project_name is not None:
                _refuse_other_owner(check_conn, project_name)
    else:
        db_path.parent.mkdir(parents=True, exist_ok=True)

    with contextlib.closing(_open(db_path)) as conn:
        journal_row = conn.execute("PRAGMA journal_mode").fetchone()
        current_mode = str(journal_row[0]).lower() if journal_row is not None else ""
        if current_mode != "wal":
            conn.execute("PRAGMA journal_mode = WAL")

        current_version = read_user_version(conn)
        _refuse_newer_version(current_version, target_version)

        for migration in ordered:
            if migration.version <= current_version:
                continue
            with write_transaction(conn):
                live_version = read_user_version(conn)
                _refuse_newer_version(live_version, target_version)
                if live_version >= migration.version:
                    continue
                conn.executescript(migration.sql)
                conn.execute(f"PRAGMA user_version = {migration.version}")
            current_version = migration.version

        if project_name is not None and has_table(conn, "project_owner"):
            application_id = project_application_id(project_name)
            if (
                _refuse_other_owner(conn, project_name) is None
                or read_application_id(conn) != application_id
            ):
                with write_transaction(conn):
                    if _refuse_other_owner(conn, project_name) is None:
                        conn.execute(
                            "INSERT INTO project_owner (id, name) VALUES (1, ?)", (project_name,)
                        )
                    conn.execute(f"PRAGMA application_id = {application_id}")

    return target_version
