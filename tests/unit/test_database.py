from __future__ import annotations

import hashlib
import os
import shutil
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from sta_fw.database import (
    DB_FILENAME,
    DEFAULT_BUSY_TIMEOUT_MS,
    SIDECAR_SUFFIXES,
    DatabaseError,
    DatabaseOwnerError,
    DatabaseVersionError,
    Migration,
    check_database_files,
    connect_database,
    database_owner,
    database_path,
    ensure_database,
    format_utc_timestamp,
    has_table,
    load_migrations,
    project_application_id,
    read_user_version,
    sidecar_paths,
)


def test_creates_schema_on_empty_folder(tmp_path: Path) -> None:
    db_path = database_path(tmp_path)
    assert db_path == tmp_path / DB_FILENAME
    assert not db_path.exists()

    version = ensure_database(db_path)

    assert version == 6
    assert db_path.is_file()
    conn = connect_database(db_path)
    try:
        assert read_user_version(conn) == 6
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == DEFAULT_BUSY_TIMEOUT_MS
        assert DEFAULT_BUSY_TIMEOUT_MS == 10_000
        journal = conn.execute("PRAGMA journal_mode").fetchone()[0]
        assert str(journal).lower() == "wal"
        fk = conn.execute("PRAGMA foreign_keys").fetchone()[0]
        assert fk == 0

        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
            ).fetchall()
        }
        assert tables == {
            "cases",
            "case_tags",
            "case_refs",
            "case_apps",
            "runs",
            "results",
            "result_tags",
            "result_refs",
            "result_apps",
            "result_traces",
            "steps",
            "published_run_issues",
            "project_owner",
        }

        for ref_table in ("case_refs", "result_refs"):
            indexes = conn.execute(f"PRAGMA index_list({ref_table})").fetchall()
            indexed_columns = [
                tuple(
                    col["name"]
                    for col in conn.execute(f"PRAGMA index_info({idx['name']})").fetchall()
                )
                for idx in indexes
            ]
            assert ("key", "value") in indexed_columns

        for table in (
            "cases",
            "case_tags",
            "case_refs",
            "case_apps",
            "results",
            "result_tags",
            "result_refs",
            "result_apps",
            "result_traces",
            "steps",
        ):
            cols = {
                row["name"]: row for row in conn.execute(f"PRAGMA table_info({table})").fetchall()
            }
            assert cols["variant_id"]["notnull"] == 1
            assert cols["variant_id"]["dflt_value"] == "''"
    finally:
        conn.close()


def test_ensure_database_is_idempotent(tmp_path: Path) -> None:
    db_path = database_path(tmp_path)
    assert ensure_database(db_path) == 6

    conn = connect_database(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "INSERT INTO runs ("
            "run_id, machine, user_name, environment, selection, parallel_limit, "
            "browser, framework_version, started_at, state"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "20261216T101500Z_HOST_abc123",
                "HOST",
                "qa",
                "qa",
                "all",
                1,
                "chromium",
                "0.1.0",
                "2026-12-16T10:15:00.000000Z",
                "passed",
            ),
        )
        conn.execute("COMMIT")
    finally:
        conn.close()

    assert ensure_database(db_path) == 6
    conn = connect_database(db_path)
    try:
        count = conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0]
        assert count == 1
    finally:
        conn.close()


def test_upgrades_from_version_1_to_current_schema(tmp_path: Path) -> None:
    db_path = database_path(tmp_path)
    assert ensure_database(db_path, migrations=load_migrations()[:1]) == 1

    conn = connect_database(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "INSERT INTO runs ("
            "run_id, machine, user_name, environment, selection, parallel_limit, "
            "browser, framework_version, started_at, state"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "20261216T101500Z_HOST_abc123",
                "HOST",
                "qa",
                "qa",
                "all",
                2,
                "chromium",
                "0.1.0",
                "2026-12-16T10:15:00.000000Z",
                "passed",
            ),
        )
        conn.execute("COMMIT")
    finally:
        conn.close()

    upgraded = ensure_database(db_path)

    assert upgraded == 6
    conn = connect_database(db_path)
    try:
        assert read_user_version(conn) == 6
        row = conn.execute(
            "SELECT source, publish_state, run_json_sha256, allure_report_reason"
            " FROM runs WHERE run_id = ?",
            ("20261216T101500Z_HOST_abc123",),
        ).fetchone()
        assert row is not None
        assert tuple(row) == ("own", "not published", None, None)
        tables = {
            r[0]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
        }
        assert "published_run_issues" in tables
    finally:
        conn.close()


