from __future__ import annotations

import os
import platform
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest

from sta_fw.backup import BACKUPS_DIRNAME, write_backup
from sta_fw.backup_files import backup_name
from sta_fw.config import load_project
from sta_fw.database import (
    connect_database,
    connect_readonly,
    database_path,
    ensure_database,
    sidecar_paths,
    write_transaction,
)
from sta_fw.folders import Folders, safe_folder_name
from sta_fw.masking import Masker
from sta_fw.publish import STAGED_DIRNAME, publish_run
from sta_fw.recorder import RunRecorder
from sta_fw.runs import current_machine, current_os_user, make_run_id, run_files_dir
from tests.unit.test_recorder import _metadata

pytestmark = pytest.mark.integration

_SUBPROCESS_TIMEOUT_SECONDS = 120

_AUTOMATION_YAML = (
    "name: Demo\n"
    "default_environment: qa\n"
    "allure_report: false\n"
    "tags:\n"
    "  smoke: Quick check\n"
    "references:\n"
    "  jira: Jira ticket\n"
)


def _write_file(root: Path, rel_path: str, content: str) -> Path:
    target = root / rel_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    return target


def _make_project(
    pytester: pytest.Pytester,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[Path, Path]:
    output_root = tmp_path / "output"
    work = tmp_path / "work"
    monkeypatch.setenv("STA_FW_OUTPUT_FOLDER", str(output_root))
    monkeypatch.setenv("STA_FW_WORK_FOLDER", str(work))

    pytester.makeini("[pytest]\n")
    (pytester.path / "automation.yaml").write_text(_AUTOMATION_YAML, encoding="utf-8")
    _write_file(
        pytester.path,
        "apps/shop/actions.py",
        "from sta_fw import App\n\nclass Shop(App):\n    pass\n",
    )
    _write_file(
        pytester.path,
        "environments/qa.yaml",
        "production: false\napps:\n  shop:\n    api_url: https://qa.shop.example.com/api\n",
    )
    return output_root, work


def _inspect_backup(backup_file: Path, scratch_copy: Path) -> tuple[str, list[str], list[str]]:
    scratch_copy.write_bytes(backup_file.read_bytes())
    conn = connect_readonly(scratch_copy)
    try:
        journal_row = conn.execute("PRAGMA journal_mode").fetchone()
        journal = str(journal_row[0]).lower() if journal_row is not None else ""
        integrity = [str(row[0]).lower() for row in conn.execute("PRAGMA integrity_check")]
        run_ids = [
            str(row["run_id"])
            for row in conn.execute("SELECT run_id FROM runs ORDER BY run_id").fetchall()
        ]
        return journal, integrity, run_ids
    finally:
        conn.close()


def _insert_run(db_path: Path, run_id: str) -> None:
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
                    "HOST",
                    "alice",
                    "qa",
                    "all",
                    1,
                    "chromium",
                    "0.1.0",
                    "2026-12-16T10:15:00.000000Z",
                    "passed",
                ),
            )
    finally:
        conn.close()


def _steps_by_case(db_copy: Path) -> dict[str, list[int]]:
    conn = connect_readonly(db_copy)
    try:
        steps: dict[str, list[int]] = {}
        for row in conn.execute(
            "SELECT case_id, step_order FROM steps ORDER BY case_id, step_order"
        ):
            steps.setdefault(str(row["case_id"]), []).append(int(row["step_order"]))
        return steps
    finally:
        conn.close()


