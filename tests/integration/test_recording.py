from __future__ import annotations

import hashlib
import json
import multiprocessing
import shutil
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import NoReturn, Protocol

import pytest

from sta_fw.backup import backup_name
from sta_fw.cleanup import apply_cleanup, plan_cleanup
from sta_fw.config import load_project
from sta_fw.database import (
    connect_database,
    connect_readonly,
    database_owner,
    database_path,
    ensure_database,
    load_migrations,
)
from sta_fw.folders import resolve_folders
from sta_fw.markers import CatalogueEntry
from sta_fw.masking import MASK, Masker
from sta_fw.recorder import RunMetadata, RunRecorder
from sta_fw.records import StepRecord
from sta_fw.runlock import RESERVATION_FILENAME, run_lock_is_free
from sta_fw.runs import current_machine, current_os_user, run_files_dir

pytestmark = pytest.mark.integration

# A hung child run fails its test after this long instead of blocking the gate.
_SUBPROCESS_TIMEOUT_SECONDS = 120

_AUTOMATION_YAML = (
    "name: Demo\n"
    "default_environment: qa\n"
    "tags:\n"
    "  smoke: Quick check\n"
    "  p1: Priority 1\n"
    "references:\n"
    "  jira: Jira ticket\n"
)


class _WaitBarrier(Protocol):
    def wait(self, timeout: float | None = None) -> int: ...


def _write_file(root: Path, rel_path: str, content: str) -> Path:
    target = root / rel_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    return target


def _make_project(
    pytester: pytest.Pytester,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    env_yaml: str | None = None,
) -> Path:
    work = tmp_path / "work"
    monkeypatch.setenv("STA_FW_OUTPUT_FOLDER", str(tmp_path / "output"))
    monkeypatch.setenv("STA_FW_WORK_FOLDER", str(work))

    pytester.makeini("[pytest]\n")
    (pytester.path / "automation.yaml").write_text(_AUTOMATION_YAML, encoding="utf-8")
    _write_file(
        pytester.path,
        "apps/shop/actions.py",
        "from sta_fw import App\n\nclass Shop(App):\n    pass\n",
    )
    default_env = (
        "production: false\n"
        "apps:\n"
        "  shop:\n"
        "    api_url: https://qa.shop.example.com/api\n"
        "    secrets: [SHOP_TOKEN]\n"
    )
    _write_file(
        pytester.path,
        "environments/qa.yaml",
        default_env if env_yaml is None else env_yaml,
    )
    return work


def _concurrent_step_writer(
    db_path_str: str,
    run_id: str,
    files_dir_str: str,
    worker_index: int,
    steps_per_worker: int,
    barrier: _WaitBarrier,
) -> None:
    db_path = Path(db_path_str)
    files_dir = Path(files_dir_str)
    recorder = RunRecorder(
        db_path,
        run_id,
        files_dir,
        Masker([]),
        worker_id=f"proc{worker_index}",
    )
    case_id = f"CON-{worker_index + 1}"
    barrier.wait(timeout=15.0)
    recorder.record_case_started(case_id, "")
    for idx in range(1, steps_per_worker + 1):
        started = datetime.now(UTC)
        step = StepRecord(order=idx, title=f"Worker {worker_index} step {idx}", start=started)
        recorder.record_step_started(case_id, "", step)
        step.end = datetime.now(UTC)
        step.status = "passed"
        recorder.record_step_finished(case_id, "", step)