def test_upgrades_from_custom_schema_directory(tmp_path: Path) -> None:
    schema_dir = tmp_path / "schema"
    schema_dir.mkdir()
    base = load_migrations()[0]
    (schema_dir / base.name).write_text(base.sql, encoding="utf-8")
    (schema_dir / "0002_custom.sql").write_text(
        "CREATE TABLE custom_check (id INTEGER PRIMARY KEY);\n",
        encoding="utf-8",
    )

    db_path = database_path(tmp_path / "work")
    assert ensure_database(db_path, migrations=load_migrations()[:1]) == 1
    assert ensure_database(db_path, schema_dir=schema_dir) == 2

    conn = connect_database(db_path)
    try:
        assert read_user_version(conn) == 2
    finally:
        conn.close()


def test_failed_migration_rolls_back_atomically(tmp_path: Path) -> None:
    db_path = database_path(tmp_path)
    assert ensure_database(db_path, migrations=load_migrations()[:1]) == 1

    broken_v2 = Migration(
        version=2,
        name="0002_broken.sql",
        sql=("CREATE TABLE should_roll_back (id INTEGER PRIMARY KEY);\nTHIS IS NOT VALID SQL;\n"),
    )
    with pytest.raises(sqlite3.Error):
        ensure_database(db_path, migrations=[*load_migrations()[:1], broken_v2])

    conn = connect_database(db_path)
    try:
        assert read_user_version(conn) == 1
        row = conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'should_roll_back'"
        ).fetchone()
        assert row is None
    finally:
        conn.close()


def test_refuses_newer_user_version_without_writing(tmp_path: Path) -> None:
    db_path = database_path(tmp_path)
    raw_conn = sqlite3.connect(db_path)
    try:
        raw_conn.execute("PRAGMA user_version = 99")
        raw_conn.commit()
    finally:
        raw_conn.close()

    before_digest = hashlib.sha256(db_path.read_bytes()).hexdigest()

    with pytest.raises(DatabaseVersionError, match="version 99") as exc_info:
        ensure_database(db_path)

    assert str(tmp_path) not in str(exc_info.value)
    assert hashlib.sha256(db_path.read_bytes()).hexdigest() == before_digest
    assert not (tmp_path / f"{DB_FILENAME}-wal").exists()
    assert not (tmp_path / f"{DB_FILENAME}-shm").exists()


def test_refuses_newer_user_version_with_wal_file_without_writing(tmp_path: Path) -> None:
    src_dir = tmp_path / "src"
    src_dir.mkdir()
    src_db = database_path(src_dir)
    dst_dir = tmp_path / "dst"
    dst_dir.mkdir()
    dst_db = database_path(dst_dir)

    raw_conn = sqlite3.connect(src_db, isolation_level=None)
    try:
        raw_conn.execute("PRAGMA journal_mode = WAL")
        raw_conn.execute("CREATE TABLE keep (id INTEGER PRIMARY KEY)")
        raw_conn.execute("INSERT INTO keep VALUES (1)")
        raw_conn.execute("PRAGMA user_version = 99")

        src_wal = src_dir / f"{DB_FILENAME}-wal"
        assert src_wal.is_file()
        assert src_wal.stat().st_size > 0

        shutil.copy2(src_db, dst_db)
        shutil.copy2(src_wal, dst_dir / f"{DB_FILENAME}-wal")
    finally:
        raw_conn.close()

    dst_wal = dst_dir / f"{DB_FILENAME}-wal"
    before_db_digest = hashlib.sha256(dst_db.read_bytes()).hexdigest()
    before_wal_digest = hashlib.sha256(dst_wal.read_bytes()).hexdigest()

    with pytest.raises(DatabaseVersionError, match="version 99"):
        ensure_database(dst_db)

    assert dst_wal.is_file()
    assert hashlib.sha256(dst_db.read_bytes()).hexdigest() == before_db_digest
    assert hashlib.sha256(dst_wal.read_bytes()).hexdigest() == before_wal_digest


