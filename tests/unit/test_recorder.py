from __future__ import annotations

import json
import logging
import sqlite3
import subprocess
from collections.abc import Sequence
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import cast

import pytest

from sta_fw.apps import BROWSER_MODE_KEY
from sta_fw.config import BrowserMode
from sta_fw.database import (
    DEFAULT_BUSY_TIMEOUT_MS,
    connect_database,
    database_path,
    ensure_database,
)
from sta_fw.git_revision import read_git_revision
from sta_fw.markers import CatalogueEntry
from sta_fw.masking import MASK, Masker
from sta_fw.recorder import RunMetadata, RunRecorder, close_abandoned_runs
from sta_fw.recorder_plugin import _browser_mode
from sta_fw.records import CaseRecord, CaseStatus, FailurePhase, FailureRecord, StepRecord
from sta_fw.run_outcome import RunCounts, compute_run_outcome
from sta_fw.runlock import RunLock
from sta_fw.runs import run_files_dir


class _FakeClock:
    def __init__(self, start: datetime | None = None) -> None:
        self._current = datetime(2026, 12, 16, 10, 15, 0, tzinfo=UTC) if start is None else start

    def __call__(self) -> datetime:
        value = self._current
        self._current += timedelta(seconds=1)
        return value


def _entry(
    *,
    case_id: str = "ORD-1",
    variant_id: str = "",
    area: str = "sales",
    workflow: str = "orders",
    file: str = "workflows/sales/orders/test_orders.py",
    case_title: str = "Order reaches admin",
    tags: list[str] | None = None,
    refs: list[tuple[str, str]] | None = None,
    apps: list[str] | None = None,
    serial_key: str | None = None,
    serial_order: int | None = None,
) -> CatalogueEntry:
    suffix = f"[{variant_id}]" if variant_id else ""
    return CatalogueEntry(
        case_id=case_id,
        variant_id=variant_id,
        node_id=f"{file}::test_case{suffix}",
        area=area,
        workflow=workflow,
        area_title=area.title(),
        workflow_title=workflow.title(),
        scenario_title="Orders scenario",
        case_title=case_title,
        tags=["smoke"] if tags is None else tags,
        refs=[("jira", "PROJ-1")] if refs is None else refs,
        serial_key=serial_key,
        serial_order=serial_order,
        apps=["shop", "admin"] if apps is None else apps,
        file=file,
        line=10,
    )


def _metadata(run_id: str = "20261216T101500Z_HOST_abc123") -> RunMetadata:
    return RunMetadata(
        run_id=run_id,
        machine="QA-LAPTOP-1",
        user_name="tester",
        environment="qa",
        selection="all",
        parallel_limit=4,
        git_commit="abcdef1234567890",
        git_dirty=False,
        browser="chromium",
        framework_version="0.1.0",
    )


def test_records_run_results_steps_tags_refs_and_apps(tmp_path: Path) -> None:
    db_path = database_path(tmp_path)
    ensure_database(db_path)
    run_id = "20261216T101500Z_HOST_abc123"
    clock = _FakeClock()
    recorder = RunRecorder(
        db_path,
        run_id,
        run_files_dir(tmp_path, run_id),
        Masker([]),
        clock=clock,
    )
    entry = _entry(
        case_id="ORD-1",
        variant_id="card",
        tags=["p1", "smoke"],
        refs=[("jira", "PROJ-10"), ("req", "REQ-2")],
        apps=["shop", "admin"],
    )

    recorder.create_run(_metadata(run_id))
    assert recorder.run_exists()
    recorder.upsert_catalogue([entry])
    recorder.seed_not_run_results([entry])

    recorder.record_case_started("ORD-1", "card")
    step_start = clock()
    step = StepRecord(order=1, title="Place order", start=step_start)
    recorder.record_step_started("ORD-1", "card", step)
    step.end = clock()
    step.status = "passed"
    step.eventually_attempts = 3
    step.screenshots.append("artifacts/step1.png")
    recorder.record_step_finished("ORD-1", "card", step)
    recorder.record_case_finished(
        entry,
        CaseRecord(steps=[step], traces=["traces/shop.zip"]),
        used_apps=["shop"],
        seed=42,
    )
    state, reason = recorder.finish_run(0)

    assert state == "passed"
    assert reason is None

    conn = connect_database(db_path)
    try:
        run_row = conn.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
        assert run_row is not None
        assert run_row["state"] == "passed"
        assert run_row["machine"] == "QA-LAPTOP-1"
        assert run_row["user_name"] == "tester"
        assert run_row["environment"] == "qa"
        assert run_row["parallel_limit"] == 4
        assert run_row["git_commit"] == "abcdef1234567890"
        assert run_row["git_dirty"] == 0
        assert run_row["total_count"] == 1
        assert run_row["passed_count"] == 1
        assert run_row["finished_at"] is not None

        res_row = conn.execute(
            "SELECT * FROM results WHERE run_id = ? AND case_id = ? AND variant_id = ?",
            (run_id, "ORD-1", "card"),
        ).fetchone()
        assert res_row is not None
        assert res_row["status"] == "passed"
        assert res_row["area"] == "sales"
        assert res_row["workflow"] == "orders"
        assert res_row["scenario"] == "orders"
        assert res_row["seed"] == 42

        tags = [
            r["tag"]
            for r in conn.execute(
                "SELECT tag FROM result_tags WHERE run_id = ? ORDER BY tag",
                (run_id,),
            ).fetchall()
        ]
        assert tags == ["p1", "smoke"]

        refs = [
            (r["key"], r["value"])
            for r in conn.execute(
                "SELECT key, value FROM result_refs WHERE run_id = ? ORDER BY key, value",
                (run_id,),
            ).fetchall()
        ]
        assert refs == [("jira", "PROJ-10"), ("req", "REQ-2")]

        used = [
            r["app"]
            for r in conn.execute(
                "SELECT app FROM result_apps WHERE run_id = ? ORDER BY app",
                (run_id,),
            ).fetchall()
        ]
        assert used == ["shop"]

        declared = [
            r["app"] for r in conn.execute("SELECT app FROM case_apps ORDER BY app").fetchall()
        ]
        assert declared == ["admin", "shop"]

        traces = [
            (r["trace_order"], r["path"])
            for r in conn.execute(
                "SELECT trace_order, path FROM result_traces WHERE run_id = ? ORDER BY trace_order",
                (run_id,),
            ).fetchall()
        ]
        assert traces == [(1, "traces/shop.zip")]

        step_row = conn.execute(
            "SELECT * FROM steps WHERE run_id = ? AND step_order = 1",
            (run_id,),
        ).fetchone()
        assert step_row is not None
        assert step_row["title"] == "Place order"
        assert step_row["status"] == "passed"
        assert step_row["eventually_attempts"] == 3
        assert json.loads(step_row["screenshots"]) == ["artifacts/step1.png"]
    finally:
        conn.close()


