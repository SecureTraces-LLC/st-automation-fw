from __future__ import annotations

import asyncio
import contextlib
import errno
import hashlib
import logging
import os
import sqlite3
import stat
import sys
import threading
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from nicegui import app as nicegui_app

from sta_fw import backup
from sta_fw.backup import (
    BACKUPS_DIRNAME,
    BackupError,
    RestoreResult,
    _copy_regular_file_to_local,
    _is_local_temp,
    backup_name,
    ensure_project_database,
    restore_backup,
    restore_project_database,
    save_backup,
    save_run_backup,
    write_backup,
)
from sta_fw.config import AppEnvironment, EnvironmentConfig, Project, ProjectSettings
from sta_fw.dashboard.app import (
    _backup_database_on_close,
    _close_on_shutdown,
    _restore_database_on_start,
    build_dashboard,
)
from sta_fw.database import (
    DB_FILENAME,
    SIDECAR_SUFFIXES,
    DatabaseError,
    check_database_files,
    connect_database,
    connect_readonly,
    database_owner,
    database_path,
    ensure_database,
    load_migrations,
    project_application_id,
    read_user_version,
    write_transaction,
)
from sta_fw.folders import FolderProblem, Folders
from sta_fw.masking import MAX_STORED_CHARS, Masker
from sta_fw.runlock import try_file_lock, wait_for_file_lock


def _insert_run(db_path: Path, run_id: str, *, state: str = "passed") -> None:
    conn = connect_database(db_path)
    try:
        with write_transaction(conn):
            conn.execute(
                "INSERT INTO runs ("
                "run_id, machine, user_name, environment, selection, parallel_limit, "
                "browser, framework_version, started_at, state"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    run_id,
                    "QA-LAPTOP-1",
                    "alice",
                    "qa",
                    "all",
                    1,
                    "chromium",
                    "0.1.0",
                    "2026-12-16T10:15:00.000000Z",
                    state,
                ),
            )
    finally:
        conn.close()


def _make_backup_file(
    tmp_path: Path,
    backups_dir: Path,
    filename: str,
    run_id: str,
    *,
    mtime: float,
    schema_version: int | None = None,
    project_name: str | None = None,
) -> Path:
    src_work = tmp_path / f"src_{run_id}"
    src_work.mkdir(parents=True, exist_ok=True)
    db_path = database_path(src_work)
    ensure_database(
        db_path, migrations=load_migrations()[:schema_version], project_name=project_name
    )
    _insert_run(db_path, run_id)
    written = write_backup(
        db_path,
        backups_dir,
        work_folder=src_work,
        user="seed",
        machine="host",
    )
    target = backups_dir / filename
    written.replace(target)
    os.utime(target, (mtime, mtime))
    return target


def _run_ids(db_path: Path) -> list[str]:
    conn = connect_readonly(db_path)
    try:
        rows = conn.execute("SELECT run_id FROM runs ORDER BY run_id").fetchall()
        return [str(row["run_id"]) for row in rows]
    finally:
        conn.close()


def _make_project(root: Path) -> Project:
    envs = {
        "qa": EnvironmentConfig(
            apps={
                "shop": AppEnvironment(
                    ui_url="https://qa.shop.example",
                    api_url="https://qa.shop.example/api",
                )
            }
        )
    }
    return Project(
        root=root,
        settings=ProjectSettings(name="Demo Project", allure_report=False),
        environments=envs,
        apps=("shop",),
    )


@pytest.mark.parametrize(
    ("user", "machine", "expected"),
    [
        ("jdoe", "QA-LAPTOP-3", "jdoe_QA-LAPTOP-3.sqlite"),
        ("john.doe", "qa laptop.corp/3", "john-doe_qa-laptop-corp-3.sqlite"),
        ("DOMAIN\\jane_smith", "host_01/eu.west", "DOMAIN-jane-smith_host-01-eu-west.sqlite"),
        ("alice  bob", "my..pc///1", "alice-bob_my-pc-1.sqlite"),
        ("..//  ", "___", "user_machine.sqlite"),
        ("", "", "user_machine.sqlite"),
        ("u" * 40, "m" * 40, f"{'u' * 30}_{'m' * 30}.sqlite"),
        ("ab" + "-" * 27 + "cd", "x_y", "ab-cd_x-y.sqlite"),
        ("Jörg", "Rechner-Müller", "J-rg_Rechner-M-ller.sqlite"),
    ],
    ids=[
        "plain",
        "spaces-dots-slashes",
        "backslashes-and-underscores",
        "repeated-separators",
        "only-separators",
        "empty",
        "too-long",
        "dash-run-and-underscore",
        "non-ascii",
    ],
)
def test_backup_name(user: str, machine: str, expected: str) -> None:
    result = backup_name(user, machine)
    assert result == expected
    assert result.count("_") == 1


def test_write_backup_consistent_snapshot_excludes_uncommitted_rows_and_is_not_wal(
    tmp_path: Path,
) -> None:
    work = tmp_path / "work"
    backups = tmp_path / "output" / "demo" / BACKUPS_DIRNAME
    db_path = database_path(work)
    ensure_database(db_path)
    _insert_run(db_path, "20261216T101500Z_HOST_commit1")

    writer = connect_database(db_path)
    try:
        writer.execute("BEGIN IMMEDIATE")
        writer.execute(
            "INSERT INTO runs ("
            "run_id, machine, user_name, environment, selection, parallel_limit, "
            "browser, framework_version, started_at, state"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "20261216T101600Z_HOST_uncomm1",
                "QA-LAPTOP-1",
                "alice",
                "qa",
                "all",
                1,
                "chromium",
                "0.1.0",
                "2026-12-16T10:16:00.000000Z",
                "running",
            ),
        )

        written = write_backup(
            db_path,
            backups,
            work_folder=work,
            user="alice.qa",
            machine="QA-LAPTOP-1",
        )
    finally:
        if writer.in_transaction:
            writer.execute("ROLLBACK")
        writer.close()

    assert written == backups / "alice-qa_QA-LAPTOP-1.sqlite"
    assert written.is_file()
    assert sorted(p.name for p in backups.iterdir()) == ["alice-qa_QA-LAPTOP-1.sqlite"]
    assert not (backups / f"{written.name}-wal").exists()
    assert not (backups / f"{written.name}-shm").exists()
    assert not list(work.glob("backup-*.tmp*"))

    # Inspect a local copy so the test also never opens SQLite inside the backups folder.
    inspect_copy = tmp_path / "inspect.sqlite"
    inspect_copy.write_bytes(written.read_bytes())
    conn = connect_readonly(inspect_copy)
    try:
        journal = conn.execute("PRAGMA journal_mode").fetchone()
        assert journal is not None
        assert str(journal[0]).lower() == "delete"
        integrity = conn.execute("PRAGMA integrity_check").fetchall()
        assert len(integrity) == 1
        assert str(integrity[0][0]).lower() == "ok"
        ids = [str(row["run_id"]) for row in conn.execute("SELECT run_id FROM runs").fetchall()]
        assert ids == ["20261216T101500Z_HOST_commit1"]
    finally:
        conn.close()