@pytest.mark.parametrize(
    ("files", "match"),
    [
        ({"0002_gap.sql": "CREATE TABLE a (id INT);"}, "contiguous"),
        (
            {
                "0001_first.sql": "CREATE TABLE a (id INT);",
                "0001_second.sql": "CREATE TABLE b (id INT);",
            },
            "Duplicate",
        ),
        ({"0000_zero.sql": "CREATE TABLE a (id INT);"}, "positive"),
    ],
    ids=["gap", "duplicate-version", "zero-version"],
)
def test_load_migrations_rejects_bad_numbering(
    tmp_path: Path, files: dict[str, str], match: str
) -> None:
    for name, content in files.items():
        (tmp_path / name).write_text(content, encoding="utf-8")

    with pytest.raises(DatabaseError, match=match):
        load_migrations(tmp_path)


def test_migration_keeps_comments_strings_and_trigger_bodies_intact(tmp_path: Path) -> None:
    sql = (
        "-- leading comment; ignored\n"
        "CREATE/* c */TABLE t (a TEXT DEFAULT 'x;y', \"b;c\" TEXT);\n"
        "CREATE TABLE audit (msg TEXT NOT NULL);\n"
        "/* block ; comment */\n"
        "CREATE TRIGGER tr_t AFTER INSERT ON t\n"
        "BEGIN\n"
        "    INSERT INTO audit VALUES (NEW.a);\n"
        "    INSERT INTO audit VALUES ('done;ok');\n"
        "END;\n"
        "INSERT INTO t VALUES ('a''b;c', 'd');\n"
        "-- trailing comment\n"
    )
    db_path = database_path(tmp_path)
    assert ensure_database(db_path, migrations=load_migrations()[:1]) == 1
    v2 = Migration(version=2, name="0002_comments_and_trigger.sql", sql=sql)
    assert ensure_database(db_path, migrations=[*load_migrations()[:1], v2]) == 2

    conn = connect_database(db_path)
    try:
        assert read_user_version(conn) == 2
        rows = [r[0] for r in conn.execute("SELECT msg FROM audit ORDER BY rowid").fetchall()]
        assert rows == ["a'b;c", "done;ok"]
    finally:
        conn.close()


def test_format_utc_timestamp_normalizes_timezone() -> None:
    local = timezone(timedelta(hours=5, minutes=30))
    dt = datetime(2026, 12, 17, 3, 15, 0, tzinfo=local)
    assert format_utc_timestamp(dt) == "2026-12-16T21:45:00.000000Z"


def test_connection_factory_without_autocommit_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="autocommit=True"):
        ensure_database(database_path(tmp_path), connection_factory=sqlite3.connect)


def _insert_passed_run(db_path: Path, run_id: str) -> None:
    conn = connect_database(db_path)
    try:
        conn.execute(
            "INSERT INTO runs ("
            "run_id, machine, user_name, environment, selection, parallel_limit, "
            "browser, framework_version, started_at, state"
            ") VALUES (?, 'HOST', 'qa', 'qa', 'all', 1, 'chromium', '0.1.0', "
            "'2026-12-16T10:15:00.000000Z', 'passed')",
            (run_id,),
        )
    finally:
        conn.close()


def test_new_database_is_claimed_and_opens_again_for_the_same_name(tmp_path: Path) -> None:
    db_path = database_path(tmp_path)

    ensure_database(db_path, project_name="Acme QA")
    ensure_database(db_path, project_name="Acme QA")

    assert database_owner(db_path) == "Acme QA"


