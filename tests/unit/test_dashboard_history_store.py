from __future__ import annotations

import hashlib
import os
import platform
import stat
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest

from sta_fw.dashboard import history_store
from sta_fw.dashboard.history_store import (
    HistoryFileError,
    missing_tests,
    prepare_report_to_open,
    read_history,
    read_history_run,
    resolve_allure_report,
    resolve_report,
    resolve_trace,
    select_failed,
)
from sta_fw.database import connect_database, database_path, ensure_database
from sta_fw.files import PathOutsideBaseError
from sta_fw.folders import Folders
from sta_fw.publish import (
    OTHER_PROJECT_REASON,
    STAGED_DIRNAME,
    DamagedRunError,
    read_run_manifest,
)
from sta_fw.published_run import PublishedFile, PublishedRun, insert_run_snapshot, read_run_snapshot
from sta_fw.runs import run_files_dir, run_month

OWN = "20261110T101500Z_HOST_aaaaaa"
TEAM = "20261216T101500Z_TEAM_bbbbbb"
RUNNING = "20261217T101500Z_HOST_cccccc"
TRACE = "traces/cart.zip"
RESULTS = (
    ("ORD-2", "small", "failed"),
    ("ORD-2", "large", "passed"),
    ("ORD-1", "", "error"),
    ("ORD-3", "", "skipped"),
    ("ORD-4", "", "stopped"),
    ("ORD-5", "", "not run"),
    ("ORD-2", "obsolete", "error"),
)


def seed_run(
    db_path: Path,
    run_id: str,
    *,
    started_at: str = "2026-11-10T10:15:00Z",
    source: str = "own",
    state: str = "failed",
    selection: str = "",
    publish_state: str = "published",
    machine: str = "Host",
    allure_reason: str | None = None,
    results: tuple[tuple[str, str, str], ...] = (),
) -> None:
    with closing(connect_database(db_path)) as conn:
        conn.execute(
            "INSERT INTO runs (run_id, machine, user_name, environment, selection,"
            " parallel_limit, browser,"
            " framework_version, started_at, finished_at, state, source, publish_state,"
            " allure_report_reason, total_count, passed_count, failed_count, error_count,"
            " skipped_count, stopped_count, not_run_count)"
            " VALUES (?, ?, 'tester', 'qa', ?, 2, 'chromium', '0',"
            " ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                run_id,
                machine,
                selection,
                started_at,
                None if state == "running" else started_at,
                state,
                source,
                publish_state,
                allure_reason,
                len(results),
                *(
                    sum(status == known for _, _, status in results)
                    for known in ("passed", "failed", "error", "skipped", "stopped", "not run")
                ),
            ),
        )
        conn.executemany(
            "INSERT INTO results (run_id, case_id, variant_id, status, area, workflow, scenario,"
            " area_title, workflow_title, scenario_title, case_title)"
            " VALUES (?, ?, ?, ?, 'sales', 'orders', 'checkout', 'Sales', 'Orders', 'Checkout', ?)",
            [(run_id, case, variant, status, case) for case, variant, status in results],
        )


@pytest.fixture
def folders(tmp_path: Path) -> Folders:
    output_root = tmp_path / "output"
    work = tmp_path / "work"
    ensure_database(database_path(work))
    return Folders(output_root, output_root / "Project", work)


@pytest.fixture
def history_db(folders: Folders) -> Path:
    db_path = database_path(folders.work)
    seed_run(
        db_path,
        OWN,
        allure_reason="Bun is missing",
        results=RESULTS,
        machine=platform.node() or "unknown",
    )
    seed_run(db_path, TEAM, started_at="2026-12-16T10:15:00Z", source="imported", machine="Team")
    seed_run(db_path, RUNNING, started_at="2026-12-17T10:15:00Z", state="running", results=RESULTS)
    with closing(connect_database(db_path)) as conn:
        conn.executemany(
            "INSERT INTO result_traces VALUES (?, 'ORD-2', 'small', 1, ?)",
            [(OWN, TRACE), (TEAM, TRACE)],
        )
        conn.executemany(
            "INSERT INTO published_run_issues VALUES ('2026-12', ?, ?, ?)",
            [
                ("one", "syncing", "Waiting for files"),
                ("two", "damaged", "Wrong project"),
                ("three", "conflict", "Different run.json"),
            ],
        )
    return db_path