def test_no_database_opened_without_record_or_run_id(
    pytester: pytest.Pytester,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    work = _make_project(pytester, tmp_path, monkeypatch)
    _write_file(
        pytester.path,
        "workflows/sales/orders/test_orders.py",
        'import pytest\n\n@pytest.mark.case_id("ORD-1")\ndef test_plain():\n    assert True\n',
    )
    db_path = database_path(work)
    ensure_database(db_path)
    before_digest = hashlib.sha256(db_path.read_bytes()).hexdigest()

    real_connect = sqlite3.connect

    def _forbid_connect(*args: object, **kwargs: object) -> NoReturn:
        raise AssertionError(f"Plain run must not open SQLite database: {args!r} {kwargs!r}")

    monkeypatch.setattr(sqlite3, "connect", _forbid_connect)
    try:
        result = pytester.runpytest()
    finally:
        monkeypatch.setattr(sqlite3, "connect", real_connect)

    assert result.ret == pytest.ExitCode.OK, result.stdout.str() + result.stderr.str()
    assert hashlib.sha256(db_path.read_bytes()).hexdigest() == before_digest
    conn = connect_database(db_path)
    try:
        assert conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 0
    finally:
        conn.close()


def test_run_id_with_missing_run_is_refused(
    pytester: pytest.Pytester,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    work = _make_project(pytester, tmp_path, monkeypatch)
    _write_file(
        pytester.path,
        "workflows/sales/orders/test_orders.py",
        'import pytest\n\n@pytest.mark.case_id("ORD-1")\ndef test_plain():\n    assert True\n',
    )
    missing_id = "20261216T101500Z_HOST_abc123"

    first = pytester.runpytest("--run-id", missing_id)
    assert first.ret == pytest.ExitCode.USAGE_ERROR
    assert missing_id in first.stderr.str()
    assert not database_path(work).exists()

    ensure_database(database_path(work))
    second = pytester.runpytest("--run-id", missing_id)
    assert second.ret == pytest.ExitCode.USAGE_ERROR
    assert missing_id in second.stderr.str()


def test_record_outside_project_is_usage_error(pytester: pytest.Pytester) -> None:
    pytester.makeini("[pytest]\n")
    pytester.makepyfile("def test_plain():\n    assert True\n")

    result = pytester.runpytest("--record")

    assert result.ret == pytest.ExitCode.USAGE_ERROR
    assert "--record needs a project folder with automation.yaml" in result.stderr.str()


def test_record_full_run_with_steps_tags_refs_apps_and_secret_masking(
    pytester: pytest.Pytester,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    work = _make_project(pytester, tmp_path, monkeypatch)
    secret_val = "S3cr3tToken999"
    monkeypatch.setenv("SHOP_TOKEN", secret_val)

    _write_file(
        pytester.path,
        "workflows/sales/orders/test_orders.py",
        '"""Order processing scenario."""\n\n'
        "import pytest\n"
        "from sta_fw import eventually, step\n\n"
        '@pytest.mark.case_id("ORD-1")\n'
        "@pytest.mark.smoke\n"
        '@pytest.mark.ref(jira="PROJ-101")\n'
        '@pytest.mark.parametrize("payment", ["card", "wallet"])\n'
        "def test_order_paid(shop, payment):\n"
        '    """Paid order succeeds."""\n'
        "    _ = shop.api\n"
        "    answers = iter([False, True])\n"
        '    with step(f"Pay with {payment}"):\n'
        "        eventually(lambda: next(answers), sleep=lambda _s: None)\n\n"
        '@pytest.mark.case_id("ORD-2")\n'
        "@pytest.mark.p1\n"
        "def test_unused_app(shop):\n"
        '    """Declares shop without using it."""\n'
        "    assert shop.name == 'shop'\n\n"
        '@pytest.mark.case_id("ORD-3")\n'
        "@pytest.mark.smoke\n"
        "def test_failing_with_secret(shop):\n"
        '    """Failure message contains a secret that must be masked."""\n'
        '    token = shop.secret("SHOP_TOKEN").reveal()\n'
        '    raise AssertionError(f"Rejected token={token}")\n\n',
    )

    result = pytester.runpytest("--record")
    assert result.ret == pytest.ExitCode.TESTS_FAILED, result.stdout.str() + result.stderr.str()

    conn = connect_database(database_path(work))
    try:
        runs = conn.execute("SELECT * FROM runs").fetchall()
        assert len(runs) == 1
        run = runs[0]
        run_id = str(run["run_id"])
        assert run["state"] == "failed"
        assert run["environment"] == "qa"
        assert run["browser"] == "chromium"
        assert run["total_count"] == 4
        assert run["passed_count"] == 3
        assert run["failed_count"] == 1
        assert run["finished_at"] is not None

        res_rows = {
            (str(r["case_id"]), str(r["variant_id"])): r
            for r in conn.execute("SELECT * FROM results WHERE run_id = ?", (run_id,)).fetchall()
        }
        assert res_rows[("ORD-1", "card")]["status"] == "passed"
        assert res_rows[("ORD-1", "wallet")]["status"] == "passed"
        assert res_rows[("ORD-2", "")]["status"] == "passed"

        failed = res_rows[("ORD-3", "")]
        assert failed["status"] == "failed"
        assert failed["failure_phase"] == "case"
        assert failed["failure_message"] is not None
        assert secret_val not in str(failed["failure_message"])
        assert MASK in str(failed["failure_message"])

        ord1_tags = [
            str(r["tag"])
            for r in conn.execute(
                "SELECT tag FROM result_tags WHERE run_id = ? AND case_id = 'ORD-1' "
                "AND variant_id = 'card'",
                (run_id,),
            ).fetchall()
        ]
        assert ord1_tags == ["smoke"]

        ord1_refs = [
            (str(r["key"]), str(r["value"]))
            for r in conn.execute(
                "SELECT key, value FROM result_refs WHERE run_id = ? AND case_id = 'ORD-1' "
                "AND variant_id = 'card'",
                (run_id,),
            ).fetchall()
        ]
        assert ord1_refs == [("jira", "PROJ-101")]

        ord1_apps = [
            str(r["app"])
            for r in conn.execute(
                "SELECT app FROM result_apps WHERE run_id = ? AND case_id = 'ORD-1' "
                "AND variant_id = 'card'",
                (run_id,),
            ).fetchall()
        ]
        assert ord1_apps == ["shop"]

        ord2_used_apps = conn.execute(
            "SELECT app FROM result_apps WHERE run_id = ? AND case_id = 'ORD-2'",
            (run_id,),
        ).fetchall()
        assert ord2_used_apps == []

        ord2_declared_apps = [
            str(r["app"])
            for r in conn.execute("SELECT app FROM case_apps WHERE case_id = 'ORD-2'").fetchall()
        ]
        assert ord2_declared_apps == ["shop"]

        step_row = conn.execute(
            "SELECT * FROM steps WHERE run_id = ? AND case_id = 'ORD-1' AND variant_id = 'card'",
            (run_id,),
        ).fetchone()
        assert step_row is not None
        assert step_row["title"] == "Pay with card"
        assert step_row["status"] == "passed"
        assert step_row["eventually_attempts"] == 2
        assert json.loads(step_row["screenshots"]) == []
    finally:
        conn.close()


def test_retagging_and_moving_case_between_recorded_runs_keeps_first_run_unchanged(
    pytester: pytest.Pytester,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    work = _make_project(pytester, tmp_path, monkeypatch)
    old_file = _write_file(
        pytester.path,
        "workflows/sales/orders/test_orders.py",
        '"""Sales orders scenario."""\n\n'
        "import pytest\n\n"
        '@pytest.mark.case_id("ORD-1")\n'
        "@pytest.mark.smoke\n"
        '@pytest.mark.ref(jira="PROJ-1")\n'
        "def test_order_flow():\n"
        '    """Initial order flow."""\n'
        "    assert True\n",
    )

    first = pytester.runpytest("--record")
    assert first.ret == pytest.ExitCode.OK, first.stdout.str() + first.stderr.str()

    moved_file = pytester.path / "workflows/warehouse/dispatch/test_moved.py"
    moved_file.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(old_file), str(moved_file))
    moved_file.write_text(
        '"""Dispatch scenario."""\n\n'
        "import pytest\n\n"
        '@pytest.mark.case_id("ORD-1")\n'
        "@pytest.mark.p1\n"
        '@pytest.mark.ref(jira="PROJ-2")\n'
        "def test_order_flow():\n"
        '    """Moved order flow."""\n'
        "    assert True\n",
        encoding="utf-8",
    )

    second = pytester.runpytest("--record")
    assert second.ret == pytest.ExitCode.OK, second.stdout.str() + second.stderr.str()

    conn = connect_database(database_path(work))
    try:
        runs = conn.execute("SELECT run_id FROM runs ORDER BY started_at").fetchall()
        assert len(runs) == 2
        run1_id = str(runs[0]["run_id"])
        run2_id = str(runs[1]["run_id"])

        r1 = conn.execute("SELECT * FROM results WHERE run_id = ?", (run1_id,)).fetchone()
        r2 = conn.execute("SELECT * FROM results WHERE run_id = ?", (run2_id,)).fetchone()
        assert r1 is not None
        assert r2 is not None
        assert (r1["area"], r1["workflow"], r1["scenario"], r1["case_title"]) == (
            "sales",
            "orders",
            "orders",
            "Initial order flow.",
        )
        assert (r2["area"], r2["workflow"], r2["scenario"], r2["case_title"]) == (
            "warehouse",
            "dispatch",
            "moved",
            "Moved order flow.",
        )

        r1_tags = [
            str(r["tag"])
            for r in conn.execute(
                "SELECT tag FROM result_tags WHERE run_id = ?", (run1_id,)
            ).fetchall()
        ]
        r2_tags = [
            str(r["tag"])
            for r in conn.execute(
                "SELECT tag FROM result_tags WHERE run_id = ?", (run2_id,)
            ).fetchall()
        ]
        assert r1_tags == ["smoke"]
        assert r2_tags == ["p1"]

        r1_refs = [
            (str(r["key"]), str(r["value"]))
            for r in conn.execute(
                "SELECT key, value FROM result_refs WHERE run_id = ?", (run1_id,)
            ).fetchall()
        ]
        r2_refs = [
            (str(r["key"]), str(r["value"]))
            for r in conn.execute(
                "SELECT key, value FROM result_refs WHERE run_id = ?", (run2_id,)
            ).fetchall()
        ]
        assert r1_refs == [("jira", "PROJ-1")]
        assert r2_refs == [("jira", "PROJ-2")]
    finally:
        conn.close()


def test_run_states_passed_skipped_nothing_collected_interrupted_and_teardown_error(
    pytester: pytest.Pytester,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    work = _make_project(pytester, tmp_path, monkeypatch)
    _write_file(
        pytester.path,
        "workflows/sales/orders/test_states.py",
        "import pytest\n\n"
        "@pytest.fixture\n"
        "def bad_teardown():\n"
        "    yield\n"
        '    raise RuntimeError("teardown failed")\n\n'
        '@pytest.mark.case_id("ST-1")\n'
        "def test_passes():\n"
        "    assert True\n\n"
        '@pytest.mark.case_id("ST-2")\n'
        '@pytest.mark.skip(reason="not applicable")\n'
        "def test_skipped():\n"
        "    assert True\n\n"
        '@pytest.mark.case_id("ST-3")\n'
        "def test_interrupt():\n"
        "    raise KeyboardInterrupt\n\n"
        '@pytest.mark.case_id("ST-4")\n'
        "def test_teardown_error(bad_teardown):\n"
        "    assert True\n",
    )

    passed_run = pytester.runpytest("--record", "-k", "test_passes")
    skipped_run = pytester.runpytest("--record", "-k", "test_skipped")
    empty_run = pytester.runpytest("--record", "-k", "no_matching_test_name")
    interrupted_run = pytester.runpytest_subprocess(
        "--record", "-k", "test_interrupt", timeout=_SUBPROCESS_TIMEOUT_SECONDS
    )
    teardown_run = pytester.runpytest("--record", "-k", "test_teardown_error")

    assert passed_run.ret == pytest.ExitCode.OK
    assert skipped_run.ret == pytest.ExitCode.OK
    assert empty_run.ret == pytest.ExitCode.NO_TESTS_COLLECTED
    assert interrupted_run.ret == pytest.ExitCode.INTERRUPTED
    assert teardown_run.ret == pytest.ExitCode.TESTS_FAILED

    conn = connect_database(database_path(work))
    try:
        runs = conn.execute("SELECT * FROM runs ORDER BY started_at").fetchall()
        assert len(runs) == 5

        assert runs[0]["state"] == "passed"

        assert runs[1]["state"] == "error"
        assert runs[1]["reason"] == "Every case was skipped"

        assert runs[2]["state"] == "error"
        assert runs[2]["reason"] == "No cases were collected"

        assert runs[3]["state"] == "interrupted"
        assert runs[3]["reason"] is None
        int_res = conn.execute(
            "SELECT status FROM results WHERE run_id = ?",
            (runs[3]["run_id"],),
        ).fetchone()
        assert int_res is not None
        assert int_res["status"] == "stopped"

        assert runs[4]["state"] == "failed"
        assert runs[4]["error_count"] == 1
        td_res = conn.execute(
            "SELECT status, failure_phase FROM results WHERE run_id = ?",
            (runs[4]["run_id"],),
        ).fetchone()
        assert td_res is not None
        assert td_res["status"] == "error"
        assert td_res["failure_phase"] == "teardown"
    finally:
        conn.close()


def test_run_id_attaches_to_precreated_run_row(
    pytester: pytest.Pytester,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    work = _make_project(pytester, tmp_path, monkeypatch)
    _write_file(
        pytester.path,
        "workflows/sales/orders/test_orders.py",
        'import pytest\n\n@pytest.mark.case_id("ORD-1")\ndef test_ok():\n    assert True\n',
    )
    run_id = "20261216T101500Z_HOST_pre001"
    db_path = database_path(work)
    ensure_database(db_path)
    pre = RunRecorder(db_path, run_id, run_files_dir(work, run_id), Masker([]))
    pre.create_run(
        RunMetadata(
            run_id=run_id,
            machine="HOST",
            user_name="qa",
            environment="qa",
            selection="suite:smoke",
            parallel_limit=1,
            git_commit=None,
            git_dirty=None,
            browser="chromium",
            framework_version="0.1.0",
        )
    )

    result = pytester.runpytest("--run-id", run_id)
    assert result.ret == pytest.ExitCode.OK, result.stdout.str() + result.stderr.str()

    conn = connect_database(db_path)
    try:
        run = conn.execute(
            "SELECT state, passed_count FROM runs WHERE run_id = ?", (run_id,)
        ).fetchone()
        assert run is not None
        assert run["state"] == "passed"
        assert run["passed_count"] == 1
    finally:
        conn.close()


def test_run_id_refuses_finished_run_and_leaves_it_unchanged(
    pytester: pytest.Pytester,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    work = _make_project(pytester, tmp_path, monkeypatch)
    _write_file(
        pytester.path,
        "workflows/sales/orders/test_orders.py",
        "import pytest\n"
        "from sta_fw import step\n\n"
        '@pytest.mark.case_id("ORD-1")\n'
        "def test_ok():\n"
        '    with step("Check"):\n'
        "        assert True\n",
    )

    first = pytester.runpytest("--record")
    assert first.ret == pytest.ExitCode.OK, first.stdout.str() + first.stderr.str()

    db_path = database_path(work)
    conn = connect_database(db_path)
    try:
        before_runs = [dict(r) for r in conn.execute("SELECT * FROM runs").fetchall()]
        before_results = [dict(r) for r in conn.execute("SELECT * FROM results").fetchall()]
        before_steps = [dict(r) for r in conn.execute("SELECT * FROM steps").fetchall()]
    finally:
        conn.close()
    assert len(before_runs) == 1
    finished_id = str(before_runs[0]["run_id"])

    refused = pytester.runpytest("--run-id", finished_id)
    assert refused.ret == pytest.ExitCode.USAGE_ERROR
    assert finished_id in refused.stderr.str()

    conn = connect_database(db_path)
    try:
        assert [dict(r) for r in conn.execute("SELECT * FROM runs").fetchall()] == before_runs
        assert [dict(r) for r in conn.execute("SELECT * FROM results").fetchall()] == before_results
        assert [dict(r) for r in conn.execute("SELECT * FROM steps").fetchall()] == before_steps

        # A row marked "running" that already has an end time must also be refused.
        ended_id = "20261216T101600Z_HOST_end001"
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "INSERT INTO runs ("
            "run_id, machine, user_name, environment, selection, parallel_limit, "
            "browser, framework_version, started_at, finished_at, state"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                ended_id,
                "HOST",
                "qa",
                "qa",
                "all",
                1,
                "chromium",
                "0.1.0",
                "2026-12-16T10:16:00.000000Z",
                "2026-12-16T10:16:05.000000Z",
                "running",
            ),
        )
        conn.execute("COMMIT")
    finally:
        conn.close()

    refused_ended = pytester.runpytest("--run-id", ended_id)
    assert refused_ended.ret == pytest.ExitCode.USAGE_ERROR
    assert ended_id in refused_ended.stderr.str()

    conn = connect_database(db_path)
    try:
        ended_row = conn.execute(
            "SELECT state, finished_at FROM runs WHERE run_id = ?", (ended_id,)
        ).fetchone()
        assert ended_row is not None
        assert ended_row["state"] == "running"
        assert ended_row["finished_at"] == "2026-12-16T10:16:05.000000Z"
        ended_count = conn.execute(
            "SELECT COUNT(*) FROM results WHERE run_id = ?", (ended_id,)
        ).fetchone()[0]
        assert ended_count == 0
    finally:
        conn.close()


def test_recorded_runs_update_cases_but_never_mark_any_removed(
    pytester: pytest.Pytester,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    work = _make_project(pytester, tmp_path, monkeypatch)
    sales_file = _write_file(
        pytester.path,
        "workflows/sales/orders/test_sales.py",
        "import pytest\n\n"
        '@pytest.mark.case_id("ORD-1")\n'
        "def test_sales():\n"
        '    """Sales original."""\n'
        "    assert True\n",
    )
    finance_file = _write_file(
        pytester.path,
        "workflows/finance/refunds/test_finance.py",
        "import pytest\n\n"
        '@pytest.mark.case_id("FIN-1")\n'
        "def test_finance():\n"
        '    """Finance case."""\n'
        "    assert True\n",
    )

    first = pytester.runpytest("--record")
    assert first.ret == pytest.ExitCode.OK, first.stdout.str() + first.stderr.str()

    sales_file.write_text(
        "import pytest\n\n"
        '@pytest.mark.case_id("ORD-1")\n'
        "def test_sales():\n"
        '    """Sales updated."""\n'
        "    assert True\n",
        encoding="utf-8",
    )
    partial = pytester.runpytest("--record", "workflows/sales")
    assert partial.ret == pytest.ExitCode.OK, partial.stdout.str() + partial.stderr.str()

    conn = connect_database(database_path(work))
    try:
        rows = {
            str(r["case_id"]): (int(r["removed"]), str(r["case_title"]))
            for r in conn.execute("SELECT case_id, removed, case_title FROM cases").fetchall()
        }
        assert rows == {"ORD-1": (0, "Sales updated."), "FIN-1": (0, "Finance case.")}
    finally:
        conn.close()

    finance_file.unlink()
    whole = pytester.runpytest("--record")
    assert whole.ret == pytest.ExitCode.OK, whole.stdout.str() + whole.stderr.str()

    conn = connect_database(database_path(work))
    try:
        removed_flags = {
            str(r["case_id"]): int(r["removed"])
            for r in conn.execute("SELECT case_id, removed FROM cases").fetchall()
        }
        assert removed_flags == {"ORD-1": 0, "FIN-1": 0}
    finally:
        conn.close()


def test_rejected_selection_leaves_no_seeded_results_and_records_usage_error(
    pytester: pytest.Pytester,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    work = _make_project(pytester, tmp_path, monkeypatch)
    _write_file(
        pytester.path,
        "workflows/sales/orders/test_orders.py",
        "import pytest\n\n"
        '@pytest.mark.case_id("ORD-1")\n'
        "def test_one():\n"
        "    assert True\n\n"
        '@pytest.mark.case_id("ORD-2")\n'
        "def test_two():\n"
        "    assert True\n",
    )
    sel_file = tmp_path / "selection.json"
    sel_file.write_text(
        json.dumps([{"case_id": "ORD-999", "variant_id": ""}]),
        encoding="utf-8",
    )

    result = pytester.runpytest("--record", f"--selection={sel_file}")
    assert result.ret == pytest.ExitCode.USAGE_ERROR

    conn = connect_database(database_path(work))
    try:
        run = conn.execute("SELECT * FROM runs").fetchone()
        assert run is not None
        assert run["state"] == "error"
        assert "ORD-999" in run["reason"]
        assert conn.execute("SELECT COUNT(*) FROM results").fetchone()[0] == 0
    finally:
        conn.close()


def test_two_workers_seed_results_and_catalogue_once(
    pytester: pytest.Pytester,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    work = _make_project(pytester, tmp_path, monkeypatch)
    log_file = tmp_path / "seed_calls.log"
    _write_file(
        pytester.path,
        "conftest.py",
        "from pathlib import Path\n"
        "from sta_fw.recorder import RunRecorder\n\n"
        f"_LOG = Path({str(log_file)!r})\n"
        'if not getattr(RunRecorder, "_sta_fw_test_wrapped", False):\n'
        "    _orig_seed = RunRecorder.seed_not_run_results\n"
        "    _orig_upsert = RunRecorder.upsert_catalogue\n"
        "    def _wrapped_seed(self, entries):\n"
        '        with _LOG.open("a", encoding="utf-8") as fh:\n'
        '            fh.write(f"seed:{self._worker_id}\\n")\n'
        "        return _orig_seed(self, entries)\n"
        "    def _wrapped_upsert(self, entries, *, mark_missing_removed=True):\n"
        '        with _LOG.open("a", encoding="utf-8") as fh:\n'
        '            fh.write(f"upsert:{self._worker_id}\\n")\n'
        "        return _orig_upsert(self, entries, mark_missing_removed=mark_missing_removed)\n"
        "    RunRecorder.seed_not_run_results = _wrapped_seed\n"
        "    RunRecorder.upsert_catalogue = _wrapped_upsert\n"
        "    RunRecorder._sta_fw_test_wrapped = True\n",
    )
    _write_file(
        pytester.path,
        "workflows/sales/orders/test_parallel.py",
        "import pytest\n\n"
        '@pytest.mark.case_id("PAR-1")\n'
        "def test_one():\n    assert True\n\n"
        '@pytest.mark.case_id("PAR-2")\n'
        "def test_two():\n    assert True\n\n"
        '@pytest.mark.case_id("PAR-3")\n'
        "def test_three():\n    assert True\n\n"
        '@pytest.mark.case_id("PAR-4")\n'
        "def test_four():\n    assert True\n",
    )

    result = pytester.runpytest_subprocess(
        "-n", "2", "--record", timeout=_SUBPROCESS_TIMEOUT_SECONDS
    )
    assert result.ret == pytest.ExitCode.OK, result.stdout.str() + result.stderr.str()

    logged = log_file.read_text(encoding="utf-8").splitlines()
    assert logged.count("seed:gw0") == 1
    assert [line for line in logged if line.startswith("seed:")] == ["seed:gw0"]
    assert [line for line in logged if line.startswith("upsert:")] == ["upsert:gw0"]

    conn = connect_database(database_path(work))
    try:
        run = conn.execute("SELECT state, passed_count, total_count FROM runs").fetchone()
        assert run is not None
        assert (run["state"], run["passed_count"], run["total_count"]) == ("passed", 4, 4)
    finally:
        conn.close()


def test_run_end_reasons_for_collection_error_and_pytest_exit(
    pytester: pytest.Pytester,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    work = _make_project(pytester, tmp_path, monkeypatch)
    broken = _write_file(
        pytester.path,
        "workflows/sales/orders/test_broken.py",
        "def syntax_error(:\n    pass\n",
    )

    coll_run = pytester.runpytest("--record")
    assert coll_run.ret == pytest.ExitCode.INTERRUPTED

    broken.unlink()
    _write_file(
        pytester.path,
        "workflows/sales/orders/test_exits.py",
        "import pytest\n\n"
        '@pytest.mark.case_id("EX-1")\n'
        "def test_exit_with_code():\n"
        '    pytest.exit("early stop", returncode=7)\n\n'
        '@pytest.mark.case_id("EX-2")\n'
        "def test_exit_default_code():\n"
        '    pytest.exit("default exit")\n',
    )

    exit7_run = pytester.runpytest("--record", "-k", "test_exit_with_code")
    assert exit7_run.ret == 7

    exit2_run = pytester.runpytest("--record", "-k", "test_exit_default_code")
    assert exit2_run.ret == pytest.ExitCode.INTERRUPTED

    conn = connect_database(database_path(work))
    try:
        runs = conn.execute("SELECT state, reason FROM runs ORDER BY started_at").fetchall()
        assert len(runs) == 3

        assert runs[0]["state"] == "error"
        assert runs[0]["reason"] == "Collection failed"

        assert runs[1]["state"] == "error"
        assert runs[1]["reason"] is not None
        assert "7" in str(runs[1]["reason"])
        assert "early stop" in str(runs[1]["reason"])

        assert runs[2]["state"] == "error"
        assert runs[2]["reason"] is not None
        assert "2" in str(runs[2]["reason"])
        assert "default exit" in str(runs[2]["reason"])
    finally:
        conn.close()


def test_failed_run_end_write_writes_single_line_without_traceback(
    pytester: pytest.Pytester,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    work = _make_project(pytester, tmp_path, monkeypatch)
    _write_file(
        pytester.path,
        "conftest.py",
        "import pytest\n"
        "from sta_fw.database import connect_database\n"
        "from sta_fw.recorder_plugin import RECORDER_KEY\n\n"
        "@pytest.hookimpl(wrapper=True, tryfirst=True)\n"
        "def pytest_sessionfinish(session):\n"
        "    recorder = session.config.stash.get(RECORDER_KEY, None)\n"
        "    locker = None\n"
        "    if recorder is not None:\n"
        "        recorder._busy_timeout_ms = 20\n"
        "        locker = connect_database(recorder.db_path)\n"
        '        locker.execute("BEGIN IMMEDIATE")\n'
        "    try:\n"
        "        return (yield)\n"
        "    finally:\n"
        "        if locker is not None:\n"
        "            if locker.in_transaction:\n"
        '                locker.execute("ROLLBACK")\n'
        "            locker.close()\n",
    )
    _write_file(
        pytester.path,
        "workflows/sales/orders/test_ok.py",
        'import pytest\n\n@pytest.mark.case_id("ORD-1")\ndef test_ok():\n    assert True\n',
    )

    result = pytester.runpytest("--record")
    combined = result.stdout.str() + result.stderr.str()
    assert result.ret == pytest.ExitCode.OK, combined
    assert "Traceback" not in combined
    warning_lines = [
        line for line in combined.splitlines() if "could not record the end of run" in line
    ]
    assert len(warning_lines) == 1
    assert str(work) not in warning_lines[0]


def test_four_processes_writing_steps_concurrently_lose_none(tmp_path: Path) -> None:
    db_path = database_path(tmp_path)
    ensure_database(db_path)
    run_id = "20261216T101500Z_HOST_conc01"
    files_dir = run_files_dir(tmp_path, run_id)
    controller = RunRecorder(db_path, run_id, files_dir, Masker([]))
    controller.create_run(
        RunMetadata(
            run_id=run_id,
            machine="HOST",
            user_name="qa",
            environment="qa",
            selection="all",
            parallel_limit=4,
            git_commit=None,
            git_dirty=None,
            browser="chromium",
            framework_version="0.1.0",
        )
    )
    entries = [
        CatalogueEntry(
            case_id=f"CON-{idx + 1}",
            variant_id="",
            node_id=f"workflows/sales/orders/test_c.py::test_c{idx + 1}",
            area="sales",
            workflow="orders",
            area_title="Sales",
            workflow_title="Orders",
            scenario_title="C",
            case_title=f"Case {idx + 1}",
            tags=[],
            refs=[],
            serial_key=None,
            serial_order=None,
            apps=[],
            file="workflows/sales/orders/test_c.py",
            line=idx + 1,
        )
        for idx in range(4)
    ]
    controller.seed_not_run_results(entries)

    steps_per_worker = 20
    ctx = multiprocessing.get_context("spawn")
    barrier = ctx.Barrier(4)
    procs = [
        ctx.Process(
            target=_concurrent_step_writer,
            args=(str(db_path), run_id, str(files_dir), idx, steps_per_worker, barrier),
        )
        for idx in range(4)
    ]
    for proc in procs:
        proc.start()
    for proc in procs:
        proc.join(timeout=30.0)
        assert proc.exitcode == 0

    controller.merge_fallbacks()

    conn = connect_database(db_path)
    try:
        rows = conn.execute(
            "SELECT case_id, step_order, status FROM steps WHERE run_id = ?",
            (run_id,),
        ).fetchall()
        assert len(rows) == 4 * steps_per_worker
        assert all(r["status"] == "passed" for r in rows)
    finally:
        conn.close()
    assert not list(files_dir.glob("fallback_*.jsonl"))


def test_worker_killed_mid_case_leaves_result_stopped_with_steps_so_far(
    pytester: pytest.Pytester,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    work = _make_project(pytester, tmp_path, monkeypatch)
    _write_file(
        pytester.path,
        "workflows/sales/orders/test_kill.py",
        "from datetime import UTC, datetime\n"
        "import os\n"
        "import pytest\n"
        "from sta_fw.records import StepRecord\n\n"
        '@pytest.mark.case_id("KILL-1")\n'
        "def test_killed_mid_step(request):\n"
        '    assert hasattr(request.config, "workerinput")\n'
        "    s1 = StepRecord(order=1, title='Completed step', start=datetime.now(UTC))\n"
        "    request.node.config.hook.sta_fw_step_started(item=request.node, step=s1)\n"
        "    s1.end = datetime.now(UTC)\n"
        "    s1.status = 'passed'\n"
        "    request.node.config.hook.sta_fw_step_finished(item=request.node, step=s1)\n"
        "    s2 = StepRecord(order=2, title='Interrupted step', start=datetime.now(UTC))\n"
        "    request.node.config.hook.sta_fw_step_started(item=request.node, step=s2)\n"
        "    os._exit(1)\n\n"
        '@pytest.mark.case_id("KILL-2")\n'
        "def test_survivor():\n"
        "    assert True\n",
    )

    result = pytester.runpytest_subprocess(
        "-n", "2", "--record", timeout=_SUBPROCESS_TIMEOUT_SECONDS
    )
    assert result.ret != pytest.ExitCode.OK

    conn: sqlite3.Connection = connect_database(database_path(work))
    try:
        run = conn.execute("SELECT * FROM runs").fetchone()
        assert run is not None
        assert run["state"] != "running"
        assert run["finished_at"] is not None
        run_id = str(run["run_id"])

        results = {
            str(r["case_id"]): r
            for r in conn.execute("SELECT * FROM results WHERE run_id = ?", (run_id,)).fetchall()
        }
        assert results["KILL-1"]["status"] == "stopped"
        assert results["KILL-1"]["started_at"] is not None
        assert results["KILL-1"]["finished_at"] is not None
        assert results["KILL-2"]["status"] == "passed"

        steps = [
            (int(r["step_order"]), str(r["title"]), str(r["status"]))
            for r in conn.execute(
                "SELECT step_order, title, status FROM steps "
                "WHERE run_id = ? AND case_id = 'KILL-1' ORDER BY step_order",
                (run_id,),
            ).fetchall()
        ]
        assert steps == [
            (1, "Completed step", "passed"),
            (2, "Interrupted step", "running"),
        ]
    finally:
        conn.close()


def test_expected_failure_and_strict_unexpected_pass_are_recorded_from_final_reports(
    pytester: pytest.Pytester,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    work = _make_project(pytester, tmp_path, monkeypatch)
    _write_file(
        pytester.path,
        "workflows/sales/orders/test_orders.py",
        "import pytest\n\n"
        '@pytest.mark.case_id("ORD-1")\n'
        '@pytest.mark.xfail(reason="known bug")\n'
        "def test_expected_failure():\n"
        "    assert False\n\n"
        '@pytest.mark.case_id("ORD-2")\n'
        '@pytest.mark.xfail(reason="fixed now", strict=True)\n'
        "def test_strict_unexpected_pass():\n"
        "    assert True\n\n"
        '@pytest.mark.case_id("ORD-3")\n'
        "def test_passes():\n"
        "    assert True\n",
    )

    result = pytester.runpytest_subprocess("--record", timeout=_SUBPROCESS_TIMEOUT_SECONDS)

    assert result.ret == pytest.ExitCode.TESTS_FAILED
    conn = connect_database(database_path(work))
    try:
        run = conn.execute("SELECT state FROM runs").fetchone()
        statuses = {
            str(row["case_id"]): (str(row["status"]), row["failure_phase"])
            for row in conn.execute("SELECT case_id, status, failure_phase FROM results")
        }
    finally:
        conn.close()
    assert run["state"] == "failed"
    assert statuses == {
        "ORD-1": ("skipped", None),
        "ORD-2": ("failed", "case"),
        "ORD-3": ("passed", None),
    }


def _user_version(db_path: Path) -> int:
    conn = connect_database(db_path)
    try:
        return int(conn.execute("PRAGMA user_version").fetchone()[0])
    finally:
        conn.close()


def test_refused_run_id_never_upgrades_the_database(
    pytester: pytest.Pytester,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    work = _make_project(pytester, tmp_path, monkeypatch)
    _write_file(
        pytester.path,
        "workflows/sales/orders/test_orders.py",
        'import pytest\n\n@pytest.mark.case_id("ORD-1")\ndef test_plain():\n    assert True\n',
    )
    db_path = database_path(work)
    ensure_database(db_path, migrations=load_migrations()[:4])
    finished_id = "20261216T101500Z_HOST_done01"
    conn = connect_database(db_path)
    try:
        conn.execute(
            "INSERT INTO runs ("
            "run_id, machine, user_name, environment, selection, parallel_limit, "
            "browser, framework_version, started_at, finished_at, state"
            ") VALUES (?, 'HOST', 'qa', 'qa', 'all', 1, 'chromium', '0.1.0', "
            "'2026-12-16T10:15:00.000000Z', '2026-12-16T10:15:05.000000Z', 'passed')",
            (finished_id,),
        )
    finally:
        conn.close()

    for run_id in ("20261216T101600Z_HOST_miss01", finished_id):
        refused = pytester.runpytest("--run-id", run_id)
        assert refused.ret == pytest.ExitCode.USAGE_ERROR
        assert run_id in refused.stderr.str()
        assert _user_version(db_path) == 4


def test_record_refuses_a_database_owned_by_another_project_name(
    pytester: pytest.Pytester,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    work = _make_project(pytester, tmp_path, monkeypatch)
    _write_file(
        pytester.path,
        "workflows/sales/orders/test_orders.py",
        'import pytest\n\n@pytest.mark.case_id("ORD-1")\ndef test_plain():\n    assert True\n',
    )
    db_path = database_path(work)
    ensure_database(db_path, project_name="demo")
    before = hashlib.sha256(db_path.read_bytes()).hexdigest()

    refused = pytester.runpytest("--record")

    assert refused.ret == pytest.ExitCode.USAGE_ERROR
    assert (
        "The work folder's database belongs to project 'demo', not 'Demo'; rename the "
        "project, or set work_folder and output_folder for one of them"
    ) in refused.stderr.str()
    assert hashlib.sha256(db_path.read_bytes()).hexdigest() == before
    assert not (work / "runs").exists()
    assert database_owner(db_path) == "demo"


def test_record_claims_a_database_from_before_project_names(
    pytester: pytest.Pytester,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    work = _make_project(pytester, tmp_path, monkeypatch)
    _write_file(
        pytester.path,
        "workflows/sales/orders/test_orders.py",
        'import pytest\n\n@pytest.mark.case_id("ORD-1")\ndef test_plain():\n    assert True\n',
    )
    db_path = database_path(work)
    ensure_database(db_path, migrations=load_migrations()[:4])

    first = pytester.runpytest("--record")
    second = pytester.runpytest("--record")

    assert first.ret == pytest.ExitCode.OK, first.stdout.str() + first.stderr.str()
    assert second.ret == pytest.ExitCode.OK, second.stdout.str() + second.stderr.str()
    assert database_owner(db_path) == "Demo"
    assert _user_version(db_path) == 6


def test_run_locks_are_released_when_another_plugins_unconfigure_fails(
    pytester: pytest.Pytester,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    work = _make_project(pytester, tmp_path, monkeypatch)
    _write_file(
        pytester.path,
        "workflows/sales/orders/test_orders.py",
        'import pytest\n\n@pytest.mark.case_id("ORD-1")\ndef test_plain():\n    assert True\n',
    )
    pytester.makeconftest(
        "import pytest\n\n"
        "@pytest.hookimpl(tryfirst=True)\n"
        "def pytest_unconfigure(config):\n"
        "    raise RuntimeError('unconfigure failed')\n"
    )

    result = pytester.runpytest_inprocess("--record")

    assert "RuntimeError: unconfigure failed" in result.stderr.str()

    assert run_lock_is_free(work)
    assert run_lock_is_free(work, filename=RESERVATION_FILENAME)


def test_a_recording_failure_never_changes_a_cases_outcome(
    pytester: pytest.Pytester,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    work = _make_project(pytester, tmp_path, monkeypatch)
    monkeypatch.setenv("SHOP_TOKEN", "unused-token-value")
    # The child process breaks every write after the run starts, as a full disk would.
    _write_file(
        pytester.path,
        "conftest.py",
        "import sqlite3\n"
        "from sta_fw.recorder import RunRecorder\n\n"
        "def _broken(self, conn, event):\n"
        "    raise sqlite3.DatabaseError('disk I/O error')\n\n"
        "def _no_fallback(self, event):\n"
        "    raise OSError(28, 'No space left on device')\n\n"
        "RunRecorder._apply_event = _broken\n"
        "RunRecorder._append_fallback = _no_fallback\n",
    )
    _write_file(
        pytester.path,
        "workflows/sales/orders/test_orders.py",
        "import pytest\n"
        "from sta_fw import step\n\n"
        '@pytest.mark.case_id("ORD-1")\n'
        "def test_passing_step():\n"
        '    with step("Open the order"):\n'
        "        pass\n\n"
        '@pytest.mark.case_id("ORD-2")\n'
        "def test_failing_step():\n"
        '    with step("Check the total"):\n'
        "        assert 1 == 2\n",
    )

    result = pytester.runpytest_subprocess("--record", "-rA", timeout=_SUBPROCESS_TIMEOUT_SECONDS)

    output = result.stdout.str() + result.stderr.str()
    assert result.ret == pytest.ExitCode.TESTS_FAILED, output
    result.assert_outcomes(passed=1, failed=1)
    assert "INTERNALERROR" not in output
    assert "Recording the step failed (OSError)" in output
    assert "Recording step 1 of workflows/sales/orders/test_orders.py::test_passing_step" in output
    assert database_path(work).is_file()


def test_folders_reached_through_a_linked_parent_record_back_up_publish_and_clean_up(
    pytester: pytest.Pytester,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # As macOS /tmp -> /private/tmp or a linked /home: a link above the framework's folders.
    _make_project(pytester, tmp_path, monkeypatch)
    (real := tmp_path / "real").mkdir()
    linked = tmp_path / "linked"
    try:
        linked.symlink_to(real, target_is_directory=True)
    except OSError:
        pytest.skip("creating a symbolic link needs a privilege this account lacks")
    monkeypatch.setenv("STA_FW_WORK_FOLDER", str(linked / "work"))
    monkeypatch.setenv("STA_FW_OUTPUT_FOLDER", str(linked / "output"))
    monkeypatch.setenv("SHOP_TOKEN", "unused-token-value")
    (pytester.path / "automation.yaml").write_text(
        _AUTOMATION_YAML + "allure_report: false\n", encoding="utf-8"
    )
    _write_file(
        pytester.path,
        "workflows/sales/orders/test_orders.py",
        'import pytest\n\n@pytest.mark.case_id("ORD-1")\ndef test_passes():\n    assert True\n',
    )

    result = pytester.runpytest_subprocess("--record", timeout=_SUBPROCESS_TIMEOUT_SECONDS)

    output = result.stdout.str() + result.stderr.str()
    assert result.ret == pytest.ExitCode.OK, output
    assert "sta-fw:" not in output
    project = load_project(pytester.path)
    folders = resolve_folders(project)
    assert folders.work == real / "work"
    assert folders.output == real / "output" / "Demo"
    with closing(connect_readonly(database_path(folders.work))) as conn:
        (run_id,) = conn.execute("SELECT run_id FROM runs").fetchone()
        assert conn.execute("SELECT publish_state FROM runs").fetchone()[0] == "published"
    assert [path.name for path in (folders.output / "backups").iterdir()] == [
        backup_name(current_os_user(), current_machine())
    ]
    assert (run_files_dir(folders.output, run_id) / "COMPLETE").is_file()

    plan = plan_cleanup(
        project, folders, before=datetime.now(UTC) + timedelta(days=1), scope="local"
    )
    assert [run.folder for run in plan.runs] == [run_files_dir(folders.work, run_id)]
    assert apply_cleanup(plan) == (run_files_dir(folders.work, run_id),)
    assert not run_files_dir(folders.work, run_id).exists()


def test_a_link_inside_the_work_folder_is_still_refused(
    pytester: pytest.Pytester,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    work = _make_project(pytester, tmp_path, monkeypatch)
    monkeypatch.setenv("SHOP_TOKEN", "unused-token-value")
    (elsewhere := tmp_path / "elsewhere").mkdir()
    work.mkdir()
    try:
        (work / "run.lock").symlink_to(elsewhere / "planted.lock")
    except OSError:
        pytest.skip("creating a symbolic link needs a privilege this account lacks")
    _write_file(
        pytester.path,
        "workflows/sales/orders/test_orders.py",
        'import pytest\n\n@pytest.mark.case_id("ORD-1")\ndef test_passes():\n    assert True\n',
    )

    result = pytester.runpytest_subprocess("--record", timeout=_SUBPROCESS_TIMEOUT_SECONDS)

    output = result.stdout.str() + result.stderr.str()
    assert result.ret == pytest.ExitCode.USAGE_ERROR, output
    assert "The run lock cannot be taken: Expected a regular file without links" in output
    assert list(elsewhere.iterdir()) == []
    assert not database_path(work).exists()