def test_schema_four_database_keeps_its_history_and_is_claimed_once(tmp_path: Path) -> None:
    db_path = database_path(tmp_path)
    ensure_database(db_path, migrations=load_migrations()[:4])
    _insert_passed_run(db_path, "20261216T101500Z_HOST_old001")
    assert database_owner(db_path) is None

    assert ensure_database(db_path, project_name="Acme QA") == 6

    assert database_owner(db_path) == "Acme QA"
    conn = connect_database(db_path)
    try:
        assert [row[0] for row in conn.execute("SELECT run_id FROM runs")] == [
            "20261216T101500Z_HOST_old001"
        ]
    finally:
        conn.close()
    with pytest.raises(DatabaseOwnerError):
        ensure_database(db_path, project_name="Acme-QA")


def test_schema_five_database_keeps_its_history_and_gains_an_empty_backup_note(
    tmp_path: Path,
) -> None:
    db_path = database_path(tmp_path)
    ensure_database(db_path, migrations=load_migrations()[:5], project_name="Acme QA")
    _insert_passed_run(db_path, "20261216T101500Z_HOST_old001")

    assert ensure_database(db_path, project_name="Acme QA") == 6

    conn = connect_database(db_path)
    try:
        rows = conn.execute("SELECT run_id, state, backup_note FROM runs").fetchall()
        assert [tuple(row) for row in rows] == [("20261216T101500Z_HOST_old001", "passed", None)]
    finally:
        conn.close()
    assert database_owner(db_path) == "Acme QA"


def test_database_without_a_project_name_is_claimed_by_the_first_name(tmp_path: Path) -> None:
    db_path = database_path(tmp_path)
    ensure_database(db_path)

    ensure_database(db_path, project_name="Acme QA")

    assert database_owner(db_path) == "Acme QA"


@pytest.mark.parametrize(
    "other_name",
    ["Acme-QA", "acme qa", "Acme  QA", "Acme QA "],
    ids=["punctuation", "case", "double-space", "trailing-space"],
)
def test_other_project_name_is_refused_without_writing(tmp_path: Path, other_name: str) -> None:
    db_path = database_path(tmp_path)
    ensure_database(db_path, project_name="Acme QA")
    before = hashlib.sha256(db_path.read_bytes()).hexdigest()

    with pytest.raises(DatabaseOwnerError) as exc_info:
        ensure_database(db_path, project_name=other_name)

    message = str(exc_info.value)
    assert message == (
        f"The work folder's database belongs to project 'Acme QA', not '{other_name}'; "
        "rename the project, or set work_folder and output_folder for one of them"
    )
    assert hashlib.sha256(db_path.read_bytes()).hexdigest() == before
    # A read-only open of a WAL database may leave SQLite's own empty -wal and -shm index files.
    wal = tmp_path / f"{DB_FILENAME}-wal"
    assert not wal.exists() or wal.stat().st_size == 0
    assert database_owner(db_path) == "Acme QA"


def test_other_project_name_is_refused_before_a_pending_migration(tmp_path: Path) -> None:
    db_path = database_path(tmp_path)
    ensure_database(db_path, project_name="Acme QA")
    before = hashlib.sha256(db_path.read_bytes()).hexdigest()
    later = Migration(version=7, name="0007_later.sql", sql="CREATE TABLE later (id INT);")

    with pytest.raises(DatabaseOwnerError):
        ensure_database(db_path, migrations=[*load_migrations(), later], project_name="Acme-QA")

    assert hashlib.sha256(db_path.read_bytes()).hexdigest() == before


@pytest.mark.parametrize("suffix", ["", "-wal"], ids=["database", "wal"])
def test_linked_database_file_is_refused(tmp_path: Path, suffix: str) -> None:
    db_path = database_path(tmp_path / "work")
    elsewhere = database_path(tmp_path / "elsewhere")
    ensure_database(elsewhere)
    db_path.parent.mkdir()
    if suffix:
        ensure_database(db_path)
    link = db_path.with_name(db_path.name + suffix)
    try:
        link.symlink_to(elsewhere)
    except OSError:
        pytest.skip("creating a symbolic link needs a privilege this account lacks")

    with pytest.raises(DatabaseError, match="must be a regular file"):
        ensure_database(db_path)