def test_catalogue_upsert_marks_removed_and_restores_returning_cases(tmp_path: Path) -> None:
    db_path = database_path(tmp_path)
    ensure_database(db_path)
    run_id = "20261216T101500Z_HOST_abc123"
    recorder = RunRecorder(db_path, run_id, run_files_dir(tmp_path, run_id), Masker([]))

    e1 = _entry(case_id="ORD-1")
    e2 = _entry(case_id="ORD-2")
    recorder.upsert_catalogue([e1, e2], mark_missing_removed=True)
    recorder.upsert_catalogue([e1], mark_missing_removed=True)

    conn = connect_database(db_path)
    try:
        rows = {
            r["case_id"]: r["removed"]
            for r in conn.execute("SELECT case_id, removed FROM cases").fetchall()
        }
        assert rows == {"ORD-1": 0, "ORD-2": 1}
    finally:
        conn.close()

    recorder.upsert_catalogue([e1, e2])
    conn = connect_database(db_path)
    try:
        rows = {
            r["case_id"]: r["removed"]
            for r in conn.execute("SELECT case_id, removed FROM cases").fetchall()
        }
        assert rows == {"ORD-1": 0, "ORD-2": 0}
    finally:
        conn.close()


def test_catalogue_upsert_partial_keeps_unseen_cases_active(tmp_path: Path) -> None:
    db_path = database_path(tmp_path)
    ensure_database(db_path)
    run_id = "20261216T101500Z_HOST_abc123"
    recorder = RunRecorder(db_path, run_id, run_files_dir(tmp_path, run_id), Masker([]))

    e1 = _entry(case_id="ORD-1", case_title="Before")
    e2 = _entry(case_id="ORD-2")
    recorder.upsert_catalogue([e1, e2])

    e1_updated = _entry(case_id="ORD-1", case_title="After")
    recorder.upsert_catalogue([e1_updated], mark_missing_removed=False)

    conn = connect_database(db_path)
    try:
        rows = {
            r["case_id"]: (r["removed"], r["case_title"])
            for r in conn.execute("SELECT case_id, removed, case_title FROM cases").fetchall()
        }
        assert rows == {"ORD-1": (0, "After"), "ORD-2": (0, "Order reaches admin")}
    finally:
        conn.close()


def test_retagging_and_moving_case_between_runs_keeps_first_run_unchanged(tmp_path: Path) -> None:
    db_path = database_path(tmp_path)
    ensure_database(db_path)
    clock = _FakeClock()

    run1 = "20261216T101500Z_HOST_run001"
    entry1 = _entry(
        case_id="ORD-1",
        area="sales",
        workflow="orders",
        file="workflows/sales/orders/test_orders.py",
        case_title="Original title",
        tags=["smoke"],
        refs=[("jira", "PROJ-1")],
    )
    rec1 = RunRecorder(db_path, run1, run_files_dir(tmp_path, run1), Masker([]), clock=clock)
    rec1.create_run(_metadata(run1))
    rec1.upsert_catalogue([entry1])
    rec1.seed_not_run_results([entry1])
    rec1.record_case_started("ORD-1", "")
    rec1.record_case_finished(entry1, CaseRecord(), used_apps=["shop"])
    rec1.finish_run(0)

    run2 = "20261216T102000Z_HOST_run002"
    entry2 = _entry(
        case_id="ORD-1",
        area="warehouse",
        workflow="dispatch",
        file="workflows/warehouse/dispatch/test_moved.py",
        case_title="Moved title",
        tags=["p1"],
        refs=[("jira", "PROJ-2")],
    )
    rec2 = RunRecorder(db_path, run2, run_files_dir(tmp_path, run2), Masker([]), clock=clock)
    rec2.create_run(_metadata(run2))
    rec2.upsert_catalogue([entry2])
    rec2.seed_not_run_results([entry2])
    rec2.record_case_started("ORD-1", "")
    rec2.record_case_finished(entry2, CaseRecord(), used_apps=["admin"])
    rec2.finish_run(0)

    conn = connect_database(db_path)
    try:
        r1 = conn.execute("SELECT * FROM results WHERE run_id = ?", (run1,)).fetchone()
        r2 = conn.execute("SELECT * FROM results WHERE run_id = ?", (run2,)).fetchone()
        assert r1 is not None
        assert r2 is not None
        assert (r1["area"], r1["workflow"], r1["scenario"], r1["case_title"]) == (
            "sales",
            "orders",
            "orders",
            "Original title",
        )
        assert (r2["area"], r2["workflow"], r2["scenario"], r2["case_title"]) == (
            "warehouse",
            "dispatch",
            "moved",
            "Moved title",
        )

        r1_tags = [
            r["tag"]
            for r in conn.execute(
                "SELECT tag FROM result_tags WHERE run_id = ?", (run1,)
            ).fetchall()
        ]
        r2_tags = [
            r["tag"]
            for r in conn.execute(
                "SELECT tag FROM result_tags WHERE run_id = ?", (run2,)
            ).fetchall()
        ]
        assert r1_tags == ["smoke"]
        assert r2_tags == ["p1"]

        r1_refs = [
            (r["key"], r["value"])
            for r in conn.execute(
                "SELECT key, value FROM result_refs WHERE run_id = ?", (run1,)
            ).fetchall()
        ]
        r2_refs = [
            (r["key"], r["value"])
            for r in conn.execute(
                "SELECT key, value FROM result_refs WHERE run_id = ?", (run2,)
            ).fetchall()
        ]
        assert r1_refs == [("jira", "PROJ-1")]
        assert r2_refs == [("jira", "PROJ-2")]

        cat = conn.execute(
            "SELECT area, workflow, file FROM cases WHERE case_id = 'ORD-1'"
        ).fetchone()
        assert cat is not None
        assert (cat["area"], cat["workflow"], cat["file"]) == (
            "warehouse",
            "dispatch",
            "workflows/warehouse/dispatch/test_moved.py",
        )
    finally:
        conn.close()


@pytest.mark.parametrize(
    ("record_status", "failures", "expected_phase", "expected_message"),
    [
        ("passed", [], None, None),
        ("skipped", [], None, None),
        (
            "failed",
            [FailureRecord(phase="case", message="assertion boom")],
            "case",
            "assertion boom",
        ),
        (
            "error",
            [FailureRecord(phase="setup", message="fixture boom")],
            "setup",
            "fixture boom",
        ),
        (
            "error",
            [FailureRecord(phase="teardown", message="cleanup boom")],
            "teardown",
            "cleanup boom",
        ),
        (
            "error",
            [
                FailureRecord(phase="case", message="body boom"),
                FailureRecord(phase="teardown", message="cleanup boom"),
            ],
            "teardown",
            "cleanup boom",
        ),
        (
            "failed",
            [
                FailureRecord(phase="teardown", message="ignored teardown"),
                FailureRecord(phase="case", message="body boom"),
            ],
            "case",
            "body boom",
        ),
    ],
    ids=[
        "passed",
        "skipped",
        "body-failed",
        "setup-error",
        "teardown-error",
        "error-prefers-teardown-over-case",
        "failed-picks-case-failure",
    ],
)
def test_case_status_and_matching_failure_by_phase(
    tmp_path: Path,
    record_status: CaseStatus,
    failures: list[FailureRecord],
    expected_phase: FailurePhase | None,
    expected_message: str | None,
) -> None:
    db_path = database_path(tmp_path)
    ensure_database(db_path)
    run_id = "20261216T101500Z_HOST_abc123"
    recorder = RunRecorder(
        db_path, run_id, run_files_dir(tmp_path, run_id), Masker([]), clock=_FakeClock()
    )
    entry = _entry()
    recorder.create_run(_metadata(run_id))
    recorder.seed_not_run_results([entry])
    recorder.record_case_started("ORD-1", "")
    recorder.record_case_finished(entry, CaseRecord(status=record_status, failures=failures))

    conn = connect_database(db_path)
    try:
        row = conn.execute(
            "SELECT status, failure_phase, failure_message FROM results WHERE run_id = ?",
            (run_id,),
        ).fetchone()
        assert row is not None
        assert row["status"] == record_status
        assert row["failure_phase"] == expected_phase
        assert row["failure_message"] == expected_message
    finally:
        conn.close()