def test_history_pages_own_and_imported_finished_runs_and_keeps_issues_separate(
    history_db: Path,
) -> None:
    newest = read_history(history_db, size=1)
    assert newest.total == 2
    assert newest.page == 0
    (team,) = newest.runs
    assert (team.run_id, team.source, team.machine, team.publish_state) == (
        TEAM,
        "imported",
        "Team",
        "published",
    )
    assert team.traces == ()

    older = read_history(history_db, page=1, size=1)
    (own,) = older.runs
    assert (own.run_id, own.source, own.environment, own.state) == (OWN, "own", "qa", "failed")
    assert own.started_at == datetime(2026, 11, 10, 10, 15, tzinfo=UTC)
    assert own.allure_reason == "Bun is missing"
    assert dict(own.counts) == {
        "passed": 1,
        "failed": 1,
        "error": 2,
        "skipped": 1,
        "stopped": 1,
        "not run": 1,
    }
    assert own.traces == (TRACE,)
    assert {(issue.state, issue.reason) for issue in newest.issues} == {
        ("syncing", "Waiting for files"),
        ("damaged", "Wrong project"),
        ("conflict", "Different run.json"),
    }
    assert older.issues == newest.issues
    assert read_history(history_db, page=5, size=1) == older


def test_empty_history_does_not_create_a_database(tmp_path: Path) -> None:
    db_path = database_path(tmp_path)
    history = read_history(db_path)
    assert history.runs == ()
    assert history.issues == ()
    assert history.total == 0
    assert not db_path.exists()


def test_rerun_matches_only_failed_and_errored_exact_variants(history_db: Path) -> None:
    current = {
        ("ORD-1", ""),
        ("ORD-2", "small"),
        ("ORD-2", "large"),
        ("ORD-3", ""),
        ("ORD-4", ""),
        ("ORD-5", ""),
        ("ORD-2", "new"),
    }
    selection = select_failed(history_db, OWN, current)
    assert selection.pairs == (("ORD-1", ""), ("ORD-2", "small"))
    assert selection.missing == (("ORD-2", "obsolete"),)
    assert select_failed(history_db, RUNNING, current).pairs == ()


def test_rerun_resolves_an_imported_path_variant_only_when_unique(
    history_db: Path, tmp_path: Path
) -> None:
    source = tmp_path / "source.sqlite"
    ensure_database(source)
    seed_run(
        source,
        "20261216T101500Z_TEAM_import",
        results=(
            ("ORD-1", "/fixtures/small.csv", "failed"),
            ("ORD-2", "/fixtures/large.csv", "error"),
            ("ORD-3", "/fixtures/third.csv", "failed"),
            ("ORD-4", "/fixtures/a.csv", "passed"),
            ("ORD-4", "/fixtures/b.csv", "failed"),
            ("ORD-5", "path-variant-6", "failed"),
        ),
    )
    with closing(connect_database(source)) as conn:
        run, results = read_run_snapshot(conn, "20261216T101500Z_TEAM_import", lambda _: None)
    snapshot = PublishedRun(
        schema_version=1,
        project="Demo",
        run=run,
        results=results,
        manifest=[PublishedFile(path="report.html", size=0, sha256="0" * 64)],
    )
    with closing(connect_database(history_db)) as conn:
        insert_run_snapshot(conn, snapshot, "0" * 64)

    current = {
        ("ORD-1", "file:///current/small.csv"),
        ("ORD-2", "/current/large.csv"),
        ("ORD-2", "C:/current/other.csv"),
        ("ORD-3", "/current/third.csv"),
        ("ORD-3", "path-variant-3"),
        ("ORD-4", "/current/b.csv"),
        ("ORD-5", "path-variant-6"),
    }
    selection = select_failed(history_db, run.run_id, current)

    assert selection.pairs == (("ORD-1", "file:///current/small.csv"), ("ORD-5", "path-variant-6"))
    assert selection.missing == (
        ("ORD-2", "path-variant-2"),
        ("ORD-3", "path-variant-3"),
        ("ORD-4", "path-variant-5"),
    )