def test_write_backup_failure_during_copy_preserves_previous_backup_and_cleans_temps(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    work = tmp_path / "work"
    backups = tmp_path / "output" / "demo" / BACKUPS_DIRNAME
    db_path = database_path(work)
    ensure_database(db_path)
    _insert_run(db_path, "20261216T101500Z_HOST_first01")

    first = write_backup(db_path, backups, work_folder=work, user="alice", machine="HOST")
    before_bytes = first.read_bytes()
    before_digest = hashlib.sha256(before_bytes).hexdigest()

    _insert_run(db_path, "20261216T102000Z_HOST_second2")

    def _failing_copy(_src: Path, dst: Path, *, base: Path) -> None:
        dst.write_bytes(b"partial-corrupt-payload")
        raise OSError(errno.ENOSPC, "No space left on device", str(dst))

    monkeypatch.setattr("sta_fw.backup._copy_file_synced", _failing_copy)

    with pytest.raises(BackupError, match="output folder") as exc_info:
        write_backup(db_path, backups, work_folder=work, user="alice", machine="HOST")

    assert str(tmp_path) not in str(exc_info.value)
    assert hashlib.sha256(first.read_bytes()).hexdigest() == before_digest
    assert sorted(p.name for p in backups.iterdir()) == ["alice_HOST.sqlite"]
    assert not list(work.glob("backup-*.tmp*"))


def test_write_backup_missing_database_raises_without_absolute_path(tmp_path: Path) -> None:
    work = tmp_path / "work"
    backups = tmp_path / "output" / "demo" / BACKUPS_DIRNAME

    with pytest.raises(BackupError, match="does not exist") as exc_info:
        write_backup(
            database_path(work),
            backups,
            work_folder=work,
            user="alice",
            machine="HOST",
        )

    assert str(tmp_path) not in str(exc_info.value)
    assert not backups.exists()


def test_backup_and_restore_never_open_sqlite_inside_backups_folder(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    work_a = tmp_path / "work_a"
    work_b = tmp_path / "work_b"
    backups = tmp_path / "output" / "demo" / BACKUPS_DIRNAME
    db_a = database_path(work_a)
    ensure_database(db_a)
    _insert_run(db_a, "20261216T101500Z_HOST_iso001")

    opened_targets: list[str] = []
    real_connect = sqlite3.connect

    def _spy_connect(database: Any, *args: Any, **kwargs: Any) -> sqlite3.Connection:
        opened_targets.append(str(database))
        conn: sqlite3.Connection = real_connect(database, *args, **kwargs)
        return conn

    monkeypatch.setattr(sqlite3, "connect", _spy_connect)

    write_backup(db_a, backups, work_folder=work_a, user="alice", machine="HOST")
    result = restore_backup(work_b, backups, user="alice", machine="HOST")

    assert result == RestoreResult(restored_from="alice_HOST.sqlite", skipped=())
    backups_marker = backups.resolve().as_posix()
    for target in opened_targets:
        assert backups_marker not in target.replace("\\", "/")


def test_restore_prefers_this_users_newest_over_other_users_newer(tmp_path: Path) -> None:
    backups = tmp_path / "backups"
    work = tmp_path / "work"
    _make_backup_file(tmp_path, backups, "alice_OLD-PC.sqlite", "run-alice-old", mtime=1_000.0)
    _make_backup_file(tmp_path, backups, "alice_NEW-PC.sqlite", "run-alice-new", mtime=2_000.0)
    _make_backup_file(tmp_path, backups, "bob_LATEST.sqlite", "run-bob-latest", mtime=3_000.0)

    result = restore_backup(work, backups, user="alice", machine="RESET-PC")

    assert result == RestoreResult(restored_from="alice_NEW-PC.sqlite", skipped=())
    assert _run_ids(database_path(work)) == ["run-alice-new"]
    assert not list(work.glob("restore-*.tmp*"))


def test_restore_uses_anyones_newest_when_user_has_no_backup(tmp_path: Path) -> None:
    backups = tmp_path / "backups"
    work = tmp_path / "work"
    _make_backup_file(tmp_path, backups, "bob_PC1.sqlite", "run-bob-1", mtime=1_000.0)
    _make_backup_file(tmp_path, backups, "carol_PC2.sqlite", "run-carol-2", mtime=2_000.0)

    result = restore_backup(work, backups, user="alice", machine="RESET-PC")

    assert result == RestoreResult(restored_from="carol_PC2.sqlite", skipped=())
    assert _run_ids(database_path(work)) == ["run-carol-2"]
    assert not list(work.glob("restore-*.tmp*"))


def test_restore_skips_damaged_newer_version_and_empty_and_uses_next(tmp_path: Path) -> None:
    backups = tmp_path / "backups"
    backups.mkdir()
    work = tmp_path / "work"

    garbage = backups / "alice_GARBAGE.sqlite"
    garbage.write_bytes(b"definitely not a sqlite database payload!")
    os.utime(garbage, (5_000.0, 5_000.0))

    newer = backups / "alice_NEWER.sqlite"
    newer_conn = sqlite3.connect(newer)
    try:
        newer_conn.execute("CREATE TABLE keep (id INTEGER PRIMARY KEY)")
        newer_conn.execute("PRAGMA user_version = 99")
        newer_conn.commit()
    finally:
        newer_conn.close()
    os.utime(newer, (4_000.0, 4_000.0))

    empty_zero = backups / "alice_EMPTY.sqlite"
    empty_zero.write_bytes(b"")
    os.utime(empty_zero, (3_000.0, 3_000.0))

    zero_version = backups / "alice_UNINIT.sqlite"
    zv_conn = sqlite3.connect(zero_version)
    try:
        zv_conn.execute("CREATE TABLE unused (id INTEGER PRIMARY KEY)")
        zv_conn.commit()
    finally:
        zv_conn.close()
    os.utime(zero_version, (2_000.0, 2_000.0))

    _make_backup_file(tmp_path, backups, "alice_GOOD.sqlite", "run-good-1", mtime=1_000.0)

    result = restore_backup(work, backups, user="alice", machine="RESET-PC")

    assert result == RestoreResult(
        restored_from="alice_GOOD.sqlite",
        skipped=(
            ("alice_GARBAGE.sqlite", "damaged"),
            ("alice_NEWER.sqlite", "made by a newer framework"),
            ("alice_EMPTY.sqlite", "empty"),
            ("alice_UNINIT.sqlite", "empty"),
        ),
    )
    assert _run_ids(database_path(work)) == ["run-good-1"]
    assert not list(work.glob("restore-*.tmp*"))


def test_restore_migrates_older_user_version(tmp_path: Path) -> None:
    backups = tmp_path / "backups"
    work = tmp_path / "work"
    _make_backup_file(
        tmp_path, backups, "alice_OLD.sqlite", "run-v1-keep", mtime=1_000.0, schema_version=1
    )
    result = restore_backup(work, backups, user="alice", machine="RESET-PC")

    assert result == RestoreResult(restored_from="alice_OLD.sqlite", skipped=())
    restored_db = database_path(work)
    conn = connect_readonly(restored_db)
    try:
        assert read_user_version(conn) == 6
        row = conn.execute(
            "SELECT run_id, source, publish_state, run_json_sha256 FROM runs WHERE run_id = ?",
            ("run-v1-keep",),
        ).fetchone()
        assert row is not None
        assert tuple(row) == ("run-v1-keep", "own", "not published", None)
        tables = {
            r[0]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
        }
        assert "published_run_issues" in tables
    finally:
        conn.close()
    assert not list(work.glob("restore-*.tmp*"))


def test_restore_reports_refused_candidates_and_ignores_non_matching_entries(
    tmp_path: Path,
) -> None:
    backups = tmp_path / "backups"
    backups.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    outside_backup = _make_backup_file(
        tmp_path, outside, "alice_OUTSIDE.sqlite", "run-outside", mtime=9_000.0
    )

    link_candidate = backups / "alice_LINK.sqlite"
    try:
        link_candidate.symlink_to(outside_backup)
    except OSError:
        pytest.skip("symlinks are not permitted in this environment")

    (backups / "not-matching.sqlite").write_bytes(outside_backup.read_bytes())
    (backups / "alice_PC.sqlite.tmp-abc").write_bytes(outside_backup.read_bytes())
    (backups / "alice_DIR.sqlite").mkdir()
    _make_backup_file(tmp_path, backups, "bob_REAL.sqlite", "run-bob-real", mtime=1_000.0)

    work = tmp_path / "work"
    result = restore_backup(work, backups, user="alice", machine="PC")

    assert result.restored_from == "bob_REAL.sqlite"
    assert sorted(result.skipped) == [
        ("alice_DIR.sqlite", "not a regular file with one name"),
        ("alice_LINK.sqlite", "not a regular file with one name"),
    ]
    assert _run_ids(database_path(work)) == ["run-bob-real"]


def test_restore_refuses_when_database_already_exists(tmp_path: Path) -> None:
    work = tmp_path / "work"
    backups = tmp_path / "backups"
    ensure_database(database_path(work))
    _make_backup_file(tmp_path, backups, "alice_PC.sqlite", "run-1", mtime=1_000.0)

    with pytest.raises(BackupError, match="The work folder already has a database"):
        restore_backup(work, backups, user="alice", machine="PC")


def test_restore_with_no_backups_returns_none_and_leaves_missing_work_folder_uncreated(
    tmp_path: Path,
) -> None:
    work = tmp_path / "work"
    missing_backups = tmp_path / "missing_backups"

    missing_res = restore_backup(work, missing_backups, user="alice", machine="PC")
    assert missing_res == RestoreResult(restored_from=None, skipped=())
    assert not work.exists()

    empty_backups = tmp_path / "empty_backups"
    empty_backups.mkdir()
    empty_res = restore_backup(work, empty_backups, user="alice", machine="PC")
    assert empty_res == RestoreResult(restored_from=None, skipped=())
    assert not work.exists()


def test_restore_with_only_damaged_backups_returns_none_and_leaves_no_temp_files(
    tmp_path: Path,
) -> None:
    work = tmp_path / "work"
    backups = tmp_path / "backups"
    backups.mkdir()
    (backups / "alice_BAD.sqlite").write_bytes(b"corrupt")

    result = restore_backup(work, backups, user="alice", machine="PC")

    assert result == RestoreResult(restored_from=None, skipped=(("alice_BAD.sqlite", "damaged"),))
    assert not (work / DB_FILENAME).exists()
    assert not work.exists()


def test_dashboard_restore_on_start_and_backup_on_close_helpers(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "repo"
    (repo / "apps" / "shop").mkdir(parents=True)
    (repo / "environments").mkdir(parents=True)
    (repo / "automation.yaml").write_text(
        "name: Demo Project\nallure_report: false\n",
        encoding="utf-8",
    )
    (repo / "environments" / "qa.yaml").write_text(
        "production: false\napps:\n  shop:\n    ui_url: https://qa.shop.example\n",
        encoding="utf-8",
    )

    out_root = tmp_path / "out"
    work = tmp_path / "work"
    monkeypatch.setenv("STA_FW_OUTPUT_FOLDER", str(out_root))
    monkeypatch.setenv("STA_FW_WORK_FOLDER", str(work))
    monkeypatch.setattr("sta_fw.backup.current_os_user", lambda: "alice")
    monkeypatch.setattr("sta_fw.backup.current_machine", lambda: "QA-PC")

    project = _make_project(repo)
    folders = Folders(output_root=out_root, output=out_root / "Demo-Project", work=work)
    backups_dir = folders.output / BACKUPS_DIRNAME
    _make_backup_file(tmp_path, backups_dir, "alice_OLD.sqlite", "run-restored-1", mtime=1_000.0)

    assert _restore_database_on_start(project, folders)
    assert _run_ids(database_path(work)) == ["run-restored-1"]

    # Second start sees the existing database and does nothing.
    assert _restore_database_on_start(project, folders)

    # Close writes a fresh backup containing any newly recorded run.
    _insert_run(database_path(work), "run-new-2")
    written = _backup_database_on_close(repo)
    assert written == backups_dir / "alice_QA-PC.sqlite"
    assert written is not None
    inspect_copy = tmp_path / "close_copy.sqlite"
    inspect_copy.write_bytes(written.read_bytes())
    assert _run_ids(inspect_copy) == ["run-new-2", "run-restored-1"]

    # Failure on close logs quietly without raising or leaking paths.
    def _fail_write(*_args: object, **_kwargs: object) -> Path:
        raise BackupError("Could not write backup to the output folder")

    monkeypatch.setattr("sta_fw.backup.write_backup", _fail_write)
    with caplog.at_level(logging.WARNING, logger="sta_fw.dashboard.app"):
        assert _backup_database_on_close(repo) is None
    assert any("backup" in rec.message.lower() for rec in caplog.records)
    assert all(str(tmp_path) not in rec.message for rec in caplog.records)

    # Restore failure logs quietly without raising, and misplaced work folder is skipped.
    bad_work = repo / "work_inside_repo"
    bad_folders = Folders(output_root=out_root, output=out_root / "Demo-Project", work=bad_work)
    assert not _restore_database_on_start(project, bad_folders)
    assert not bad_work.exists()

    def _fail_restore(*_args: object, **_kwargs: object) -> RestoreResult:
        raise BackupError("Could not read backups from the output folder")

    new_work = tmp_path / "new_work"
    new_folders = Folders(output_root=out_root, output=out_root / "Demo-Project", work=new_work)
    monkeypatch.setattr("sta_fw.backup.restore_backup", _fail_restore)
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="sta_fw.dashboard.app"):
        assert not _restore_database_on_start(project, new_folders)
    assert any("restore" in rec.message.lower() for rec in caplog.records)
    assert all(str(tmp_path) not in rec.message for rec in caplog.records)


def test_build_dashboard_registers_shutdown_backup_once_and_runs_via_io_bound(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original_middleware = list(nicegui_app.user_middleware)
    original_shutdown = list(nicegui_app._shutdown_handlers)
    called: list[Path] = []
    io_bound_called = False

    async def _fake_io_bound(fn: Any, *args: Any, **kwargs: Any) -> Any:
        nonlocal io_bound_called
        io_bound_called = True
        return fn(*args, **kwargs)

    monkeypatch.setattr("sta_fw.dashboard.app.run.io_bound", _fake_io_bound)
    monkeypatch.setattr(
        "sta_fw.dashboard.app._backup_database_on_close",
        lambda root: called.append(root),
    )
    try:
        build_dashboard(tmp_path / "proj_a", 8765)
        build_dashboard(tmp_path / "proj_b", 8766)
        count = sum(1 for h in nicegui_app._shutdown_handlers if h is _close_on_shutdown)
        assert count == 1
        with ThreadPoolExecutor(max_workers=1) as pool:
            pool.submit(asyncio.run, _close_on_shutdown()).result()
        assert io_bound_called
        assert called == [tmp_path / "proj_b"]
    finally:
        nicegui_app.user_middleware = original_middleware
        nicegui_app._shutdown_handlers[:] = original_shutdown


@pytest.mark.parametrize(
    "leftovers",
    [
        ("automation.sqlite-wal",),
        ("automation.sqlite-shm",),
        ("automation.sqlite-journal",),
        ("automation.sqlite-wal", "automation.sqlite-shm"),
    ],
    ids=["wal", "shm", "journal", "wal-and-shm"],
)
def test_restore_refuses_next_to_leftover_database_files_and_keeps_them(
    tmp_path: Path, leftovers: tuple[str, ...]
) -> None:
    work = tmp_path / "work"
    work.mkdir()
    backups = tmp_path / "backups"
    _make_backup_file(tmp_path, backups, "alice_PC.sqlite", "run-1", mtime=1_000.0)
    for name in leftovers:
        (work / name).write_bytes(b"stale log")

    with pytest.raises(BackupError) as exc_info:
        restore_backup(work, backups, user="alice", machine="PC")

    message = str(exc_info.value)
    assert message == (
        f"The work folder has leftover database files ({', '.join(sorted(leftovers))}); "
        "remove them before restoring"
    )
    assert str(tmp_path) not in message
    assert not database_path(work).exists()
    for name in leftovers:
        assert (work / name).read_bytes() == b"stale log"
    assert not list(work.glob("restore-*.tmp*"))


def _make_unusable_snapshot_db(db_path: Path, *, kind: str) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    try:
        if kind == "version-zero":
            conn.execute("CREATE TABLE runs (run_id TEXT PRIMARY KEY)")
        elif kind == "newer-version":
            conn.execute("CREATE TABLE runs (run_id TEXT PRIMARY KEY)")
            conn.execute(f"PRAGMA user_version = {load_migrations()[-1].version + 1}")
        elif kind == "no-runs-table":
            conn.execute("CREATE TABLE other (id INTEGER PRIMARY KEY)")
            conn.execute("PRAGMA user_version = 1")
        conn.commit()
    finally:
        conn.close()


@pytest.mark.parametrize(
    "kind",
    ["version-zero", "newer-version", "no-runs-table"],
    ids=["version-zero", "newer-version", "no-runs-table"],
)
def test_write_backup_refuses_snapshot_that_is_not_usable_history(
    tmp_path: Path, kind: str
) -> None:
    good_work = tmp_path / "good_work"
    backups = tmp_path / "output" / "demo" / BACKUPS_DIRNAME
    good_db = database_path(good_work)
    ensure_database(good_db)
    _insert_run(good_db, "20261216T101500Z_HOST_good01")
    existing = write_backup(good_db, backups, work_folder=good_work, user="alice", machine="HOST")
    before = hashlib.sha256(existing.read_bytes()).hexdigest()

    bad_work = tmp_path / "bad_work"
    bad_db = database_path(bad_work)
    _make_unusable_snapshot_db(bad_db, kind=kind)

    with pytest.raises(BackupError) as exc_info:
        write_backup(bad_db, backups, work_folder=bad_work, user="alice", machine="HOST")

    assert str(tmp_path) not in str(exc_info.value)
    assert hashlib.sha256(existing.read_bytes()).hexdigest() == before
    assert sorted(p.name for p in backups.iterdir()) == ["alice_HOST.sqlite"]
    assert not list(bad_work.glob("backup-*.tmp*"))


def test_restore_skips_known_version_backup_without_runs_table_as_damaged(
    tmp_path: Path,
) -> None:
    backups = tmp_path / "backups"
    backups.mkdir()
    work = tmp_path / "work"
    no_runs = backups / "alice_NORUNS.sqlite"
    _make_unusable_snapshot_db(no_runs, kind="no-runs-table")
    os.utime(no_runs, (2_000.0, 2_000.0))
    _make_backup_file(tmp_path, backups, "alice_GOOD.sqlite", "run-good-1", mtime=1_000.0)

    result = restore_backup(work, backups, user="alice", machine="PC")

    assert result == RestoreResult(
        restored_from="alice_GOOD.sqlite",
        skipped=(("alice_NORUNS.sqlite", "damaged"),),
    )
    assert _run_ids(database_path(work)) == ["run-good-1"]


def _fail_local_write(original: Any) -> Any:
    def _open(self: Path, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
        if mode == "xb" and self.name.startswith("restore-"):
            raise OSError(errno.ENOSPC, "No space left on device", str(self))
        return original(self, mode, *args, **kwargs)

    return _open


def _fail_migration(*_args: object, **_kwargs: object) -> int:
    raise OSError(errno.ENOSPC, "No space left on device", "/somewhere/automation.sqlite")


def _fail_migration_sqlite_full(*_args: object, **_kwargs: object) -> int:
    exc = sqlite3.OperationalError("database or disk is full")
    exc.sqlite_errorcode = sqlite3.SQLITE_FULL
    raise exc


@pytest.mark.parametrize(
    "failure",
    ["staging-copy", "migration-os-error", "migration-disk-full"],
    ids=["staging-copy", "migration-os-error", "migration-disk-full"],
)
def test_restore_local_storage_error_aborts_without_installing_or_skipping(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    backups = tmp_path / "backups"
    work = tmp_path / "work"
    _make_backup_file(tmp_path, backups, "alice_NEW.sqlite", "run-new", mtime=2_000.0)
    _make_backup_file(tmp_path, backups, "alice_OLD.sqlite", "run-old", mtime=1_000.0)

    if failure == "staging-copy":
        monkeypatch.setattr(Path, "open", _fail_local_write(Path.open))
    elif failure == "migration-os-error":
        monkeypatch.setattr("sta_fw.backup.ensure_database", _fail_migration)
    else:
        monkeypatch.setattr("sta_fw.backup.ensure_database", _fail_migration_sqlite_full)

    with pytest.raises(BackupError, match="work folder") as exc_info:
        restore_backup(work, backups, user="alice", machine="PC")

    assert str(tmp_path) not in str(exc_info.value)
    assert "/somewhere" not in str(exc_info.value)
    assert not database_path(work).exists()
    assert not list(work.glob("restore-*.tmp*")) if work.exists() else True


def test_restore_unreadable_candidate_is_skipped_as_damaged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backups = tmp_path / "backups"
    work = tmp_path / "work"
    _make_backup_file(tmp_path, backups, "alice_NEW.sqlite", "run-new", mtime=2_000.0)
    _make_backup_file(tmp_path, backups, "alice_OLD.sqlite", "run-old", mtime=1_000.0)
    real_open = os.open

    def _deny_new(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
        if Path(path).name == "alice_NEW.sqlite":
            raise PermissionError(errno.EACCES, "Permission denied", str(path))
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr("sta_fw.backup.os.open", _deny_new)

    result = restore_backup(work, backups, user="alice", machine="PC")

    assert result == RestoreResult(
        restored_from="alice_OLD.sqlite",
        skipped=(("alice_NEW.sqlite", "damaged"),),
    )


@pytest.mark.parametrize(
    "target",
    ["folder_problems", "restore_backup"],
    ids=["folder-check", "restore"],
)
def test_dashboard_restore_on_start_survives_unexpected_errors_quietly(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    target: str,
) -> None:
    project = _make_project(tmp_path / "repo")
    folders = Folders(
        output_root=tmp_path / "out", output=tmp_path / "out" / "Demo-Project", work=tmp_path / "w"
    )

    def _boom(*_args: object, **_kwargs: object) -> Any:
        raise RuntimeError(f"unexpected in {tmp_path}")

    if target == "restore_backup":
        backups = folders.output / BACKUPS_DIRNAME
        backups.mkdir(parents=True)
        (backups / "alice_PC.sqlite").touch()
    module = "sta_fw.backup" if target == "restore_backup" else "sta_fw.dashboard.sources"
    monkeypatch.setattr(f"{module}.{target}", _boom)
    with caplog.at_level(logging.WARNING, logger="sta_fw.dashboard.app"):
        assert not _restore_database_on_start(project, folders)
    messages = [rec.getMessage() for rec in caplog.records]
    assert messages == [
        "Database restore failed: Could not restore database from the output folder"
    ]


@pytest.mark.parametrize(
    "target",
    ["folder_problems", "write_backup"],
    ids=["folder-check", "backup"],
)
def test_dashboard_backup_on_close_survives_unexpected_errors_quietly(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    target: str,
) -> None:
    repo = tmp_path / "repo"
    (repo / "apps" / "shop").mkdir(parents=True)
    (repo / "environments").mkdir(parents=True)
    (repo / "automation.yaml").write_text("name: Demo Project\n", encoding="utf-8")
    (repo / "environments" / "qa.yaml").write_text(
        "production: false\napps:\n  shop:\n    ui_url: https://qa.shop.example\n",
        encoding="utf-8",
    )
    work = tmp_path / "work"
    monkeypatch.setenv("STA_FW_OUTPUT_FOLDER", str(tmp_path / "out"))
    monkeypatch.setenv("STA_FW_WORK_FOLDER", str(work))
    ensure_database(database_path(work))

    def _boom(*_args: object, **_kwargs: object) -> Any:
        raise RuntimeError(f"unexpected in {tmp_path}")

    monkeypatch.setattr(f"sta_fw.backup.{target}", _boom)
    with caplog.at_level(logging.WARNING, logger="sta_fw.dashboard.app"):
        assert _backup_database_on_close(repo) is None
    messages = [rec.getMessage() for rec in caplog.records]
    assert messages == [
        "Database backup on close failed: Could not write backup to the output folder"
    ]


def _symlink_or_skip(link: Path, target: Path, *, directory: bool = False) -> None:
    try:
        link.symlink_to(target, target_is_directory=directory)
    except OSError:
        pytest.skip("creating a symbolic link needs a privilege this account lacks")


def _db_with_run(work: Path, run_id: str, *, project_name: str | None = None) -> Path:
    db_path = database_path(work)
    ensure_database(db_path, project_name=project_name)
    _insert_run(db_path, run_id)
    return db_path


def _backup_run_ids(backup: Path, scratch: Path) -> list[str]:
    scratch.write_bytes(backup.read_bytes())
    return _run_ids(scratch)


def test_write_backup_keeps_a_backup_made_by_a_newer_framework(tmp_path: Path) -> None:
    work = tmp_path / "work"
    backups = tmp_path / "backups"
    db_path = _db_with_run(work, "20261216T101500Z_HOST_older1")
    newer = tmp_path / "newer.sqlite"
    raw = sqlite3.connect(newer)
    try:
        raw.execute("CREATE TABLE runs (run_id TEXT)")
        raw.execute("PRAGMA user_version = 99")
        raw.commit()
    finally:
        raw.close()
    backups.mkdir()
    target = backups / backup_name("alice", "HOST")
    target.write_bytes(newer.read_bytes())
    before = target.read_bytes()

    with pytest.raises(BackupError, match="made by a newer framework"):
        write_backup(db_path, backups, work_folder=work, user="alice", machine="HOST")

    assert target.read_bytes() == before
    assert sorted(path.name for path in backups.iterdir()) == [target.name]


def test_write_backup_replaces_an_unreadable_old_backup(tmp_path: Path) -> None:
    work = tmp_path / "work"
    backups = tmp_path / "backups"
    db_path = _db_with_run(work, "20261216T101500Z_HOST_fresh1")
    backups.mkdir()
    (backups / backup_name("alice", "HOST")).write_bytes(b"not a database")

    written = write_backup(db_path, backups, work_folder=work, user="alice", machine="HOST")

    assert _backup_run_ids(written, tmp_path / "copy.sqlite") == ["20261216T101500Z_HOST_fresh1"]


def test_restore_never_replaces_a_database_a_run_created_meanwhile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folders = _acme_folders(tmp_path)
    backups = folders.output / BACKUPS_DIRNAME
    work = folders.work
    _make_backup_file(tmp_path, backups, "alice_PC.sqlite", "run-from-backup", mtime=1_000.0)
    run_db = tmp_path / "run" / DB_FILENAME
    _db_with_run(run_db.parent, "run-created-by-pytest")
    run_bytes = run_db.read_bytes()

    import sta_fw.backup as backup_module

    real_refuse = backup_module._refuse_leftover_sidecars
    calls = 0

    def _run_creates_database(db_path: Path) -> None:
        nonlocal calls
        real_refuse(db_path)
        calls += 1
        if calls == 2:
            db_path.write_bytes(run_bytes)

    monkeypatch.setattr(backup_module, "_refuse_leftover_sidecars", _run_creates_database)

    assert ensure_project_database(folders) == database_path(work)
    assert _run_ids(database_path(work)) == ["run-created-by-pytest"]
    assert not list(work.glob("restore-*.tmp*"))


@pytest.mark.skipif(sys.platform == "win32", reason="Windows rename already refuses replacement")
@pytest.mark.parametrize("concurrent", [True, False], ids=["concurrent-database", "no-database"])
def test_restore_without_hard_links_preserves_a_concurrent_database_or_refuses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, concurrent: bool
) -> None:
    folders = _acme_folders(tmp_path)
    backups = folders.output / BACKUPS_DIRNAME
    _make_backup_file(tmp_path, backups, "tester_PC.sqlite", "run-from-backup", mtime=1_000.0)
    db_path = database_path(folders.work)
    run_bytes = _db_with_run(tmp_path / "run", "run-created-by-pytest").read_bytes()
    lexists = os.path.lexists
    link_refused = False

    def no_hard_links(_src: Path, _dst: Path) -> None:
        nonlocal link_refused
        link_refused = True
        raise OSError(errno.EOPNOTSUPP, "Hard links are unavailable")

    def create_after_check(path: Path) -> bool:
        exists = lexists(path)
        if link_refused and path == db_path and not exists:
            db_path.write_bytes(run_bytes)
        return exists

    monkeypatch.setattr(os, "link", no_hard_links)
    if concurrent:
        monkeypatch.setattr(os.path, "lexists", create_after_check)
        assert ensure_project_database(folders) == db_path
        assert _run_ids(db_path) == ["run-created-by-pytest"]
    else:
        with pytest.raises(DatabaseError, match="does not support hard links"):
            ensure_project_database(folders)
        assert not db_path.exists()
    assert not list(folders.work.glob("restore-*.tmp*"))


@pytest.mark.parametrize("reader_opens", [False, True], ids=["installer-only", "concurrent-open"])
def test_restore_unlinks_the_temporary_name_during_install(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reader_opens: bool
) -> None:
    if sys.platform == "win32":
        pytest.skip("Windows installs with rename")
    work = tmp_path / "work"
    backups = tmp_path / "backups"
    _make_backup_file(tmp_path, backups, "alice_PC.sqlite", "run-saved", mtime=1_000.0)
    real_install = backup._install_new_file
    real_link = os.link

    def open_after_link(src: Path, dst: Path) -> None:
        real_link(src, dst)
        assert check_database_files(dst)

    def check_install(src: Path, dst: Path) -> None:
        real_install(src, dst)
        assert not src.exists()
        assert dst.stat().st_nlink == 1

    if reader_opens:
        monkeypatch.setattr(os, "link", open_after_link)
    monkeypatch.setattr(backup, "_install_new_file", check_install)

    assert restore_backup(work, backups, user="alice", machine="PC").restored_from == (
        "alice_PC.sqlite"
    )
    assert _run_ids(database_path(work)) == ["run-saved"]


def test_restore_reclaims_a_second_name_left_by_interrupted_install(tmp_path: Path) -> None:
    work = tmp_path / "work"
    db_path = _db_with_run(work, "run-saved")
    leftover = work / "restore-0123456789abcdef.sqlite.tmp"
    try:
        os.link(db_path, leftover)
    except OSError:
        pytest.skip("this file system has no hard links")
    unrelated = work / "restore-fedcba9876543210.sqlite.tmp"
    unrelated.write_bytes(b"a different staging file")

    with pytest.raises(BackupError, match="already has a database"):
        restore_backup(work, tmp_path / "backups", user="alice", machine="PC")

    assert not leftover.exists()
    assert unrelated.read_bytes() == b"a different staging file"
    assert db_path.stat().st_nlink == 1
    assert _run_ids(db_path) == ["run-saved"]


def test_two_project_restores_share_the_backup_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folders = _acme_folders(tmp_path)
    backups = folders.output / BACKUPS_DIRNAME
    _make_backup_file(tmp_path, backups, "alice_PC.sqlite", "run-saved", mtime=1_000.0)
    first_copy_started = threading.Event()
    second_lock_started = threading.Event()
    copies: list[Path] = []
    lock_path = folders.work / "backup.lock"

    @contextlib.contextmanager
    def watch_lock(path: Path) -> Iterator[bool]:
        assert path == lock_path
        if first_copy_started.is_set():
            second_lock_started.set()
        with wait_for_file_lock(path) as locked:
            yield locked

    def copy_while_locked(src: Path, dst: Path) -> bool:
        with try_file_lock(lock_path) as locked:
            assert not locked, "restore did not hold backup.lock while copying"
        copies.append(src)
        first_copy_started.set()
        assert second_lock_started.wait(timeout=5)
        return _copy_regular_file_to_local(src, dst)

    monkeypatch.setattr(backup, "wait_for_file_lock", watch_lock)
    monkeypatch.setattr(backup, "_copy_regular_file_to_local", copy_while_locked)

    with ThreadPoolExecutor(max_workers=2) as executor:
        first = executor.submit(ensure_project_database, folders)
        if not first_copy_started.wait(timeout=5):
            first.result(timeout=5)
            pytest.fail("the first restore never started copying")
        second = executor.submit(ensure_project_database, folders)
        db_path = first.result(timeout=10)
        assert second.result(timeout=10) == db_path

    assert copies == [backups / "alice_PC.sqlite"]
    assert _run_ids(db_path) == ["run-saved"]


@pytest.mark.parametrize("installed", [True, False], ids=["installed", "deadline"])
def test_restore_retries_after_a_lock_wait_expires(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, installed: bool
) -> None:
    folders = _acme_folders(tmp_path)
    folders.work.mkdir()
    db_path = database_path(folders.work)
    now = 0.0
    attempts = 0

    @contextlib.contextmanager
    def wait_for_lock(path: Path) -> Iterator[bool]:
        nonlocal now, attempts
        assert path == folders.work / "backup.lock"
        assert attempts < 3
        attempts += 1
        now += 10.0
        if installed and attempts == 2:
            assert _db_with_run(folders.work, "run-saved", project_name=folders.project_name) == (
                db_path
            )
        yield False

    monkeypatch.setattr(backup, "time", SimpleNamespace(monotonic=lambda: now))
    monkeypatch.setattr(backup, "wait_for_file_lock", wait_for_lock)
    monkeypatch.setattr(backup, "_RESTORE_LOCK_DEADLINE_SECONDS", 25.0)

    if installed:
        assert ensure_project_database(folders) == db_path
        assert _run_ids(db_path) == ["run-saved"]
        assert attempts == 2
    else:
        with pytest.raises(DatabaseError, match=r"Another backup or restore .* is still running"):
            ensure_project_database(folders)
        assert attempts == 3
        assert not db_path.exists()


def test_two_backups_at_once_publish_in_snapshot_order(tmp_path: Path) -> None:
    work = tmp_path / "work"
    backups = tmp_path / "backups"
    db_path = _db_with_run(work, "20261216T101500Z_HOST_first1")
    results: list[Path | BaseException] = []

    def _backup() -> None:
        try:
            results.append(
                write_backup(db_path, backups, work_folder=work, user="alice", machine="HOST")
            )
        except BaseException as exc:
            results.append(exc)

    with wait_for_file_lock(work / "backup.lock") as locked:
        assert locked
        waiting = threading.Thread(target=_backup)
        waiting.start()
        waiting.join(timeout=0.5)
        # Still waiting for the other backup: it has taken no snapshot yet.
        assert waiting.is_alive()
        _insert_run(db_path, "20261216T102000Z_HOST_second")
    waiting.join(timeout=30)

    assert not waiting.is_alive()
    assert len(results) == 1
    assert isinstance(results[0], Path)
    assert _backup_run_ids(results[0], tmp_path / "copy.sqlite") == [
        "20261216T101500Z_HOST_first1",
        "20261216T102000Z_HOST_second",
    ]


def test_backups_folder_that_is_a_link_is_refused(tmp_path: Path) -> None:
    work = tmp_path / "work"
    db_path = _db_with_run(work, "20261216T101500Z_HOST_link01")
    real_backups = tmp_path / "elsewhere"
    real_backups.mkdir()
    _make_backup_file(tmp_path, real_backups, "alice_PC.sqlite", "run-elsewhere", mtime=1_000.0)
    backups = tmp_path / "output" / BACKUPS_DIRNAME
    backups.parent.mkdir()
    _symlink_or_skip(backups, real_backups, directory=True)

    with pytest.raises(BackupError, match="backups folder must be a folder"):
        write_backup(db_path, backups, work_folder=work, user="alice", machine="HOST")
    with pytest.raises(BackupError, match="backups folder must be a folder"):
        restore_backup(tmp_path / "fresh", backups, user="alice", machine="PC")

    assert sorted(path.name for path in real_backups.iterdir()) == ["alice_PC.sqlite"]
    assert not (tmp_path / "fresh").exists()


def test_projects_output_folder_that_is_a_link_is_refused(tmp_path: Path) -> None:
    # <output>/<project> below the canonical output folder is checked like the backups folder.
    work = tmp_path / "work"
    db_path = _db_with_run(work, "20261216T101500Z_HOST_link02")
    real_project = tmp_path / "elsewhere"
    (real_project / BACKUPS_DIRNAME).mkdir(parents=True)
    output = tmp_path / "output"
    output.mkdir()
    _symlink_or_skip(output / "Demo", real_project, directory=True)
    backups = output / "Demo" / BACKUPS_DIRNAME

    with pytest.raises(BackupError, match="output folder must be a folder, not a link"):
        write_backup(db_path, backups, work_folder=work, user="alice", machine="HOST")
    with pytest.raises(BackupError, match="output folder must be a folder, not a link"):
        restore_backup(tmp_path / "fresh", backups, user="alice", machine="PC")

    assert list((real_project / BACKUPS_DIRNAME).iterdir()) == []
    assert not (tmp_path / "fresh").exists()


def test_backup_and_restore_through_a_linked_parent_of_the_output_folder(tmp_path: Path) -> None:
    # A link above the folders is the user's layout; resolve_folders follows it once.
    (real := tmp_path / "real").mkdir()
    linked = tmp_path / "linked"
    _symlink_or_skip(linked, real, directory=True)
    db_path = _db_with_run(linked / "work", "20261216T101500Z_HOST_link03")
    backups = linked / "output" / "Demo" / BACKUPS_DIRNAME

    written = write_backup(
        db_path, backups, work_folder=linked / "work", user="alice", machine="HOST"
    )
    result = restore_backup(linked / "fresh", backups, user="alice", machine="HOST")

    assert written == backups / "alice_HOST.sqlite"
    assert result.restored_from == written.name
    assert _run_ids(database_path(real / "fresh")) == ["20261216T101500Z_HOST_link03"]


def test_linked_work_database_is_neither_backed_up_nor_skipped_for_restore(
    tmp_path: Path,
) -> None:
    elsewhere = _db_with_run(tmp_path / "elsewhere", "20261216T101500Z_HOST_other1")
    work = tmp_path / "work"
    work.mkdir()
    _symlink_or_skip(database_path(work), elsewhere)
    backups = tmp_path / "out" / "Demo" / BACKUPS_DIRNAME

    with pytest.raises(BackupError, match="must be a regular file"):
        write_backup(database_path(work), backups, work_folder=work, user="a", machine="H")
    folders = Folders(tmp_path / "out", tmp_path / "out" / "Demo", work, "Demo")
    with pytest.raises(BackupError, match="must be a regular file"):
        restore_project_database(folders)

    assert not backups.exists()


def test_save_backup_skips_when_the_work_folder_has_a_problem(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    work = tmp_path / "work"
    db_path = _db_with_run(work, "20261216T101500Z_HOST_skip01")
    folders = Folders(tmp_path / "out", tmp_path / "out" / "Demo", work)
    monkeypatch.setattr(
        "sta_fw.backup.folder_problems",
        lambda *_args, **_kwargs: [
            FolderProblem("work", "Work folder must not be inside a git repository")
        ],
    )
    before = sorted(path.name for path in work.iterdir())

    outcome = save_backup(db_path, folders, tmp_path / "project")

    assert outcome.skipped == "Work folder must not be inside a git repository"
    assert outcome.path is None
    assert outcome.failed is None
    assert not (tmp_path / "out").exists()
    assert sorted(path.name for path in work.iterdir()) == before


def test_write_backup_gives_up_when_the_database_stays_locked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    work = tmp_path / "work"
    backups = tmp_path / "backups"
    db_path = _db_with_run(work, "20261216T101500Z_HOST_lock01")
    real_connect_readonly = connect_readonly

    def _no_busy_wait(path: Path, **_kwargs: object) -> sqlite3.Connection:
        return real_connect_readonly(path, busy_timeout_ms=0)

    monkeypatch.setattr("sta_fw.backup.connect_readonly", _no_busy_wait)
    ticks = iter(range(0, 10_000, 30))
    holder = sqlite3.connect(db_path, isolation_level=None)
    try:
        holder.execute("PRAGMA locking_mode = EXCLUSIVE")
        holder.execute("BEGIN EXCLUSIVE")
        holder.execute("DELETE FROM runs")
        with pytest.raises(BackupError, match="stayed locked"):
            write_backup(
                db_path,
                backups,
                work_folder=work,
                user="alice",
                machine="HOST",
                clock=lambda: float(next(ticks)),
            )
    finally:
        holder.close()

    assert not (backups / backup_name("alice", "HOST")).exists()
    assert not list(work.glob("backup-*.tmp*"))


@pytest.mark.skipif(sys.platform == "win32", reason="Windows has no folder fsync")
def test_write_backup_flushes_the_backups_folder_after_the_swap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    work = tmp_path / "work"
    backups = tmp_path / "backups"
    db_path = _db_with_run(work, "20261216T101500Z_HOST_sync01")
    synced: list[os.stat_result] = []
    real_fsync = os.fsync

    def _spy_fsync(fd: int) -> None:
        synced.append(os.fstat(fd))
        real_fsync(fd)

    monkeypatch.setattr(os, "fsync", _spy_fsync)

    write_backup(db_path, backups, work_folder=work, user="alice", machine="HOST")

    folder = backups.stat()
    assert any(stat.S_ISDIR(info.st_mode) and os.path.samestat(info, folder) for info in synced)


def test_candidate_swapped_for_another_file_after_the_check_is_not_copied(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    candidate = tmp_path / "alice_PC.sqlite"
    candidate.write_bytes(b"checked file")
    real_open = os.open

    def _swap_then_open(path: Any, flags: int, *args: Any) -> int:
        if Path(path) == candidate:
            replacement = tmp_path / "replacement"
            replacement.write_bytes(b"swapped file")
            replacement.replace(candidate)
        return real_open(path, flags, *args)

    monkeypatch.setattr(os, "open", _swap_then_open)

    assert not _copy_regular_file_to_local(candidate, tmp_path / "copy.tmp")
    assert not (tmp_path / "copy.tmp").exists()


def test_candidate_swapped_for_a_fifo_does_not_block_the_restore(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if sys.platform == "win32":
        pytest.skip("FIFOs are POSIX only")
    candidate = tmp_path / "alice_PC.sqlite"
    candidate.write_bytes(b"checked file")
    real_open = os.open

    def _swap_then_open(path: Any, flags: int, *args: Any) -> int:
        if Path(path) == candidate:
            candidate.unlink()
            os.mkfifo(candidate)
        return real_open(path, flags, *args)

    monkeypatch.setattr(os, "open", _swap_then_open)
    copied: list[bool] = []
    worker = threading.Thread(
        target=lambda: copied.append(_copy_regular_file_to_local(candidate, tmp_path / "copy.tmp")),
        daemon=True,
    )
    worker.start()
    worker.join(timeout=10)

    assert not worker.is_alive(), "opening the FIFO blocked"
    assert copied == [False]


def test_backup_and_restore_reclaim_temporary_files_a_killed_process_left(
    tmp_path: Path,
) -> None:
    work = tmp_path / "work"
    backups = tmp_path / "backups"
    db_path = _db_with_run(work, "20261216T101500Z_HOST_temp01")
    backups.mkdir()
    old = 1_000_000.0
    stale_local = work / "backup-0123456789abcdef.sqlite.tmp"
    stale_local_wal = work / "restore-0123456789abcdef.sqlite.tmp-wal"
    fresh_local = work / "backup-fedcba9876543210.sqlite.tmp"
    stale_remote = backups / "alice_HOST.sqlite.tmp-0123456789abcdef"
    others_remote = backups / "bob_HOST.sqlite.tmp-0123456789abcdef"
    unrelated = work / "notes.sqlite.tmp"
    for path in (stale_local, stale_local_wal, fresh_local, stale_remote, others_remote, unrelated):
        path.write_bytes(b"left behind")
    for path in (stale_local, stale_local_wal, stale_remote, others_remote, unrelated):
        os.utime(path, (old, old))

    write_backup(db_path, backups, work_folder=work, user="alice", machine="HOST")

    assert not stale_local.exists()
    assert not stale_local_wal.exists()
    assert not stale_remote.exists()
    assert fresh_local.exists()
    assert others_remote.exists()
    assert unrelated.exists()

    fresh_work = tmp_path / "fresh"
    fresh_work.mkdir()
    stale_restore = fresh_work / "restore-0123456789abcdef.sqlite.tmp"
    stale_restore.write_bytes(b"left behind")
    os.utime(stale_restore, (old, old))

    result = restore_backup(fresh_work, backups, user="alice", machine="HOST")

    assert result.restored_from == "alice_HOST.sqlite"
    assert not stale_restore.exists()


def test_restore_refuses_a_backup_recorded_for_another_project(tmp_path: Path) -> None:
    backups = tmp_path / "backups"
    work = tmp_path / "work"
    _make_backup_file(
        tmp_path, backups, "alice_PC.sqlite", "run-other", mtime=1_000.0, project_name="Acme-QA"
    )

    with pytest.raises(BackupError) as exc_info:
        restore_backup(work, backups, user="alice", machine="PC", project_name="Acme QA")

    assert str(exc_info.value) == (
        "The backup alice_PC.sqlite belongs to another project with the same folder name, "
        "not 'Acme QA'; rename the project, or set work_folder and output_folder for one of them"
    )
    assert not work.exists()


def test_restore_checks_the_recorded_name_when_the_header_names_no_project(
    tmp_path: Path,
) -> None:
    backups = tmp_path / "backups"
    work = tmp_path / "work"
    backup = _make_backup_file(
        tmp_path, backups, "alice_PC.sqlite", "run-other", mtime=1_000.0, project_name="Acme-QA"
    )
    header_cleared = bytearray(backup.read_bytes())
    header_cleared[68:72] = bytes(4)
    backup.write_bytes(bytes(header_cleared))
    os.utime(backup, (1_000.0, 1_000.0))

    with pytest.raises(BackupError) as exc_info:
        restore_backup(work, backups, user="alice", machine="PC", project_name="Acme QA")

    assert str(exc_info.value) == (
        "The backup belongs to project 'Acme-QA', not 'Acme QA'; rename the project, "
        "or set work_folder and output_folder for one of them"
    )
    assert not work.exists()


@pytest.mark.parametrize("other_name", ["Acme-QA", "acme qa"], ids=["punctuation", "case"])
def test_restore_skips_another_projects_backup_and_claims_an_unnamed_one(
    tmp_path: Path, other_name: str
) -> None:
    backups = tmp_path / "backups"
    work = tmp_path / "work"
    _make_backup_file(
        tmp_path, backups, "alice_NEW.sqlite", "run-other", mtime=2_000.0, project_name=other_name
    )
    _make_backup_file(tmp_path, backups, "alice_OLD.sqlite", "run-legacy", mtime=1_000.0)

    result = restore_backup(work, backups, user="alice", machine="PC", project_name="Acme QA")

    assert result == RestoreResult(
        restored_from="alice_OLD.sqlite",
        skipped=(("alice_NEW.sqlite", "made for another project"),),
    )
    assert _run_ids(database_path(work)) == ["run-legacy"]
    assert database_owner(database_path(work)) == "Acme QA"


def test_restore_project_database_restores_this_projects_backup(tmp_path: Path) -> None:
    out = tmp_path / "out"
    folders = Folders(out, out / "Acme-QA", tmp_path / "work", "Acme QA")
    _make_backup_file(
        tmp_path,
        folders.output / BACKUPS_DIRNAME,
        "alice_PC.sqlite",
        "run-mine",
        mtime=1_000.0,
        project_name="Acme QA",
    )

    restore_project_database(folders)

    assert _run_ids(database_path(folders.work)) == ["run-mine"]
    assert database_owner(database_path(folders.work)) == "Acme QA"


def test_dashboard_start_with_another_projects_database_writes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    (repo / "apps" / "shop").mkdir(parents=True)
    (repo / "environments").mkdir(parents=True)
    (repo / "automation.yaml").write_text("name: Demo Project\n", encoding="utf-8")
    (repo / "environments" / "qa.yaml").write_text(
        "production: false\napps:\n  shop:\n    ui_url: https://qa.shop.example\n",
        encoding="utf-8",
    )
    out = tmp_path / "out"
    work = tmp_path / "work"
    monkeypatch.setenv("STA_FW_OUTPUT_FOLDER", str(out))
    monkeypatch.setenv("STA_FW_WORK_FOLDER", str(work))
    db_path = _db_with_run(work, "20261216T101500Z_HOST_owned1", project_name="Demo-Project")
    folders = Folders(out, out / "Demo-Project", work, "Demo Project")
    before = db_path.read_bytes()

    _restore_database_on_start(_make_project(repo), folders)

    assert _backup_database_on_close(repo) is None
    assert db_path.read_bytes() == before
    assert not out.exists()


def _header_application_id(path: Path) -> int:
    return int.from_bytes(path.read_bytes()[68:72], "big", signed=True)


def test_backup_carries_the_project_id_and_replaces_this_projects_backup(tmp_path: Path) -> None:
    work = tmp_path / "work"
    backups = tmp_path / "backups"
    db_path = _db_with_run(work, "20261216T101500Z_HOST_first1", project_name="Acme QA")
    write_backup(
        db_path, backups, work_folder=work, user="alice", machine="HOST", project_name="Acme QA"
    )
    _insert_run(db_path, "20261216T102000Z_HOST_second")

    written = write_backup(
        db_path, backups, work_folder=work, user="alice", machine="HOST", project_name="Acme QA"
    )

    assert _header_application_id(written) == project_application_id("Acme QA")
    assert _backup_run_ids(written, tmp_path / "copy.sqlite") == [
        "20261216T101500Z_HOST_first1",
        "20261216T102000Z_HOST_second",
    ]


@pytest.mark.parametrize("other_name", ["Acme-QA", "acme qa"], ids=["punctuation", "case"])
def test_backup_never_replaces_another_projects_backup(tmp_path: Path, other_name: str) -> None:
    backups = tmp_path / "backups"
    other_db = _db_with_run(tmp_path / "other", "run-other", project_name=other_name)
    target = write_backup(
        other_db,
        backups,
        work_folder=tmp_path / "other",
        user="alice",
        machine="HOST",
        project_name=other_name,
    )
    before = target.read_bytes()
    work = tmp_path / "work"
    db_path = _db_with_run(work, "run-mine", project_name="Acme QA")

    with pytest.raises(BackupError) as exc_info:
        write_backup(
            db_path, backups, work_folder=work, user="alice", machine="HOST", project_name="Acme QA"
        )

    assert str(exc_info.value) == (
        "The backup alice_HOST.sqlite belongs to another project with the same folder name, "
        "not 'Acme QA'; set output_folder for one of them"
    )
    assert target.read_bytes() == before
    assert sorted(path.name for path in backups.iterdir()) == ["alice_HOST.sqlite"]
    assert not list(work.glob("backup-*.tmp*"))


def test_backup_replaces_an_unnamed_backup_from_before_project_ids(tmp_path: Path) -> None:
    backups = tmp_path / "backups"
    old_db = _db_with_run(tmp_path / "old", "run-old")
    target = write_backup(
        old_db, backups, work_folder=tmp_path / "old", user="alice", machine="HOST"
    )
    assert _header_application_id(target) == 0
    work = tmp_path / "work"
    db_path = _db_with_run(work, "run-mine", project_name="Acme QA")

    written = write_backup(
        db_path, backups, work_folder=work, user="alice", machine="HOST", project_name="Acme QA"
    )

    assert _header_application_id(written) == project_application_id("Acme QA")
    assert _backup_run_ids(written, tmp_path / "copy.sqlite") == ["run-mine"]


def test_save_backup_reports_another_projects_backup_and_keeps_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("sta_fw.backup.current_os_user", lambda: "alice")
    monkeypatch.setattr("sta_fw.backup.current_machine", lambda: "HOST")
    out = tmp_path / "out"
    folders = Folders(out, out / "Acme-QA", tmp_path / "work", "Acme QA")
    backups = folders.output / BACKUPS_DIRNAME
    other_db = _db_with_run(tmp_path / "other", "run-other", project_name="Acme-QA")
    target = write_backup(
        other_db,
        backups,
        work_folder=tmp_path / "other",
        user="alice",
        machine="HOST",
        project_name="Acme-QA",
    )
    before = target.read_bytes()
    db_path = _db_with_run(folders.work, "run-mine", project_name="Acme QA")
    monkeypatch.setattr("sta_fw.backup.folder_problems", lambda *_args, **_kwargs: [])

    outcome = save_backup(db_path, folders, tmp_path / "project")

    assert outcome.failed == (
        "The backup alice_HOST.sqlite belongs to another project with the same folder name, "
        "not 'Acme QA'; set output_folder for one of them"
    )
    assert target.read_bytes() == before


def test_restore_filters_another_projects_backup_by_its_header(tmp_path: Path) -> None:
    backups = tmp_path / "backups"
    work = tmp_path / "work"
    _make_backup_file(
        tmp_path, backups, "alice_NEW.sqlite", "run-other", mtime=2_000.0, project_name="Acme-QA"
    )
    _make_backup_file(
        tmp_path, backups, "alice_OLD.sqlite", "run-mine", mtime=1_000.0, project_name="Acme QA"
    )

    result = restore_backup(work, backups, user="alice", machine="PC", project_name="Acme QA")

    assert result == RestoreResult(
        restored_from="alice_OLD.sqlite",
        skipped=(("alice_NEW.sqlite", "made for another project"),),
    )
    assert _run_ids(database_path(work)) == ["run-mine"]


def test_history_from_schema_four_is_backed_up_with_the_project_id(tmp_path: Path) -> None:
    work = tmp_path / "work"
    backups = tmp_path / "backups"
    db_path = database_path(work)
    ensure_database(db_path, migrations=load_migrations()[:4])
    _insert_run(db_path, "20261216T101500Z_HOST_old001")

    ensure_database(db_path, project_name="Acme QA")
    written = write_backup(
        db_path, backups, work_folder=work, user="alice", machine="HOST", project_name="Acme QA"
    )

    assert _header_application_id(written) == project_application_id("Acme QA")
    assert _backup_run_ids(written, tmp_path / "copy.sqlite") == ["20261216T101500Z_HOST_old001"]
    restored = restore_backup(
        tmp_path / "fresh", backups, user="alice", machine="PC", project_name="Acme QA"
    )
    assert restored.restored_from == "alice_HOST.sqlite"
    assert _run_ids(database_path(tmp_path / "fresh")) == ["20261216T101500Z_HOST_old001"]


def _backup_note(db_path: Path, run_id: str) -> str | None:
    conn = connect_readonly(db_path)
    try:
        row = conn.execute("SELECT backup_note FROM runs WHERE run_id = ?", (run_id,)).fetchone()
    finally:
        conn.close()
    value: str | None = row["backup_note"]
    return value


def _failing_write_backup(reason: str) -> Any:
    def _fail(*_args: object, **_kwargs: object) -> Path:
        raise BackupError(reason)

    return _fail


def test_save_run_backup_keeps_the_masked_note_on_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_id = "20261216T101500Z_HOST_note01"
    folders = Folders(tmp_path / "out", tmp_path / "out" / "Demo", tmp_path / "work")
    db_path = _db_with_run(folders.work, run_id)
    other = "20261216T111500Z_HOST_note02"
    _insert_run(db_path, other)
    monkeypatch.setattr("sta_fw.backup.folder_problems", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(
        "sta_fw.backup.write_backup", _failing_write_backup("Disk full near synthetic-token-1")
    )

    note = save_run_backup(
        db_path, run_id, folders, tmp_path / "project", masker=Masker(["synthetic-token-1"])
    )

    assert note == "Backup failed: Disk full near ****"
    assert _backup_note(db_path, run_id) == note
    assert _backup_note(db_path, other) is None


def test_save_run_backup_records_a_skipped_backup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_id = "20261216T101500Z_HOST_note01"
    folders = Folders(tmp_path / "out", tmp_path / "out" / "Demo", tmp_path / "work")
    db_path = _db_with_run(folders.work, run_id)
    monkeypatch.setattr(
        "sta_fw.backup.folder_problems",
        lambda *_args, **_kwargs: [FolderProblem("output", "Output folder is offline")],
    )

    note = save_run_backup(db_path, run_id, folders, tmp_path / "project")

    assert note == "Backup skipped: Output folder is offline"
    assert _backup_note(db_path, run_id) == note


def test_save_run_backup_cuts_a_long_note_to_the_stored_length(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_id = "20261216T101500Z_HOST_note01"
    folders = Folders(tmp_path / "out", tmp_path / "out" / "Demo", tmp_path / "work")
    db_path = _db_with_run(folders.work, run_id)
    monkeypatch.setattr("sta_fw.backup.folder_problems", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(
        "sta_fw.backup.write_backup", _failing_write_backup("x" * (MAX_STORED_CHARS + 50))
    )

    note = save_run_backup(db_path, run_id, folders, tmp_path / "project")

    assert note is not None
    assert len(note) == MAX_STORED_CHARS
    assert note.startswith("Backup failed: xxx")
    assert _backup_note(db_path, run_id) == note


def test_a_written_backup_clears_an_earlier_note(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_id = "20261216T101500Z_HOST_note01"
    folders = Folders(tmp_path / "out", tmp_path / "out" / "Demo", tmp_path / "work")
    db_path = _db_with_run(folders.work, run_id)
    monkeypatch.setattr("sta_fw.backup.folder_problems", lambda *_args, **_kwargs: [])
    with monkeypatch.context() as patch:
        patch.setattr("sta_fw.backup.write_backup", _failing_write_backup("Disk full"))
        assert save_run_backup(db_path, run_id, folders, tmp_path / "project") is not None

    assert save_run_backup(db_path, run_id, folders, tmp_path / "project") is None

    assert _backup_note(db_path, run_id) is None
    assert (folders.output / BACKUPS_DIRNAME).is_dir()


def test_save_run_backup_reports_the_note_when_the_history_cannot_take_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folders = Folders(tmp_path / "out", tmp_path / "out" / "Demo", tmp_path / "work")
    db_path = database_path(folders.work)
    monkeypatch.setattr("sta_fw.backup.folder_problems", lambda *_args, **_kwargs: [])

    note = save_run_backup(db_path, "20261216T101500Z_HOST_note01", folders, tmp_path / "project")

    assert note == "Backup failed: Local database does not exist"
    assert not db_path.exists()


def test_restore_skips_a_hard_linked_backup(tmp_path: Path) -> None:
    backups = tmp_path / "backups"
    backups.mkdir()
    linked = _make_backup_file(tmp_path, backups, "alice_LINK.sqlite", "run-linked", mtime=9_000.0)
    try:
        os.link(linked, tmp_path / "second-name.sqlite")
    except OSError:
        pytest.skip("this file system has no hard links")
    _make_backup_file(tmp_path, backups, "bob_REAL.sqlite", "run-bob-real", mtime=1_000.0)

    result = restore_backup(tmp_path / "work", backups, user="alice", machine="PC")

    assert result == RestoreResult(
        restored_from="bob_REAL.sqlite",
        skipped=(("alice_LINK.sqlite", "not a regular file with one name"),),
    )
    assert _run_ids(database_path(tmp_path / "work")) == ["run-bob-real"]


def test_backup_is_not_written_over_a_hard_linked_backup(tmp_path: Path) -> None:
    work = tmp_path / "work"
    backups = tmp_path / "backups"
    backups.mkdir()
    db_path = _db_with_run(work, "20261216T101500Z_HOST_hard01")
    (target := backups / backup_name("alice", "HOST")).write_bytes(b"keep me")
    try:
        os.link(target, tmp_path / "second-name.sqlite")
    except OSError:
        pytest.skip("this file system has no hard links")

    with pytest.raises(BackupError, match="is a link or not a file"):
        write_backup(db_path, backups, work_folder=work, user="alice", machine="HOST")
    assert target.read_bytes() == b"keep me"


def test_local_temp_names_cover_every_sqlite_sidecar() -> None:
    for suffix in ("", *SIDECAR_SUFFIXES):
        assert _is_local_temp(f"backup-0123456789abcdef.sqlite.tmp{suffix}")
    assert not _is_local_temp("backup-0123456789abcdef.sqlite.tmp-other")


def _acme_folders(tmp_path: Path) -> Folders:
    out = tmp_path / "out"
    return Folders(out, out / "Acme-QA", tmp_path / "work", "Acme QA")


def test_ensure_project_database_restores_the_backup_before_creating(tmp_path: Path) -> None:
    folders = _acme_folders(tmp_path)
    _make_backup_file(
        tmp_path,
        folders.output / BACKUPS_DIRNAME,
        "alice_PC.sqlite",
        "run-mine",
        mtime=1_000.0,
        project_name="Acme QA",
    )

    db_path = ensure_project_database(folders)

    assert db_path == database_path(folders.work)
    assert _run_ids(db_path) == ["run-mine"]


def test_ensure_project_database_creates_a_new_history_without_backups(tmp_path: Path) -> None:
    folders = _acme_folders(tmp_path)

    db_path = ensure_project_database(folders)

    assert _run_ids(db_path) == []
    assert database_owner(db_path) == "Acme QA"


@pytest.mark.parametrize("make_backups_folder", [False, True], ids=["missing", "empty"])
def test_project_restore_with_no_backups_leaves_the_work_folder_missing(
    tmp_path: Path, make_backups_folder: bool
) -> None:
    folders = _acme_folders(tmp_path)
    if make_backups_folder:
        (folders.output / BACKUPS_DIRNAME).mkdir(parents=True)

    restore_project_database(folders)

    assert not folders.work.exists()


def test_ensure_project_database_creates_nothing_when_the_restore_fails(tmp_path: Path) -> None:
    folders = _acme_folders(tmp_path)
    backups = folders.output / BACKUPS_DIRNAME
    backups.mkdir(parents=True)
    (backups / "alice_PC.sqlite").write_bytes(b"not a database, or not readable yet")

    with pytest.raises(DatabaseError, match="Database restore failed: No usable database backup"):
        ensure_project_database(folders)
    with pytest.raises(DatabaseError, match="Database restore failed"):
        ensure_project_database(folders)

    assert not database_path(folders.work).exists()
    assert (backups / "alice_PC.sqlite").read_bytes() == b"not a database, or not readable yet"


@pytest.mark.parametrize("refusal", ["hard-link", "symlink", "reparse-point"])
def test_ensure_project_database_creates_nothing_when_all_backups_are_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, refusal: str
) -> None:
    folders = _acme_folders(tmp_path)
    backups = folders.output / BACKUPS_DIRNAME
    candidate = _make_backup_file(tmp_path, backups, "alice_PC.sqlite", "run-saved", mtime=1_000.0)
    extra_name = tmp_path / "extra-name"
    if refusal == "hard-link":
        try:
            os.link(candidate, extra_name)
        except OSError:
            pytest.skip("this file system has no hard links")
    elif refusal == "symlink":
        candidate.rename(extra_name)
        _symlink_or_skip(candidate, extra_name)
    else:
        real_lstat = Path.lstat

        def with_reparse_point(path: Path) -> os.stat_result:
            info = real_lstat(path)
            if path == candidate:
                return cast(
                    os.stat_result,
                    SimpleNamespace(
                        st_mode=info.st_mode,
                        st_nlink=info.st_nlink,
                        st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT,
                    ),
                )
            return info

        monkeypatch.setattr(Path, "lstat", with_reparse_point)

    with pytest.raises(DatabaseError, match="Database restore failed: No usable database backup"):
        ensure_project_database(folders)

    assert not database_path(folders.work).exists()
    assert candidate.exists()


def test_ensure_project_database_only_upgrades_an_existing_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folders = _acme_folders(tmp_path)
    db_path = _db_with_run(folders.work, "20261216T101500Z_HOST_have01")

    def no_restore(_folders: Folders) -> None:
        raise AssertionError("an existing history is never restored over")

    monkeypatch.setattr("sta_fw.backup.restore_project_database", no_restore)
    assert ensure_project_database(folders) == db_path
    assert _run_ids(db_path) == ["20261216T101500Z_HOST_have01"]


@pytest.mark.parametrize("operation", ["restore", "backup"])
def test_a_project_output_path_that_is_a_file_is_refused(tmp_path: Path, operation: str) -> None:
    # On Windows listing a folder below a file says "not found", which must not read as "no backup".
    (tmp_path / "Demo").write_text("blocker", encoding="utf-8")
    backups_folder = tmp_path / "Demo" / "backups"

    with pytest.raises(backup.BackupError, match="must be a folder, not a file"):
        backup._check_backups_folder(backups_folder)
    assert (tmp_path / "Demo").read_text(encoding="utf-8") == "blocker"


def test_a_missing_backups_folder_under_real_folders_means_no_backup(tmp_path: Path) -> None:
    assert (
        backup._list_backup_candidates(tmp_path / "Demo" / "backups", user="alice", machine="host")
        == []
    )