def test_paths_and_variant_ids_are_stored_unmasked_while_free_text_is_masked(
    tmp_path: Path,
) -> None:
    db_path = database_path(tmp_path)
    ensure_database(db_path)
    run_id = "20261216T101500Z_HOST_abc123"
    files_dir = run_files_dir(tmp_path, run_id)
    masker = Masker(["card", "shop", "SECRET99"])
    clock = _FakeClock()
    recorder = RunRecorder(db_path, run_id, files_dir, masker, clock=clock)

    screenshot_rel = "artifacts/ORD-1_card_s1_shop.png"
    trace_rel = "traces/ORD-1_card_shop.zip"
    (files_dir / screenshot_rel).parent.mkdir(parents=True, exist_ok=True)
    (files_dir / screenshot_rel).write_bytes(b"png-bytes")
    (files_dir / trace_rel).parent.mkdir(parents=True, exist_ok=True)
    (files_dir / trace_rel).write_bytes(b"zip-bytes")

    entry = _entry(case_id="ORD-1", variant_id="card", case_title="Pay with SECRET99")
    meta = RunMetadata(
        run_id=run_id,
        machine="QA-LAPTOP-1",
        user_name="tester",
        environment="qa",
        selection="-k SECRET99",
        parallel_limit=1,
        git_commit=None,
        git_dirty=None,
        browser="chromium",
        framework_version="0.1.0",
    )
    recorder.create_run(meta)
    recorder.upsert_catalogue([entry])
    recorder.seed_not_run_results([entry])
    recorder.record_case_started("ORD-1", "card", entry=entry)

    step = StepRecord(
        order=1,
        title="Checkout with SECRET99",
        start=clock(),
        end=clock(),
        status="failed",
        error="Card failed for SECRET99",
        screenshots=[screenshot_rel],
    )
    recorder.record_step_finished("ORD-1", "card", step)
    recorder.record_case_finished(
        entry,
        CaseRecord(
            status="failed",
            steps=[step],
            failures=[FailureRecord(phase="case", message="Assertion failed for SECRET99")],
            traces=[trace_rel],
        ),
        used_apps=["shop"],
    )
    recorder.finish_run(1)

    conn = connect_database(db_path)
    try:
        run_row = conn.execute("SELECT selection FROM runs WHERE run_id = ?", (run_id,)).fetchone()
        assert run_row is not None
        assert "SECRET99" not in str(run_row["selection"])
        assert MASK in str(run_row["selection"])

        case_row = conn.execute("SELECT variant_id, node_id FROM cases").fetchone()
        assert case_row is not None
        assert case_row["variant_id"] == "card"
        assert case_row["node_id"] == entry.node_id

        res_row = conn.execute("SELECT * FROM results WHERE run_id = ?", (run_id,)).fetchone()
        assert res_row is not None
        assert res_row["variant_id"] == "card"
        assert "SECRET99" not in str(res_row["failure_message"])
        assert MASK in str(res_row["failure_message"])

        step_row = conn.execute("SELECT * FROM steps WHERE run_id = ?", (run_id,)).fetchone()
        assert step_row is not None
        assert "SECRET99" not in str(step_row["title"])
        assert "SECRET99" not in str(step_row["error_message"])
        stored_shots = json.loads(step_row["screenshots"])
        assert stored_shots == [screenshot_rel]
        assert (files_dir / stored_shots[0]).read_bytes() == b"png-bytes"

        trace_row = conn.execute(
            "SELECT path FROM result_traces WHERE run_id = ?", (run_id,)
        ).fetchone()
        assert trace_row is not None
        assert trace_row["path"] == trace_rel
        assert (files_dir / str(trace_row["path"])).read_bytes() == b"zip-bytes"
    finally:
        conn.close()


def test_masked_refs_are_deduplicated_across_cases_results_and_fallback(tmp_path: Path) -> None:
    db_path = database_path(tmp_path)
    ensure_database(db_path)
    run_id = "20261216T101500Z_HOST_abc123"
    files_dir = run_files_dir(tmp_path, run_id)
    masker = Masker(["SECRET_ONE", "SECRET_TWO"])
    clock = _FakeClock()

    entry = _entry(
        case_id="ORD-1",
        refs=[("jira", "SECRET_ONE"), ("jira", "SECRET_TWO"), ("jira", "PROJ-1")],
    )
    recorder = RunRecorder(db_path, run_id, files_dir, masker, clock=clock)
    recorder.create_run(_metadata(run_id))
    recorder.upsert_catalogue([entry])
    recorder.seed_not_run_results([entry])
    recorder.record_case_started("ORD-1", "", entry=entry)
    recorder.record_case_finished(entry, CaseRecord(status="passed"))

    # Also verify the fallback path deduplicates before writing and on merge.
    run_id_fb = "20261216T102000Z_HOST_def456"
    files_dir_fb = run_files_dir(tmp_path, run_id_fb)
    setup_fb = RunRecorder(db_path, run_id_fb, files_dir_fb, masker, clock=clock)
    setup_fb.create_run(_metadata(run_id_fb))

    locker = connect_database(db_path)
    try:
        locker.execute("BEGIN IMMEDIATE")
        fb_recorder = RunRecorder(
            db_path,
            run_id_fb,
            files_dir_fb,
            masker,
            worker_id="gw0",
            busy_timeout_ms=20,
            clock=clock,
        )
        fb_recorder.record_case_finished(entry, CaseRecord(status="passed"))
    finally:
        if locker.in_transaction:
            locker.execute("ROLLBACK")
        locker.close()

    fallback_event = json.loads(fb_recorder.fallback_path.read_text(encoding="utf-8").strip())
    assert fallback_event["refs"] == [["jira", MASK], ["jira", "PROJ-1"]]
    setup_fb.finish_run(0)

    conn = connect_database(db_path)
    try:
        case_refs = [
            (r["key"], r["value"])
            for r in conn.execute("SELECT key, value FROM case_refs ORDER BY key, value").fetchall()
        ]
        assert case_refs == [("jira", MASK), ("jira", "PROJ-1")]

        for rid in (run_id, run_id_fb):
            res_refs = [
                (r["key"], r["value"])
                for r in conn.execute(
                    "SELECT key, value FROM result_refs WHERE run_id = ? ORDER BY key, value",
                    (rid,),
                ).fetchall()
            ]
            assert res_refs == [("jira", MASK), ("jira", "PROJ-1")]
    finally:
        conn.close()


def test_case_started_before_seed_is_preserved(tmp_path: Path) -> None:
    db_path = database_path(tmp_path)
    ensure_database(db_path)
    run_id = "20261216T101500Z_HOST_abc123"
    clock = _FakeClock()
    recorder = RunRecorder(
        db_path, run_id, run_files_dir(tmp_path, run_id), Masker([]), clock=clock
    )
    entry = _entry(case_id="ORD-1")
    recorder.create_run(_metadata(run_id))

    recorder.record_case_started("ORD-1", "", entry=entry)
    recorder.seed_not_run_results([entry])
    state, _ = recorder.finish_run(2, interrupted=True)

    assert state == "interrupted"
    conn = connect_database(db_path)
    try:
        row = conn.execute(
            "SELECT status, started_at, area, workflow FROM results WHERE run_id = ?", (run_id,)
        ).fetchone()
        assert row is not None
        assert row["status"] == "stopped"
        assert row["started_at"] is not None
        assert (row["area"], row["workflow"]) == ("sales", "orders")
    finally:
        conn.close()