def test_rerun_eligibility_uses_results_instead_of_summary_counters(history_db: Path) -> None:
    with closing(connect_database(history_db)) as conn:
        conn.execute("UPDATE runs SET failed_count = 0, error_count = 0 WHERE run_id = ?", (OWN,))
        conn.execute("UPDATE runs SET failed_count = 1 WHERE run_id = ?", (TEAM,))

    team, own = read_history(history_db).runs
    assert own.can_rerun
    assert not team.can_rerun


def test_restored_own_run_from_another_machine_cannot_offer_traces(
    folders: Folders,
    history_db: Path,
) -> None:
    with closing(connect_database(history_db)) as conn:
        conn.execute("UPDATE runs SET machine = 'restored-elsewhere' WHERE run_id = ?", (OWN,))
    _write(run_files_dir(folders.work, OWN) / TRACE)

    restored = read_history(history_db).runs[1]
    assert restored.source == "own"
    assert restored.traces == ()
    with pytest.raises(HistoryFileError, match="unavailable"):
        resolve_trace(folders, replace(restored, traces=(TRACE,)), TRACE)


def _write(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("test file", encoding="utf-8")
    return path.resolve()


def _accept_manifest(
    db_path: Path, folder: Path, *, allure: bool, run_id: str = TEAM, extra: tuple[str, ...] = ()
) -> None:
    with closing(connect_database(db_path)) as conn:
        # Each extra file stands for a screenshot a step points at.
        row, results = read_run_snapshot(conn, run_id, lambda _: extra[0] if extra else None)
        paths = ("report.html", *(("allure/index.html",) if allure else ()), *extra)
        snapshot = PublishedRun(
            schema_version=2 if allure else 1,
            project="Project",
            run=row,
            results=results,
            manifest=[
                PublishedFile(
                    path=path,
                    size=(folder / path).stat().st_size,
                    sha256=hashlib.sha256((folder / path).read_bytes()).hexdigest(),
                )
                for path in paths
            ],
        )
        raw = snapshot.model_dump_json().encode("utf-8")
        (folder / "run.json").write_bytes(raw)
        (folder / "COMPLETE").touch()
        conn.execute(
            "UPDATE runs SET run_json_sha256 = ? WHERE run_id = ?",
            (hashlib.sha256(raw).hexdigest(), run_id),
        )


@pytest.mark.parametrize("problem", ["unlisted", "size", "hash", "replaced manifest"])
def test_allure_requires_the_file_to_match_the_accepted_manifest(
    folders: Folders,
    history_db: Path,
    problem: str,
) -> None:
    published = run_files_dir(folders.output, TEAM)
    _write(published / "report.html")
    allure = _write(published / "allure/index.html")
    _accept_manifest(history_db, published, allure=problem != "unlisted")
    if problem == "size":
        allure.write_bytes(b"different size")
    if problem == "hash":
        allure.write_bytes(b"x" * allure.stat().st_size)
    if problem == "replaced manifest":
        raw = (published / "run.json").read_bytes()
        (published / "run.json").write_bytes(raw + b" ")

    team = read_history(history_db).runs[0]
    with pytest.raises(HistoryFileError):
        resolve_allure_report(folders, team, "Project")


def test_report_and_allure_resolve_from_publication_or_own_staging(
    folders: Folders, history_db: Path
) -> None:
    published = run_files_dir(folders.output, TEAM)
    report = _write(published / "report.html")
    allure = _write(published / "allure/index.html")
    _accept_manifest(history_db, published, allure=True)
    team, own = read_history(history_db).runs
    assert resolve_report(folders, team) == report
    assert resolve_allure_report(folders, team, "Project") == allure

    with closing(connect_database(history_db)) as conn:
        conn.execute("UPDATE runs SET publish_state = 'not published' WHERE run_id = ?", (OWN,))
    own = read_history(history_db).runs[1]
    staged = _write(run_files_dir(folders.work, OWN) / STAGED_DIRNAME / "report.html")
    assert resolve_report(folders, own) == staged


def test_missing_report_and_imported_or_unrecorded_trace_are_refused(
    folders: Folders, history_db: Path
) -> None:
    team, own = read_history(history_db).runs
    with pytest.raises(FileNotFoundError):
        resolve_report(folders, team)
    saved = _write(run_files_dir(folders.work, OWN) / TRACE)
    assert resolve_trace(folders, own, TRACE) == saved
    _write(run_files_dir(folders.work, TEAM) / TRACE)
    with pytest.raises(HistoryFileError, match="unavailable"):
        resolve_trace(folders, team, TRACE)
    unrecorded = "traces/other.zip"
    _write(run_files_dir(folders.work, OWN) / unrecorded)
    with pytest.raises(HistoryFileError, match="unavailable"):
        resolve_trace(folders, own, unrecorded)


@pytest.mark.parametrize("kind", ["report", "trace", "run folder"])
def test_artifact_links_cannot_leave_their_run(
    folders: Folders, history_db: Path, tmp_path: Path, kind: str
) -> None:
    team, own = read_history(history_db).runs
    published = run_files_dir(folders.output, TEAM)
    outside = _write(tmp_path / "outside" / ("trace.zip" if kind == "trace" else "report.html"))
    if kind == "trace":
        link = run_files_dir(folders.work, OWN) / TRACE
    elif kind == "report":
        link = published / "report.html"
    else:
        link = published
    link.parent.mkdir(parents=True, exist_ok=True)
    try:
        link.symlink_to(
            outside.parent if kind == "run folder" else outside,
            target_is_directory=kind == "run folder",
        )
    except NotImplementedError, OSError:
        pytest.skip("Symbolic links are unavailable")
    resolve = (
        partial(resolve_trace, folders, own, TRACE)
        if kind == "trace"
        else partial(resolve_report, folders, team)
    )
    with pytest.raises(PathOutsideBaseError):
        resolve()


@pytest.mark.parametrize("kind", ["report", "Allure directory", "trace"])
def test_artifacts_refuse_links_even_to_another_path_inside_the_run(
    folders: Folders,
    history_db: Path,
    kind: str,
) -> None:
    published = run_files_dir(folders.output, TEAM)
    if kind == "report":
        link = published / "report.html"
        target = _write(published / "other.html")
    elif kind == "Allure directory":
        _write(published / "report.html")
        _write(published / "allure/index.html")
        _accept_manifest(history_db, published, allure=True)
        link = published / "allure"
        target = link.rename(published / "other")
    else:
        local = run_files_dir(folders.work, OWN)
        link = local / TRACE
        target = _write(local / "traces/other.zip")
    try:
        link.symlink_to(target, target_is_directory=kind == "Allure directory")
    except NotImplementedError, OSError:
        pytest.skip("Symbolic links are unavailable")
    team, own = read_history(history_db).runs
    if kind == "trace":
        resolve = partial(resolve_trace, folders, own, TRACE)
    elif kind == "Allure directory":
        resolve = partial(resolve_allure_report, folders, team, "Project")
    else:
        resolve = partial(resolve_report, folders, team)
    with pytest.raises(PathOutsideBaseError):
        resolve()


def test_artifacts_refuse_a_file_marked_as_a_reparse_point(
    folders: Folders,
    history_db: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    team = read_history(history_db).runs[0]
    report = _write(run_files_dir(folders.output, TEAM) / "report.html")
    lstat = Path.lstat

    def marked_lstat(path: Path) -> os.stat_result:
        info = lstat(path)
        if path != report:
            return info
        return cast(
            os.stat_result,
            SimpleNamespace(
                st_mode=info.st_mode,
                st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT,
            ),
        )

    monkeypatch.setattr(Path, "lstat", marked_lstat)
    with pytest.raises(PathOutsideBaseError):
        resolve_report(folders, team)


def test_history_orders_runs_in_the_same_second_before_paging(history_db: Path) -> None:
    seed_run(history_db, "20261216T101500Z_TEAM_aaaaaa", started_at="2026-12-16T10:15:00.1Z")
    snapshot = read_history(history_db, size=1)
    assert snapshot.runs[0].run_id == "20261216T101500Z_TEAM_aaaaaa"
    assert read_history(history_db, page=1, size=1).runs[0].run_id == TEAM


def test_open_refuses_a_published_report_with_a_second_hard_link(
    folders: Folders, history_db: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    shared = run_files_dir(folders.output, TEAM)
    _write(shared / "report.html")
    _write(shared / "allure/index.html")
    _accept_manifest(history_db, shared, allure=False)
    try:
        os.link(shared / "report.html", tmp_path / "elsewhere.html")
    except OSError:
        pytest.skip("this file system has no hard links")
    (private := tmp_path / "private").mkdir()
    monkeypatch.setattr(history_store, "_report_copy_root", lambda: private)
    team = read_history(history_db).runs[0]

    with pytest.raises(PathOutsideBaseError, match="without links"):
        prepare_report_to_open(folders, team, "Project")


@pytest.mark.parametrize("allure", [False, True], ids=["report", "allure"])
def test_open_rejects_report_bytes_changed_after_the_path_check(
    folders: Folders,
    history_db: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    allure: bool,
) -> None:
    shared = run_files_dir(folders.output, TEAM)
    _write(shared / "report.html")
    _write(shared / "allure/index.html")
    _accept_manifest(history_db, shared, allure=allure)
    (private := tmp_path / "private").mkdir()
    monkeypatch.setattr(history_store, "_report_copy_root", lambda: private)
    copy = history_store._copy_manifest_file

    def change_then_copy(base: Path, source: Path, target: Path, file: PublishedFile) -> None:
        source.write_bytes(b"x" * file.size)
        copy(base, source, target, file)

    monkeypatch.setattr(history_store, "_copy_manifest_file", change_then_copy)
    team = read_history(history_db).runs[0]
    with pytest.raises(HistoryFileError, match="do not match their manifest"):
        prepare_report_to_open(folders, team, "Project", allure=allure)
    assert list(private.iterdir()) == []


def test_one_finished_run_reads_like_its_history_row(tmp_path: Path) -> None:
    db_path = database_path(tmp_path / "work")
    ensure_database(db_path)
    seed_run(db_path, OWN, results=RESULTS)
    seed_run(db_path, RUNNING, state="running")

    assert read_history_run(db_path, OWN) == read_history(db_path).runs[0]
    assert read_history_run(db_path, RUNNING) is None
    assert read_history_run(db_path, TEAM) is None


def test_missing_tests_counts_only_runs_whose_tests_left_the_project(tmp_path: Path) -> None:
    db_path = database_path(tmp_path / "work")
    ensure_database(db_path)
    seed_run(db_path, OWN, results=RESULTS)
    seed_run(db_path, TEAM, source="imported", results=(("ORD-1", "", "passed"),))
    every = {(case, variant) for case, variant, _ in RESULTS}

    assert missing_tests(db_path, [OWN, TEAM], every) == {}
    assert missing_tests(db_path, [OWN, TEAM], every - {("ORD-3", ""), ("ORD-2", "large")}) == {
        OWN: (2, 7)
    }
    assert missing_tests(db_path, [OWN, TEAM], set()) == {OWN: (7, 7), TEAM: (1, 1)}
    assert missing_tests(db_path, [], every) == {}


def test_a_run_from_another_project_is_told_apart_from_a_damaged_one(
    folders: Folders, history_db: Path
) -> None:
    published = run_files_dir(folders.output, TEAM)
    _write(published / "report.html")
    _accept_manifest(history_db, published, allure=False)
    manifest = published / "run.json"
    month = run_month(TEAM)

    with pytest.raises(DamagedRunError) as other:
        read_run_manifest(manifest, "Another project", month, TEAM, base=published)
    assert str(other.value) == OTHER_PROJECT_REASON
    with pytest.raises(DamagedRunError) as moved:
        read_run_manifest(
            manifest, "Project", month, "20261216T101500Z_TEAM_zzzzzz", base=published
        )
    assert str(moved.value) == "Run id does not match its folder"