def _address_in_use(log_text: str) -> bool:
    lowered = log_text.lower()
    return "address already in use" in lowered or "10048" in lowered


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def test_record_run_writes_backup_containing_run(
    pytester: pytest.Pytester,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    output_root, work = _make_project(pytester, tmp_path, monkeypatch)
    calls = tmp_path / "publish-calls"
    _write_file(
        pytester.path,
        "conftest.py",
        "from pathlib import Path\n"
        "from sta_fw import publish\n\n"
        "_publish = publish.publish_run\n\n"
        "def tracked_publish(project, folders, run_id, *, masker):\n"
        "    assert masker is not None\n"
        f"    with Path({str(calls)!r}).open('a') as stream:\n"
        "        stream.write(run_id + '\\n')\n"
        "    return _publish(project, folders, run_id, masker=masker)\n\n"
        "publish.publish_run = tracked_publish\n",
    )
    _write_file(
        pytester.path,
        "workflows/sales/orders/test_orders.py",
        'import pytest\n\n@pytest.mark.case_id("ORD-1")\ndef test_passes():\n    assert True\n',
    )

    result = pytester.runpytest_subprocess(
        "--record", "-n", "2", timeout=_SUBPROCESS_TIMEOUT_SECONDS
    )
    combined = result.stdout.str() + result.stderr.str()
    assert result.ret == pytest.ExitCode.OK, combined

    backups_dir = output_root / "Demo" / BACKUPS_DIRNAME
    expected_name = backup_name(current_os_user(), current_machine())
    backup_file = backups_dir / expected_name
    assert backup_file.is_file()
    assert sorted(p.name for p in backups_dir.iterdir()) == [expected_name]
    assert not list(work.glob("backup-*.tmp*"))

    snapshot = tmp_path / "check.sqlite"
    journal, integrity, run_ids = _inspect_backup(backup_file, snapshot)
    assert journal == "delete"
    assert integrity == ["ok"]
    assert len(run_ids) == 1
    assert calls.read_text().splitlines() == run_ids
    assert (run_files_dir(output_root / "Demo", run_ids[0]) / "COMPLETE").is_file()
    backup_conn = connect_readonly(snapshot)
    try:
        assert backup_conn.execute("SELECT publish_state FROM runs").fetchone()[0] == "published"
    finally:
        backup_conn.close()

    local_conn = connect_readonly(database_path(work))
    try:
        local_ids = [
            str(row["run_id"]) for row in local_conn.execute("SELECT run_id FROM runs").fetchall()
        ]
        notes = [row[0] for row in local_conn.execute("SELECT backup_note FROM runs")]
    finally:
        local_conn.close()
    assert run_ids == local_ids
    assert notes == [None]
    assert "sta-fw: Backup" not in combined


def test_unwritable_output_folder_prints_backup_failed_without_changing_exit_code(
    pytester: pytest.Pytester,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    output_root, work = _make_project(pytester, tmp_path, monkeypatch)
    output_root.mkdir(parents=True, exist_ok=True)
    # A file where the project's output folder belongs blocks backup creation on every OS and user.
    (output_root / "Demo").write_text("blocker", encoding="utf-8")
    # An existing history needs no restore, which that file would refuse.
    ensure_database(database_path(work), project_name="Demo")

    _write_file(
        pytester.path,
        "workflows/sales/orders/test_orders.py",
        "import pytest\n\n"
        '@pytest.mark.case_id("ORD-1")\n'
        "def test_passes():\n"
        "    assert True\n\n"
        '@pytest.mark.case_id("ORD-2")\n'
        "def test_fails():\n"
        "    assert False\n",
    )

    passing = pytester.runpytest_subprocess(
        "--record", "-k", "test_passes", timeout=_SUBPROCESS_TIMEOUT_SECONDS
    )
    passing_out = passing.stdout.str() + passing.stderr.str()
    assert passing.ret == pytest.ExitCode.OK, passing_out
    assert "Traceback" not in passing_out
    passing_lines = [line for line in passing_out.splitlines() if "sta-fw: Backup " in line]
    assert len(passing_lines) == 1
    assert str(tmp_path) not in passing_lines[0]

    failing = pytester.runpytest_subprocess(
        "--record", "-k", "test_fails", timeout=_SUBPROCESS_TIMEOUT_SECONDS
    )
    failing_out = failing.stdout.str() + failing.stderr.str()
    assert failing.ret == pytest.ExitCode.TESTS_FAILED, failing_out
    assert "Traceback" not in failing_out
    failing_lines = [line for line in failing_out.splitlines() if "sta-fw: Backup " in line]
    assert len(failing_lines) == 1
    assert str(tmp_path) not in failing_lines[0]


def test_direct_record_restores_the_backup_before_it_creates_a_database(
    pytester: pytest.Pytester,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    output_root, work = _make_project(pytester, tmp_path, monkeypatch)
    _write_file(
        pytester.path,
        "workflows/sales/orders/test_orders.py",
        'import pytest\n\n@pytest.mark.case_id("ORD-1")\ndef test_passes():\n    assert True\n',
    )
    first = pytester.runpytest_subprocess("--record", timeout=_SUBPROCESS_TIMEOUT_SECONDS)
    assert first.ret == pytest.ExitCode.OK, first.stdout.str() + first.stderr.str()
    db_path = database_path(work)
    with closing(connect_readonly(db_path)) as conn:
        first_run = conn.execute("SELECT run_id FROM runs").fetchone()[0]
    for path in (db_path, *sidecar_paths(db_path)):
        path.unlink(missing_ok=True)

    second = pytester.runpytest_subprocess("--record", timeout=_SUBPROCESS_TIMEOUT_SECONDS)

    assert second.ret == pytest.ExitCode.OK, second.stdout.str() + second.stderr.str()
    with closing(connect_readonly(db_path)) as conn:
        run_ids = {row[0] for row in conn.execute("SELECT run_id FROM runs")}
    assert first_run in run_ids
    assert len(run_ids) == 2
    assert (output_root / "Demo" / BACKUPS_DIRNAME).is_dir()


def test_direct_record_refuses_and_writes_nothing_when_the_restore_fails(
    pytester: pytest.Pytester,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    output_root, work = _make_project(pytester, tmp_path, monkeypatch)
    output_root.mkdir(parents=True)
    # Backups cannot be listed under a file, so whether one exists is unknown.
    (output_root / "Demo").write_text("blocker", encoding="utf-8")
    _write_file(
        pytester.path,
        "workflows/sales/orders/test_orders.py",
        'import pytest\n\n@pytest.mark.case_id("ORD-1")\ndef test_passes():\n    assert True\n',
    )

    result = pytester.runpytest_subprocess("--record", timeout=_SUBPROCESS_TIMEOUT_SECONDS)

    output = result.stdout.str() + result.stderr.str()
    assert result.ret == pytest.ExitCode.USAGE_ERROR, output
    assert "Database restore failed: " in output
    assert not database_path(work).exists()
    assert (output_root / "Demo").read_text(encoding="utf-8") == "blocker"


@pytest.mark.parametrize(
    ("module", "attribute"),
    [("sta_fw.backup", "folder_problems"), ("sta_fw.backup", "write_backup")],
    ids=["folder-check", "backup"],
)
def test_unexpected_backup_error_prints_one_fixed_line_without_changing_exit_code(
    pytester: pytest.Pytester,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    module: str,
    attribute: str,
) -> None:
    _make_project(pytester, tmp_path, monkeypatch)
    secret_dir = tmp_path / "private-place"
    _write_file(
        pytester.path,
        "conftest.py",
        "import importlib\n"
        "import pytest\n\n"
        "@pytest.hookimpl(tryfirst=True)\n"
        "def pytest_sessionfinish(session):\n"
        "    def _boom(*args, **kwargs):\n"
        f"        raise RuntimeError({str(secret_dir)!r})\n"
        f"    setattr(importlib.import_module({module!r}), {attribute!r}, _boom)\n",
    )
    _write_file(
        pytester.path,
        "workflows/sales/orders/test_orders.py",
        "import pytest\n\n"
        '@pytest.mark.case_id("ORD-1")\n'
        "def test_passes():\n"
        "    assert True\n\n"
        '@pytest.mark.case_id("ORD-2")\n'
        "def test_fails():\n"
        "    assert False\n",
    )

    for selector, expected in (
        ("test_passes", pytest.ExitCode.OK),
        ("test_fails", pytest.ExitCode.TESTS_FAILED),
    ):
        result = pytester.runpytest_subprocess(
            "--record", "-k", selector, timeout=_SUBPROCESS_TIMEOUT_SECONDS
        )
        combined = result.stdout.str() + result.stderr.str()
        assert result.ret == expected, combined
        assert "Traceback" not in combined
        assert "INTERNALERROR" not in combined
        assert str(secret_dir) not in combined
        lines = [line for line in combined.splitlines() if "sta-fw: Backup " in line]
        assert lines == ["sta-fw: Backup failed: Could not write backup to the output folder"]


def _backup_notes(work: Path) -> list[str | None]:
    conn = connect_readonly(database_path(work))
    try:
        return [row[0] for row in conn.execute("SELECT backup_note FROM runs ORDER BY started_at")]
    finally:
        conn.close()


def test_plugin_keeps_a_failed_backups_masked_note_in_the_run_history(
    pytester: pytest.Pytester,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _output_root, work = _make_project(pytester, tmp_path, monkeypatch)
    token = "synthetic-backup-token"
    monkeypatch.setenv("SHOP_TOKEN", token)
    _write_file(
        pytester.path,
        "environments/qa.yaml",
        "production: false\napps:\n  shop:\n    api_url: https://qa.shop.example.com/api\n"
        "    secrets: [SHOP_TOKEN]\n",
    )
    _write_file(
        pytester.path,
        "conftest.py",
        "import os\n"
        "import pytest\n"
        "from sta_fw import backup\n\n"
        "@pytest.hookimpl(tryfirst=True)\n"
        "def pytest_sessionfinish(session):\n"
        "    def _full(*args, **kwargs):\n"
        "        raise backup.BackupError('Disk full near ' + os.environ['SHOP_TOKEN'])\n"
        "    backup.write_backup = _full\n",
    )
    _write_file(
        pytester.path,
        "workflows/sales/orders/test_orders.py",
        'import pytest\n\n@pytest.mark.case_id("ORD-1")\ndef test_passes():\n    assert True\n',
    )

    result = pytester.runpytest_subprocess("--record", timeout=_SUBPROCESS_TIMEOUT_SECONDS)
    combined = result.stdout.str() + result.stderr.str()

    assert result.ret == pytest.ExitCode.OK, combined
    assert token not in combined
    lines = [line for line in combined.splitlines() if "sta-fw: Backup " in line]
    assert lines == ["sta-fw: Backup failed: Disk full near ****"]
    assert _backup_notes(work) == ["Backup failed: Disk full near ****"]


def test_four_concurrent_writers_while_taking_backup_passes_integrity_check(
    tmp_path: Path,
) -> None:
    work = tmp_path / "work"
    backups_dir = tmp_path / "output" / "demo" / BACKUPS_DIRNAME
    db_path = database_path(work)
    ensure_database(db_path)

    run_id = "20261216T101500Z_HOST_conc01"
    _insert_run(db_path, run_id)

    writer_count = 4
    rows_per_writer = 40
    barrier = threading.Barrier(writer_count + 1)
    errors: list[BaseException] = []

    def _writer(worker_idx: int) -> None:
        conn = connect_database(db_path)
        try:
            barrier.wait(timeout=15.0)
            case_id = f"CON-{worker_idx + 1}"
            for step_order in range(1, rows_per_writer + 1):
                with write_transaction(conn):
                    conn.execute(
                        "INSERT INTO steps ("
                        "run_id, case_id, variant_id, step_order, title, started_at, status"
                        ") VALUES (?, ?, '', ?, ?, ?, 'passed')",
                        (
                            run_id,
                            case_id,
                            step_order,
                            f"Worker {worker_idx} step {step_order}",
                            "2026-12-16T10:15:00.000000Z",
                        ),
                    )
        except BaseException as exc:
            errors.append(exc)
        finally:
            conn.close()

    threads = [threading.Thread(target=_writer, args=(idx,)) for idx in range(writer_count)]
    for thread in threads:
        thread.start()

    barrier.wait(timeout=15.0)
    previous_total = 0
    for round_idx in range(5):
        written = write_backup(
            db_path,
            backups_dir,
            work_folder=work,
            user="alice",
            machine="HOST",
        )
        round_copy = tmp_path / f"round_{round_idx}.sqlite"
        journal, integrity, run_ids = _inspect_backup(written, round_copy)
        assert journal == "delete"
        assert integrity == ["ok"]
        assert run_ids == [run_id]
        # Taken while the writers commit: each worker's steps are a gap-free prefix, and no
        # snapshot holds fewer steps than the one before.
        steps = _steps_by_case(round_copy)
        for case_id, orders in steps.items():
            assert orders == list(range(1, len(orders) + 1)), case_id
        total = sum(len(orders) for orders in steps.values())
        assert previous_total <= total <= writer_count * rows_per_writer
        previous_total = total

    for thread in threads:
        thread.join(timeout=30.0)
        assert not thread.is_alive()
    assert errors == []

    final_backup = write_backup(
        db_path,
        backups_dir,
        work_folder=work,
        user="alice",
        machine="HOST",
    )
    final_copy = tmp_path / "final.sqlite"
    final_copy.write_bytes(final_backup.read_bytes())
    conn = connect_readonly(final_copy)
    try:
        integrity = [str(row[0]).lower() for row in conn.execute("PRAGMA integrity_check")]
        assert integrity == ["ok"]
        step_count = int(conn.execute("SELECT COUNT(*) FROM steps").fetchone()[0])
        assert step_count == writer_count * rows_per_writer
    finally:
        conn.close()
    assert not list(work.glob("backup-*.tmp*"))
    assert sorted(p.name for p in backups_dir.iterdir()) == ["alice_HOST.sqlite"]


def test_dashboard_restores_on_start_and_backs_up_on_close(tmp_path: Path) -> None:
    project = tmp_path / "project"
    output_root = tmp_path / "output"
    work = tmp_path / "work"
    # A name no other dashboard on this machine has: its page title proves which one answered.
    title = f"Demo {secrets.token_hex(4)}"
    folder_name = safe_folder_name(title)
    (project / "apps" / "shop").mkdir(parents=True)
    (project / "environments").mkdir(parents=True)
    (project / "automation.yaml").write_text(
        _AUTOMATION_YAML.replace("name: Demo\n", f"name: {title}\n"), encoding="utf-8"
    )
    (project / "environments" / "qa.yaml").write_text(
        "production: false\napps:\n  shop:\n    api_url: https://qa.shop.example.com/api\n",
        encoding="utf-8",
    )

    # Seed a backup in the output folder while the work folder is empty.
    seed_work = tmp_path / "seed_work"
    seed_db = database_path(seed_work)
    ensure_database(seed_db)
    _insert_run(seed_db, "20261216T101500Z_HOST_seed01")
    loaded = load_project(project)
    machine = platform.node() or "unknown"
    other_machine = machine + "-elsewhere"
    now = datetime(2026, 12, 16, 10, 16, tzinfo=UTC)
    pending_id = make_run_id(now, machine)
    foreign_id = make_run_id(now, other_machine)
    blocked = tmp_path / "blocked-output"
    blocked.write_bytes(b"output is unavailable")
    for run_id, owner in ((pending_id, machine), (foreign_id, other_machine)):
        run_dir = run_files_dir(seed_work, run_id)
        pending = RunRecorder(seed_db, run_id, run_dir, Masker([]), clock=lambda: now)
        pending.create_run(replace(_metadata(run_id), machine=owner))
        pending.finish_run(5)
        result = publish_run(loaded, Folders(blocked, blocked / folder_name, seed_work), run_id)
        assert result.state == "not published"
        shutil.copytree(run_dir / STAGED_DIRNAME, run_files_dir(work, run_id) / STAGED_DIRNAME)
    backups_dir = output_root / folder_name / BACKUPS_DIRNAME
    write_backup(
        seed_db,
        backups_dir,
        work_folder=seed_work,
        user=current_os_user(),
        machine=platform.node(),
    )
    published_id = "20261216T101700Z_HOST_team01"
    recorder = RunRecorder(
        seed_db, published_id, run_files_dir(seed_work, published_id), Masker([])
    )
    recorder.create_run(_metadata(published_id))
    recorder.finish_run(5)
    assert (
        publish_run(
            loaded,
            Folders(output_root, output_root / folder_name, seed_work),
            published_id,
        ).state
        == "published"
    )

    env = {k: v for k, v in os.environ.items() if not k.startswith(("PYTEST_", "NICEGUI_"))}
    env["STA_FW_OUTPUT_FOLDER"] = str(output_root)
    env["STA_FW_WORK_FOLDER"] = str(work)
    log_path = tmp_path / "dashboard.log"
    creationflags = 0
    if sys.platform == "win32":
        # Its own group, so Ctrl+Break reaches only the dashboard.
        creationflags = subprocess.CREATE_NEW_PROCESS_GROUP

    with log_path.open("wb") as log_file:

        def _start() -> tuple[subprocess.Popen[bytes], int]:
            port = _free_port()
            proc = subprocess.Popen(  # noqa: S603
                [
                    sys.executable,
                    "-m",
                    "sta_fw.dashboard",
                    "--project",
                    str(project),
                    "--port",
                    str(port),
                    "--no-browser",
                ],
                env=env,
                stdout=log_file,
                stderr=subprocess.STDOUT,
                creationflags=creationflags,
            )
            return proc, port

        def _stop(proc: subprocess.Popen[bytes]) -> None:
            if proc.poll() is not None:
                return
            # Both stop uvicorn gracefully, so the dashboard's shutdown backup runs.
            if sys.platform == "win32":
                os.kill(proc.pid, signal.CTRL_BREAK_EVENT)
            else:
                proc.send_signal(signal.SIGINT)
            try:
                proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)

        proc, port = _start()
        try:
            deadline = time.monotonic() + 30.0
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    details = log_path.read_text(encoding="utf-8", errors="replace")
                    if _address_in_use(details):
                        # Another process took the port between the pick and the bind.
                        proc, port = _start()
                        continue
                    raise AssertionError(
                        f"Dashboard exited early with code {proc.returncode}:\n{details}"
                    )
                try:
                    response = httpx.get(f"http://127.0.0.1:{port}/", timeout=1.0)
                except httpx.TransportError:
                    time.sleep(0.2)
                    continue
                if (
                    response.status_code == 200
                    and f"<title>Setup - {title}</title>" in response.text
                ):
                    break
                # Another server answers on this port; ours cannot bind it.
                _stop(proc)
                proc, port = _start()
            else:
                details = log_path.read_text(encoding="utf-8", errors="replace")
                raise AssertionError(f"Dashboard did not answer within 30s:\n{details}")

            restored_db = database_path(work)
            assert restored_db.is_file()
            expected_states = {
                "20261216T101500Z_HOST_seed01": "not published",
                pending_id: "published",
                foreign_id: "not published",
                published_id: "published",
            }
            while time.monotonic() < deadline:
                conn = connect_readonly(restored_db)
                try:
                    states = dict(conn.execute("SELECT run_id, publish_state FROM runs"))
                finally:
                    conn.close()
                if published_id in states:
                    break
                time.sleep(0.05)
            else:
                pytest.fail("Dashboard did not import the newer published run after restoring")
            assert states == expected_states
            assert (run_files_dir(output_root / folder_name, pending_id) / "COMPLETE").is_file()
            assert not run_files_dir(output_root / folder_name, foreign_id).exists()

            # Add a second run before closing so the shutdown backup can be verified.
            _insert_run(restored_db, "20261216T102000Z_HOST_live02")
        finally:
            _stop(proc)

    assert proc.returncode is not None
    expected = backups_dir / backup_name(current_os_user(), current_machine())
    journal, integrity, after_ids = _inspect_backup(expected, tmp_path / "after_close.sqlite")
    assert journal == "delete"
    assert integrity == ["ok"]
    assert after_ids == sorted(
        [
            "20261216T101500Z_HOST_seed01",
            pending_id,
            foreign_id,
            published_id,
            "20261216T102000Z_HOST_live02",
        ]
    )
    if sys.platform != "win32":
        assert proc.returncode == 130
        assert "Traceback" not in log_path.read_text(encoding="utf-8", errors="replace")