def test_read_run_state_reports_running_finished_and_missing(tmp_path: Path) -> None:
    db_path = database_path(tmp_path)
    ensure_database(db_path)
    run_id = "20261216T101500Z_HOST_abc123"
    clock = _FakeClock()
    recorder = RunRecorder(
        db_path, run_id, run_files_dir(tmp_path, run_id), Masker([]), clock=clock
    )
    assert recorder.read_run_state() is None

    recorder.create_run(_metadata(run_id))
    assert recorder.read_run_state() == ("running", None)

    entry = _entry()
    recorder.seed_not_run_results([entry])
    recorder.record_case_finished(entry, CaseRecord(status="passed"))
    recorder.finish_run(0)
    state_after = recorder.read_run_state()
    assert state_after is not None
    assert state_after[0] == "passed"
    assert state_after[1] is not None


@pytest.mark.parametrize(
    (
        "counts",
        "exit_code",
        "output_tail",
        "stopped",
        "interrupted",
        "collection_failed",
        "expected_state",
        "expected_reason",
    ),
    [
        (RunCounts(total=2, passed=2), 0, None, False, None, False, "passed", None),
        (RunCounts(total=2, passed=1, skipped=1), 0, None, False, None, False, "passed", None),
        (RunCounts(total=2, passed=1, failed=1), 1, None, False, None, False, "failed", None),
        (RunCounts(total=2, passed=1, error=1), 1, None, False, None, False, "failed", None),
        (
            RunCounts(total=2, skipped=2),
            0,
            None,
            False,
            None,
            False,
            "error",
            "Every case was skipped",
        ),
        (RunCounts(total=0), 0, None, False, None, False, "error", "No cases ran"),
        (RunCounts(total=2, not_run=2), 0, None, False, None, False, "error", "No cases ran"),
        (RunCounts(total=0), 5, None, False, None, False, "error", "No cases were collected"),
        (
            RunCounts(total=2, passed=1, stopped=1),
            2,
            None,
            False,
            None,
            False,
            "interrupted",
            None,
        ),
        (
            RunCounts(total=2, passed=1, stopped=1),
            2,
            None,
            False,
            True,
            False,
            "interrupted",
            None,
        ),
        (
            RunCounts(total=0),
            2,
            None,
            False,
            False,
            True,
            "error",
            "Collection failed",
        ),
        (
            RunCounts(total=0),
            4,
            None,
            False,
            False,
            False,
            "error",
            "Usage error (exit code 4)",
        ),
        (
            RunCounts(total=1),
            4,
            "ERROR: A run is already in progress: TOPSECRET99\n",
            False,
            None,
            False,
            "error",
            "ERROR: A run is already in progress: ****",
        ),
        (
            RunCounts(total=1, passed=1),
            7,
            "pytest exited with code 7: early stop",
            False,
            False,
            False,
            "error",
            "pytest exited with code 7: early stop",
        ),
        (
            RunCounts(total=1, passed=1),
            2,
            "pytest exited with code 2: early stop",
            False,
            False,
            False,
            "error",
            "pytest exited with code 2: early stop",
        ),
        (
            RunCounts(total=1, not_run=1),
            3,
            "InternalError with secret TOPSECRET99",
            False,
            None,
            False,
            "error",
            f"InternalError with secret {MASK}",
        ),
        (RunCounts(total=2, passed=1, stopped=1), 0, None, True, None, False, "stopped", None),
        (
            RunCounts(total=3, passed=1, failed=1, not_run=1),
            2,
            None,
            False,
            False,
            False,
            "failed",
            None,
        ),
    ],
    ids=[
        "all-passed",
        "passed-and-skipped",
        "any-failed",
        "any-error",
        "all-skipped",
        "empty-zero-total",
        "all-not-run",
        "exit-5-nothing-collected",
        "exit-2-interrupted-default",
        "exit-2-keyboard-interrupt",
        "exit-2-collection-failed",
        "exit-4-usage-error",
        "exit-4-usage-error-with-masked-output",
        "pytest-exit-code-7",
        "pytest-exit-default-code-2",
        "exit-3-masked-output",
        "explicit-stopped",
        "exit-2-xdist-maxfail-judged-by-cases",
    ],
)
def test_compute_run_outcome(
    counts: RunCounts,
    exit_code: int,
    output_tail: str | None,
    stopped: bool,
    interrupted: bool | None,
    collection_failed: bool,
    expected_state: str,
    expected_reason: str | None,
) -> None:
    masker = Masker(["TOPSECRET99"])
    state, reason = compute_run_outcome(
        counts,
        exit_code,
        masker=masker,
        output_tail=output_tail,
        stopped=stopped,
        interrupted=interrupted,
        collection_failed=collection_failed,
    )
    assert state == expected_state
    assert reason == expected_reason


def test_write_hitting_busy_timeout_uses_fallback_and_merges_at_end(tmp_path: Path) -> None:
    db_path = database_path(tmp_path)
    ensure_database(db_path)

    default_conn = connect_database(db_path)
    try:
        assert default_conn.execute("PRAGMA busy_timeout").fetchone()[0] == DEFAULT_BUSY_TIMEOUT_MS
        assert DEFAULT_BUSY_TIMEOUT_MS == 10_000
    finally:
        default_conn.close()

    run_id = "20261216T101500Z_HOST_abc123"
    files_dir = run_files_dir(tmp_path, run_id)
    masker = Masker(["SUPERSECRET42"])
    clock = _FakeClock()

    setup_recorder = RunRecorder(db_path, run_id, files_dir, masker, clock=clock)
    entry = _entry()
    setup_recorder.create_run(_metadata(run_id))
    setup_recorder.seed_not_run_results([entry])

    worker_recorder = RunRecorder(
        db_path,
        run_id,
        files_dir,
        masker,
        worker_id="gw0",
        busy_timeout_ms=20,
        clock=clock,
    )
    locker = connect_database(db_path)
    try:
        locker.execute("BEGIN IMMEDIATE")
        worker_recorder.record_case_started("ORD-1", "", entry=entry)
        step = StepRecord(order=1, title="Check SUPERSECRET42", start=clock())
        worker_recorder.record_step_started("ORD-1", "", step)
        step.end = clock()
        step.status = "failed"
        step.error = "Failed with SUPERSECRET42"
        step.screenshots.append("artifacts/fail.png")
        worker_recorder.record_step_finished("ORD-1", "", step)
        worker_recorder.record_case_finished(
            entry,
            CaseRecord(
                status="failed",
                steps=[step],
                failures=[FailureRecord(phase="case", message="boom SUPERSECRET42")],
            ),
            used_apps=["shop"],
        )
    finally:
        if locker.in_transaction:
            locker.execute("ROLLBACK")
        locker.close()

    fallback = worker_recorder.fallback_path
    assert fallback.is_file()
    raw_fallback = fallback.read_text(encoding="utf-8")
    assert "SUPERSECRET42" not in raw_fallback
    assert MASK in raw_fallback

    state, reason = setup_recorder.finish_run(1)

    assert state == "failed"
    assert reason is None
    assert setup_recorder.end_recorded
    assert not fallback.exists()

    conn = connect_database(db_path)
    try:
        res = conn.execute("SELECT * FROM results WHERE run_id = ?", (run_id,)).fetchone()
        assert res is not None
        assert res["status"] == "failed"
        assert res["failure_phase"] == "case"
        assert "SUPERSECRET42" not in str(res["failure_message"])
        assert MASK in str(res["failure_message"])

        step_row = conn.execute("SELECT * FROM steps WHERE run_id = ?", (run_id,)).fetchone()
        assert step_row is not None
        assert step_row["status"] == "failed"
        assert "SUPERSECRET42" not in str(step_row["title"])
        assert "SUPERSECRET42" not in str(step_row["error_message"])
        assert json.loads(step_row["screenshots"]) == ["artifacts/fail.png"]
    finally:
        conn.close()