@pytest.mark.parametrize("suffix", ["", "-wal"], ids=["database", "wal"])
def test_hard_linked_database_file_is_refused_before_anything_is_written(
    tmp_path: Path, suffix: str
) -> None:
    # Publishing refuses a second hard link, so recording into one must refuse it too.
    db_path = database_path(tmp_path / "work")
    db_path.parent.mkdir()
    ensure_database(db_path)
    linked = db_path.with_name(db_path.name + suffix)
    if suffix:
        linked.write_bytes(b"")
    try:
        os.link(linked, tmp_path / "second-name")
    except OSError:
        pytest.skip("this file system has no hard links")
    before = db_path.read_bytes()

    with pytest.raises(DatabaseError, match="must be a regular file"):
        ensure_database(db_path)
    with pytest.raises(DatabaseError, match="must be a regular file"):
        check_database_files(db_path)
    assert db_path.read_bytes() == before


def test_database_reached_through_a_linked_parent_is_used(tmp_path: Path) -> None:
    # resolve_folders follows a link above the work folder; only the database files are checked.
    (real := tmp_path / "real").mkdir()
    linked = tmp_path / "linked"
    try:
        linked.symlink_to(real, target_is_directory=True)
    except OSError:
        pytest.skip("creating a symbolic link needs a privilege this account lacks")

    ensure_database(database_path(linked / "work"))

    assert check_database_files(database_path(real / "work")) is True


def test_check_database_files_says_whether_the_database_exists(tmp_path: Path) -> None:
    db_path = database_path(tmp_path)
    assert check_database_files(db_path) is False
    ensure_database(db_path)
    assert check_database_files(db_path) is True


def test_sidecar_paths_name_every_sqlite_sidecar(tmp_path: Path) -> None:
    db_path = tmp_path / "automation.sqlite"
    assert SIDECAR_SUFFIXES == ("-wal", "-shm", "-journal")
    assert sidecar_paths(db_path) == (
        tmp_path / "automation.sqlite-wal",
        tmp_path / "automation.sqlite-shm",
        tmp_path / "automation.sqlite-journal",
    )


def test_has_table_finds_only_existing_tables(tmp_path: Path) -> None:
    db_path = database_path(tmp_path)
    ensure_database(db_path)
    conn = connect_database(db_path)
    try:
        assert has_table(conn, "runs")
        assert not has_table(conn, "no_such_table")
        assert not has_table(conn, "runs' OR '1'='1")
    finally:
        conn.close()


def _application_id(db_path: Path) -> int:
    conn = connect_database(db_path)
    try:
        return int(conn.execute("PRAGMA application_id").fetchone()[0])
    finally:
        conn.close()


def test_project_application_id_is_a_fixed_hash_of_the_exact_name() -> None:
    # Backups written by older versions are compared with this value, so it must never change.
    assert project_application_id("Acme QA") == -1231874059
    assert project_application_id("Acme-QA") != project_application_id("Acme QA")
    assert project_application_id("acme qa") != project_application_id("Acme QA")


def test_claim_records_the_project_id_in_the_header(tmp_path: Path) -> None:
    db_path = database_path(tmp_path)
    ensure_database(db_path)
    assert _application_id(db_path) == 0

    ensure_database(db_path, project_name="Acme QA")
    before = hashlib.sha256(db_path.read_bytes()).hexdigest()
    ensure_database(db_path, project_name="Acme QA")

    assert _application_id(db_path) == project_application_id("Acme QA")
    assert hashlib.sha256(db_path.read_bytes()).hexdigest() == before


def test_schema_four_history_gets_the_project_id_when_claimed(tmp_path: Path) -> None:
    db_path = database_path(tmp_path)
    ensure_database(db_path, migrations=load_migrations()[:4])
    _insert_passed_run(db_path, "20261216T101500Z_HOST_old001")

    ensure_database(db_path, project_name="Acme QA")

    assert _application_id(db_path) == project_application_id("Acme QA")
    conn = connect_database(db_path)
    try:
        assert conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 1
    finally:
        conn.close()