def test_fallback_merge_ignores_torn_last_record_and_removes_file(tmp_path: Path) -> None:
    db_path = database_path(tmp_path)
    ensure_database(db_path)
    run_id = "20261216T101500Z_HOST_abc123"
    files_dir = run_files_dir(tmp_path, run_id)
    clock = _FakeClock()
    recorder = RunRecorder(db_path, run_id, files_dir, Masker([]), worker_id="gw0", clock=clock)
    entry = _entry()
    recorder.create_run(_metadata(run_id))
    recorder.seed_not_run_results([entry])

    complete_step = {
        "op": "step_finished",
        "case_id": "ORD-1",
        "variant_id": "",
        "step_order": 1,
        "title": "Complete step",
        "started_at": "2026-12-16T10:15:00.000000Z",
        "finished_at": "2026-12-16T10:15:01.000000Z",
        "status": "passed",
        "eventually_attempts": None,
        "error_message": None,
        "screenshots": [],
    }
    torn_tail = b'{"op":"step_finished","case_id":"ORD-1","title":"cut-\xe2\x80'
    files_dir.mkdir(parents=True, exist_ok=True)
    recorder.fallback_path.write_bytes(
        json.dumps(complete_step, separators=(",", ":")).encode("utf-8") + b"\n" + torn_tail
    )

    merged = recorder.merge_fallbacks()

    assert merged == 1
    assert not recorder.fallback_path.exists()
    conn = connect_database(db_path)
    try:
        rows = conn.execute(
            "SELECT step_order, title, status FROM steps WHERE run_id = ?", (run_id,)
        ).fetchall()
        assert [(r["step_order"], r["title"], r["status"]) for r in rows] == [
            (1, "Complete step", "passed")
        ]
    finally:
        conn.close()


def test_fallback_merge_preserves_u2028_line_separator_in_messages(tmp_path: Path) -> None:
    db_path = database_path(tmp_path)
    ensure_database(db_path)
    run_id = "20261216T101500Z_HOST_abc123"
    files_dir = run_files_dir(tmp_path, run_id)
    clock = _FakeClock()
    setup_recorder = RunRecorder(db_path, run_id, files_dir, Masker([]), clock=clock)
    entry = _entry()
    setup_recorder.create_run(_metadata(run_id))
    setup_recorder.seed_not_run_results([entry])

    worker = RunRecorder(
        db_path, run_id, files_dir, Masker([]), worker_id="gw0", busy_timeout_ms=20, clock=clock
    )
    step = StepRecord(
        order=1,
        title="Line one\u2028Line two",
        start=clock(),
        end=clock(),
        status="failed",
        error="Boom\u2028details",
    )
    locker = connect_database(db_path)
    try:
        locker.execute("BEGIN IMMEDIATE")
        worker.record_case_finished(
            entry,
            CaseRecord(
                status="failed",
                steps=[step],
                failures=[FailureRecord(phase="case", message="Failure\u2028second part")],
            ),
        )
    finally:
        if locker.in_transaction:
            locker.execute("ROLLBACK")
        locker.close()

    assert worker.fallback_path.is_file()
    merged = setup_recorder.merge_fallbacks()
    assert merged == 1
    assert not worker.fallback_path.exists()

    conn = connect_database(db_path)
    try:
        res = conn.execute(
            "SELECT failure_message FROM results WHERE run_id = ?", (run_id,)
        ).fetchone()
        assert res is not None
        assert res["failure_message"] == "Failure\u2028second part"

        step_row = conn.execute(
            "SELECT title, error_message FROM steps WHERE run_id = ?", (run_id,)
        ).fetchone()
        assert step_row is not None
        assert step_row["title"] == "Line one\u2028Line two"
        assert step_row["error_message"] == "Boom\u2028details"
    finally:
        conn.close()


def test_fallback_merge_does_not_clobber_newer_step_finished(tmp_path: Path) -> None:
    db_path = database_path(tmp_path)
    ensure_database(db_path)
    run_id = "20261216T101500Z_HOST_abc123"
    files_dir = run_files_dir(tmp_path, run_id)
    clock = _FakeClock()

    lock_next = False

    def controlled_connect(path: Path) -> sqlite3.Connection:
        if lock_next:
            raise sqlite3.OperationalError("database is locked")
        return connect_database(path)

    recorder = RunRecorder(
        db_path,
        run_id,
        files_dir,
        Masker([]),
        worker_id="gw1",
        clock=clock,
        connection_factory=controlled_connect,
    )
    entry = _entry()
    recorder.create_run(_metadata(run_id))
    recorder.seed_not_run_results([entry])

    step = StepRecord(order=1, title="Step 1", start=clock())
    lock_next = True
    recorder.record_step_started("ORD-1", "", step)

    lock_next = False
    step.end = clock()
    step.status = "passed"
    recorder.record_step_finished("ORD-1", "", step)

    assert recorder.fallback_path.is_file()
    recorder.merge_fallbacks()
    assert not recorder.fallback_path.exists()

    conn = connect_database(db_path)
    try:
        row = conn.execute(
            "SELECT status, finished_at FROM steps WHERE run_id = ?", (run_id,)
        ).fetchone()
        assert row is not None
        assert row["status"] == "passed"
        assert row["finished_at"] is not None
    finally:
        conn.close()


def test_started_but_unfinished_case_becomes_stopped_on_run_end(tmp_path: Path) -> None:
    db_path = database_path(tmp_path)
    ensure_database(db_path)
    run_id = "20261216T101500Z_HOST_abc123"
    clock = _FakeClock()
    recorder = RunRecorder(
        db_path, run_id, run_files_dir(tmp_path, run_id), Masker([]), clock=clock
    )

    e1 = _entry(case_id="ORD-1")
    e2 = _entry(case_id="ORD-2")
    recorder.create_run(_metadata(run_id))
    recorder.seed_not_run_results([e1, e2])

    recorder.record_case_started("ORD-1", "")
    step1 = StepRecord(order=1, title="First", start=clock(), end=clock(), status="passed")
    recorder.record_step_finished("ORD-1", "", step1)
    step2 = StepRecord(order=2, title="In progress", start=clock(), status="running")
    recorder.record_step_started("ORD-1", "", step2)

    state, _ = recorder.finish_run(2)
    assert state == "interrupted"

    conn = connect_database(db_path)
    try:
        rows = {
            r["case_id"]: r["status"]
            for r in conn.execute(
                "SELECT case_id, status FROM results WHERE run_id = ?", (run_id,)
            ).fetchall()
        }
        assert rows == {"ORD-1": "stopped", "ORD-2": "not run"}

        steps = [
            (r["step_order"], r["status"])
            for r in conn.execute(
                "SELECT step_order, status FROM steps WHERE run_id = ? ORDER BY step_order",
                (run_id,),
            ).fetchall()
        ]
        assert steps == [(1, "passed"), (2, "running")]

        run_row = conn.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
        assert run_row is not None
        assert run_row["stopped_count"] == 1
        assert run_row["not_run_count"] == 1
    finally:
        conn.close()


def test_finish_run_failure_sets_run_to_error_with_masked_reason(tmp_path: Path) -> None:
    db_path = database_path(tmp_path)
    ensure_database(db_path)
    run_id = "20261216T101500Z_HOST_abc123"
    files_dir = run_files_dir(tmp_path, run_id)
    masker = Masker(["SECRET_FALLBACK"])
    recorder = RunRecorder(db_path, run_id, files_dir, masker, clock=_FakeClock())
    recorder.create_run(_metadata(run_id))

    files_dir.mkdir(parents=True, exist_ok=True)
    (files_dir / "fallback_gw0.jsonl").write_text(
        "{not valid json SECRET_FALLBACK\n", encoding="utf-8"
    )

    state, reason = recorder.finish_run(0)
    assert state == "error"
    assert reason is not None
    assert "SECRET_FALLBACK" not in reason
    assert recorder.end_recorded

    conn = connect_database(db_path)
    try:
        row = conn.execute(
            "SELECT state, reason, finished_at FROM runs WHERE run_id = ?", (run_id,)
        ).fetchone()
        assert row is not None
        assert row["state"] == "error"
        assert row["finished_at"] is not None
        assert row["reason"] is not None
        assert "SECRET_FALLBACK" not in str(row["reason"])
    finally:
        conn.close()


def test_finish_run_reports_unrecorded_when_database_stays_locked(tmp_path: Path) -> None:
    db_path = database_path(tmp_path)
    ensure_database(db_path)
    run_id = "20261216T101500Z_HOST_abc123"
    files_dir = run_files_dir(tmp_path, run_id)
    recorder = RunRecorder(
        db_path, run_id, files_dir, Masker([]), busy_timeout_ms=20, clock=_FakeClock()
    )
    recorder.create_run(_metadata(run_id))

    locker = connect_database(db_path)
    try:
        locker.execute("BEGIN IMMEDIATE")
        state, reason = recorder.finish_run(0)
    finally:
        if locker.in_transaction:
            locker.execute("ROLLBACK")
        locker.close()

    assert state == "error"
    assert reason is not None
    assert not recorder.end_recorded


def test_read_git_revision_handles_clean_dirty_and_unavailable(tmp_path: Path) -> None:
    assert read_git_revision(tmp_path, which=lambda _: None) == (None, None)

    seen_status_cmds: list[list[str]] = []

    def _run_clean(args: Sequence[str], cwd: Path) -> subprocess.CompletedProcess[str]:
        if "rev-parse" in args:
            return subprocess.CompletedProcess(list(args), 0, stdout="deadbeef1234\n", stderr="")
        seen_status_cmds.append(list(args))
        return subprocess.CompletedProcess(list(args), 0, stdout="", stderr="")

    clean = read_git_revision(tmp_path, which=lambda _: "/usr/bin/git", run_command=_run_clean)
    assert clean == ("deadbeef1234", False)
    assert seen_status_cmds == [["/usr/bin/git", "--no-optional-locks", "status", "--porcelain"]]

    def _run_dirty(args: Sequence[str], cwd: Path) -> subprocess.CompletedProcess[str]:
        if "rev-parse" in args:
            return subprocess.CompletedProcess(list(args), 0, stdout="deadbeef1234\n", stderr="")
        assert list(args) == ["/usr/bin/git", "--no-optional-locks", "status", "--porcelain"]
        return subprocess.CompletedProcess(list(args), 0, stdout=" M file.py\n", stderr="")

    dirty = read_git_revision(tmp_path, which=lambda _: "/usr/bin/git", run_command=_run_dirty)
    assert dirty == ("deadbeef1234", True)

    def _run_not_repo(args: Sequence[str], cwd: Path) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(list(args), 128, stdout="", stderr="not a git repo")

    not_repo = read_git_revision(
        tmp_path, which=lambda _: "/usr/bin/git", run_command=_run_not_repo
    )
    assert not_repo == (None, None)


def test_close_abandoned_runs_returns_empty_for_missing_database(tmp_path: Path) -> None:
    db_path = database_path(tmp_path)
    assert close_abandoned_runs(db_path, tmp_path, Masker([]), clock=_FakeClock()) == []
    assert not db_path.exists()


def test_close_abandoned_runs_closes_running_runs_merges_fallback_and_respects_keep(
    tmp_path: Path,
) -> None:
    db_path = database_path(tmp_path)
    ensure_database(db_path)
    clock = _FakeClock()
    masker = Masker([])

    run_a = "20261216T101500Z_HOST_abnd01"
    run_b = "20261216T101600Z_HOST_abnd02"
    run_done = "20261216T101700Z_HOST_done01"
    run_keep = "20261216T101800Z_HOST_keep01"

    e1 = _entry(case_id="ORD-1")
    e2 = _entry(case_id="ORD-2")
    e3 = _entry(case_id="ORD-3")

    rec_a = RunRecorder(db_path, run_a, run_files_dir(tmp_path, run_a), masker, clock=clock)
    rec_a.create_run(_metadata(run_a))
    rec_a.seed_not_run_results([e1, e2, e3])
    rec_a.record_case_started("ORD-1", "")
    rec_a.record_case_finished(e1, CaseRecord(status="passed"))
    rec_a.record_case_started("ORD-2", "")

    rec_b = RunRecorder(db_path, run_b, run_files_dir(tmp_path, run_b), masker, clock=clock)
    rec_b.create_run(_metadata(run_b))
    rec_b.seed_not_run_results([e1, e2, e3])
    rec_b.record_case_started("ORD-1", "")

    worker_b = RunRecorder(
        db_path,
        run_b,
        run_files_dir(tmp_path, run_b),
        masker,
        worker_id="gw0",
        busy_timeout_ms=20,
        clock=clock,
    )
    locker = connect_database(db_path)
    try:
        locker.execute("BEGIN IMMEDIATE")
        worker_b.record_case_finished(e3, CaseRecord(status="passed"))
    finally:
        if locker.in_transaction:
            locker.execute("ROLLBACK")
        locker.close()
    assert worker_b.fallback_path.is_file()

    rec_done = RunRecorder(
        db_path, run_done, run_files_dir(tmp_path, run_done), masker, clock=clock
    )
    rec_done.create_run(_metadata(run_done))
    rec_done.seed_not_run_results([e1])
    rec_done.record_case_started("ORD-1", "")
    rec_done.record_case_finished(e1, CaseRecord(status="passed"))
    rec_done.finish_run(0)
    done_state_before = rec_done.read_run_state()

    rec_keep = RunRecorder(
        db_path, run_keep, run_files_dir(tmp_path, run_keep), masker, clock=clock
    )
    rec_keep.create_run(_metadata(run_keep))
    rec_keep.seed_not_run_results([e1])
    rec_keep.record_case_started("ORD-1", "")

    closed = close_abandoned_runs(db_path, tmp_path, masker, keep=run_keep, clock=clock)

    assert closed == [run_a, run_b]
    assert not worker_b.fallback_path.exists()

    conn = connect_database(db_path)
    try:
        row_a = conn.execute("SELECT * FROM runs WHERE run_id = ?", (run_a,)).fetchone()
        assert row_a is not None
        assert row_a["state"] == "interrupted"
        assert row_a["reason"] is None
        assert row_a["finished_at"] is not None
        assert (
            row_a["total_count"],
            row_a["passed_count"],
            row_a["stopped_count"],
            row_a["not_run_count"],
        ) == (3, 1, 1, 1)
        res_a = {
            str(r["case_id"]): str(r["status"])
            for r in conn.execute(
                "SELECT case_id, status FROM results WHERE run_id = ?", (run_a,)
            ).fetchall()
        }
        assert res_a == {"ORD-1": "passed", "ORD-2": "stopped", "ORD-3": "not run"}

        row_b = conn.execute("SELECT * FROM runs WHERE run_id = ?", (run_b,)).fetchone()
        assert row_b is not None
        assert row_b["state"] == "interrupted"
        assert row_b["finished_at"] is not None
        assert (
            row_b["total_count"],
            row_b["passed_count"],
            row_b["stopped_count"],
            row_b["not_run_count"],
        ) == (3, 1, 1, 1)
        res_b = {
            str(r["case_id"]): str(r["status"])
            for r in conn.execute(
                "SELECT case_id, status FROM results WHERE run_id = ?", (run_b,)
            ).fetchall()
        }
        assert res_b == {"ORD-1": "stopped", "ORD-2": "not run", "ORD-3": "passed"}

        assert rec_done.read_run_state() == done_state_before

        row_keep = conn.execute(
            "SELECT state, finished_at FROM runs WHERE run_id = ?", (run_keep,)
        ).fetchone()
        assert row_keep is not None
        assert (row_keep["state"], row_keep["finished_at"]) == ("running", None)
        res_keep = conn.execute(
            "SELECT status, finished_at FROM results WHERE run_id = ?", (run_keep,)
        ).fetchone()
        assert res_keep is not None
        assert (res_keep["status"], res_keep["finished_at"]) == ("not run", None)
    finally:
        conn.close()


def test_close_abandoned_runs_skips_one_failing_run_and_closes_the_rest(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    db_path = database_path(tmp_path)
    ensure_database(db_path)
    clock = _FakeClock()
    masker = Masker([])

    bad_id = "not-a-valid-run-id"
    bad_fb_id = "20261216T101500Z_HOST_badfb1"
    good_id = "20261216T101600Z_HOST_good01"

    conn = connect_database(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "INSERT INTO runs ("
            "run_id, machine, user_name, environment, selection, parallel_limit, "
            "browser, framework_version, started_at, state"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                bad_id,
                "HOST",
                "qa",
                "qa",
                "all",
                1,
                "chromium",
                "0.1.0",
                "2026-12-16T10:14:00.000000Z",
                "running",
            ),
        )
        conn.execute("COMMIT")
    finally:
        conn.close()

    rec_bad_fb = RunRecorder(
        db_path, bad_fb_id, run_files_dir(tmp_path, bad_fb_id), masker, clock=clock
    )
    rec_bad_fb.create_run(_metadata(bad_fb_id))
    rec_bad_fb.files_dir.mkdir(parents=True, exist_ok=True)
    (rec_bad_fb.files_dir / "fallback_gw0.jsonl").write_text("{corrupt\n", encoding="utf-8")

    rec_good = RunRecorder(db_path, good_id, run_files_dir(tmp_path, good_id), masker, clock=clock)
    rec_good.create_run(_metadata(good_id))

    with caplog.at_level(logging.WARNING, logger="sta_fw.recorder"):
        closed = close_abandoned_runs(db_path, tmp_path, masker, clock=clock)

    assert closed == [bad_fb_id, good_id]
    assert [record.getMessage() for record in caplog.records] == [
        "Could not close abandoned run with an invalid run id; "
        "it stays running until the next start",
        "Skipped 1 unreadable line(s) of the recording fallback file fallback_gw0.jsonl",
    ]
    conn = connect_database(db_path)
    try:
        states = {
            str(r["run_id"]): str(r["state"])
            for r in conn.execute("SELECT run_id, state FROM runs").fetchall()
        }
        assert states == {
            bad_id: "running",
            bad_fb_id: "interrupted",
            good_id: "interrupted",
        }
    finally:
        conn.close()


def test_close_abandoned_runs_skips_a_run_whose_own_lock_is_held(tmp_path: Path) -> None:
    db_path = database_path(tmp_path)
    ensure_database(db_path)
    clock = _FakeClock()
    masker = Masker([])
    live_id = "20261216T101500Z_HOST_live01"
    abandoned_id = "20261216T101600Z_HOST_aband1"
    for run_id in (live_id, abandoned_id):
        RunRecorder(
            db_path, run_id, run_files_dir(tmp_path, run_id), masker, clock=clock
        ).create_run(_metadata(run_id))

    with RunLock(run_files_dir(tmp_path, live_id), live_id):
        assert close_abandoned_runs(db_path, tmp_path, masker, clock=clock) == [abandoned_id]
        live_state = RunRecorder(
            db_path, live_id, run_files_dir(tmp_path, live_id), masker
        ).read_run_state()

    assert live_state == ("running", None)
    assert close_abandoned_runs(db_path, tmp_path, masker, clock=clock) == [live_id]


def test_close_abandoned_runs_names_a_run_it_could_not_close(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    db_path = database_path(tmp_path)
    ensure_database(db_path)
    masker = Masker([])
    stuck_id = "20261216T101500Z_HOST_stuck1"
    RunRecorder(
        db_path, stuck_id, run_files_dir(tmp_path, stuck_id), masker, clock=_FakeClock()
    ).create_run(_metadata(stuck_id))

    def fail(self: RunRecorder, *args: object, **kwargs: object) -> None:
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(RunRecorder, "finish_run", fail)
    with caplog.at_level(logging.WARNING, logger="sta_fw.recorder"):
        assert close_abandoned_runs(db_path, tmp_path, masker, clock=_FakeClock()) == []

    assert [record.getMessage() for record in caplog.records] == [
        f"Could not close abandoned run {stuck_id}; it stays running until the next start"
    ]


_UNDECODABLE = "bad name " + "\udcff"
_STORED_UNDECODABLE = "bad name \\udcff"


def _recorder_with_run(tmp_path: Path, **kwargs: object) -> RunRecorder:
    db_path = database_path(tmp_path)
    ensure_database(db_path)
    run_id = "20261216T101500Z_HOST_abc123"
    recorder = RunRecorder(
        db_path,
        run_id,
        run_files_dir(tmp_path, run_id),
        Masker([]),
        clock=_FakeClock(),
        **kwargs,  # type: ignore[arg-type]
    )
    RunRecorder(db_path, run_id, recorder.files_dir, Masker([]), clock=_FakeClock()).create_run(
        _metadata(run_id)
    )
    return recorder


def _undecodable_case(clock: _FakeClock) -> CaseRecord:
    step = StepRecord(
        order=1, title=_UNDECODABLE, start=clock(), end=clock(), status="failed", error=_UNDECODABLE
    )
    return CaseRecord(
        status="failed",
        steps=[step],
        failures=[FailureRecord(phase="case", message=_UNDECODABLE)],
    )


def test_text_with_a_lone_surrogate_is_stored_escaped_instead_of_aborting(tmp_path: Path) -> None:
    recorder = _recorder_with_run(tmp_path)
    clock = _FakeClock()
    case = _undecodable_case(clock)

    recorder.record_step_started("ORD-1", "", case.steps[0])
    recorder.record_case_finished(_entry(), case)
    state, reason = recorder.finish_run(3, output_tail=f"INTERNALERROR {_UNDECODABLE}")

    assert (state, reason) == ("error", f"INTERNALERROR {_STORED_UNDECODABLE}")
    assert not recorder.fallback_path.exists()
    conn = connect_database(recorder.db_path)
    try:
        result = conn.execute("SELECT failure_message FROM results").fetchone()
        step_row = conn.execute("SELECT title, error_message FROM steps").fetchone()
        run_row = conn.execute("SELECT reason FROM runs").fetchone()
    finally:
        conn.close()
    assert _STORED_UNDECODABLE in result["failure_message"]
    assert step_row["title"] == _STORED_UNDECODABLE
    assert _STORED_UNDECODABLE in step_row["error_message"]
    assert run_row["reason"] == f"INTERNALERROR {_STORED_UNDECODABLE}"


def test_text_with_a_lone_surrogate_reaches_the_fallback_file_and_merges(tmp_path: Path) -> None:
    recorder = _recorder_with_run(tmp_path, worker_id="gw0", busy_timeout_ms=20)
    locker = connect_database(recorder.db_path)
    try:
        locker.execute("BEGIN IMMEDIATE")
        recorder.record_case_finished(_entry(), _undecodable_case(_FakeClock()))
    finally:
        locker.execute("ROLLBACK")
        locker.close()

    event = json.loads(recorder.fallback_path.read_text(encoding="utf-8"))
    assert event["failure_message"] == _STORED_UNDECODABLE
    assert recorder.merge_fallbacks() == 1
    conn = connect_database(recorder.db_path)
    try:
        title = conn.execute("SELECT title FROM steps").fetchone()["title"]
    finally:
        conn.close()
    assert title == _STORED_UNDECODABLE


def test_any_database_failure_writes_the_event_to_the_fallback_file(tmp_path: Path) -> None:
    def broken(_path: Path) -> sqlite3.Connection:
        raise sqlite3.DatabaseError("file is not a database")

    recorder = _recorder_with_run(tmp_path, connection_factory=broken)
    step = StepRecord(order=1, title="Open the page", start=_FakeClock()())

    recorder.record_step_started("ORD-1", "", step)

    event = json.loads(recorder.fallback_path.read_text(encoding="utf-8"))
    assert (event["op"], event["title"]) == ("step_started", "Open the page")


def test_fallback_merge_skips_bad_lines_and_keeps_merging_the_rest(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    recorder = _recorder_with_run(tmp_path, worker_id="gw0")
    recorder.seed_not_run_results([_entry()])

    def step_line(order: int) -> bytes:
        event = {
            "op": "step_started",
            "case_id": "ORD-1",
            "variant_id": "",
            "step_order": order,
            "title": f"Step {order}",
            "started_at": "2026-12-16T10:15:00.000000Z",
            "finished_at": None,
            "status": "running",
            "eventually_attempts": None,
            "error_message": None,
            "screenshots": [],
        }
        return json.dumps(event).encode("utf-8") + b"\n"

    recorder.files_dir.mkdir(parents=True, exist_ok=True)
    recorder.fallback_path.write_bytes(
        step_line(1)
        + b"{corrupt\n"
        + b'{"op": "step_started", "case_id": "ORD-1", "variant_id": ""}\n'
        + b"\xff\xfe not utf-8\n"
        + b"[1, 2]\n"
        + step_line(2)
    )

    with caplog.at_level(logging.WARNING, logger="sta_fw.recorder"):
        merged = recorder.merge_fallbacks()

    assert merged == 2
    assert not recorder.fallback_path.exists()
    assert [record.getMessage() for record in caplog.records] == [
        "Skipped 4 unreadable line(s) of the recording fallback file fallback_gw0.jsonl"
    ]
    conn = connect_database(recorder.db_path)
    try:
        titles = [row["title"] for row in conn.execute("SELECT title FROM steps ORDER BY 1")]
    finally:
        conn.close()
    assert titles == ["Step 1", "Step 2"]


def test_finish_run_still_marks_stopped_cases_when_a_fallback_line_is_bad(tmp_path: Path) -> None:
    recorder = _recorder_with_run(tmp_path, worker_id="gw0")
    recorder.seed_not_run_results([_entry()])
    recorder.record_case_started("ORD-1", "")
    recorder.files_dir.mkdir(parents=True, exist_ok=True)
    recorder.fallback_path.write_bytes(b"{corrupt\n")

    state, reason = recorder.finish_run(1)

    assert (state, reason) == ("failed", "One or more cases stopped before finishing")
    conn = connect_database(recorder.db_path)
    try:
        status = conn.execute("SELECT status FROM results").fetchone()["status"]
    finally:
        conn.close()
    assert status == "stopped"


@pytest.mark.parametrize(
    ("visible", "stored"),
    [(True, 1), (False, 0), (None, None)],
    ids=["shown", "hidden", "unknown"],
)
def test_the_browser_visibility_is_stored_as_one_zero_or_null(
    tmp_path: Path, visible: bool | None, stored: int | None
) -> None:
    db_path = database_path(tmp_path)
    ensure_database(db_path)
    run_id = "20261216T101500Z_HOST_abc123"
    recorder = RunRecorder(db_path, run_id, run_files_dir(tmp_path, run_id), Masker([]))

    recorder.create_run(replace(_metadata(run_id), browser_visible=visible))

    with closing(connect_database(db_path)) as conn:
        row = conn.execute(
            "SELECT browser_visible FROM runs WHERE run_id = ?", (run_id,)
        ).fetchone()
    assert row["browser_visible"] == stored


@pytest.mark.parametrize(
    "mode",
    ["clean", "sign_in_profile", "my_browser", None],
    ids=["clean", "sign-in-profile", "my-browser", "unknown"],
)
def test_the_browser_mode_is_stored_on_the_run(tmp_path: Path, mode: str | None) -> None:
    db_path = database_path(tmp_path)
    ensure_database(db_path)
    run_id = "20261216T101500Z_HOST_abc123"
    recorder = RunRecorder(db_path, run_id, run_files_dir(tmp_path, run_id), Masker([]))

    recorder.create_run(replace(_metadata(run_id), browser_mode=mode))

    with closing(connect_database(db_path)) as conn:
        row = conn.execute("SELECT browser_mode FROM runs WHERE run_id = ?", (run_id,)).fetchone()
    assert row["browser_mode"] == mode


@pytest.mark.parametrize("mode", ["clean", "sign_in_profile", "my_browser", None])
def test_recorder_plugin_reads_browser_mode_from_config_stash(mode: BrowserMode | None) -> None:
    class _FakeConfig:
        def __init__(self) -> None:
            self.stash = pytest.Stash()

    config = _FakeConfig()
    if mode is not None:
        config.stash[BROWSER_MODE_KEY] = mode

    assert _browser_mode(cast(pytest.Config, config)) == mode
