from __future__ import annotations

import contextlib
import json
import os
import platform
import shutil
import signal
import sys
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import NoReturn

import pytest

from sta_fw import run_claims, runner
from sta_fw.database import connect_database, database_path, ensure_database
from sta_fw.masking import Masker
from sta_fw.recorder import RunMetadata, RunRecorder
from sta_fw.run_request import RunRequest, RunStartError
from sta_fw.runlock import RunLock
from sta_fw.runner import RunningRun, recover_abandoned_runs, start_run
from sta_fw.runs import run_files_dir
from tests.integration.test_processes import (
    _GRANDCHILD_CODE,
    _is_process_alive,
    _wait_for_pid_file,
    _WatchedProcess,
)

pytestmark = pytest.mark.integration

_RUN_TIMEOUT_S = 120.0
_GRABBED_RUN_ID = "20261217T070000Z_OTHER_grab01"

_WAIT_HELPER = (
    "import os\n"
    "import subprocess\n"
    "import sys\n"
    "import threading\n"
    "import time\n"
    "from pathlib import Path\n\n"
    "def _write_atomic(path: Path, text: str) -> None:\n"
    "    tmp = path.with_suffix('.tmp')\n"
    "    tmp.write_text(text, encoding='utf-8')\n"
    "    os.replace(tmp, path)\n\n"
    "def _wait_for(path: Path) -> bool:\n"
    "    deadline = time.monotonic() + 120\n"
    "    while not path.exists() and time.monotonic() < deadline:\n"
    "        threading.Event().wait(0.05)\n"
    "    return path.exists()\n\n"
)


def _write(root: Path, rel_path: str, content: str) -> None:
    target = root / rel_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")


def _make_project(tmp_path: Path, cases: str, *, conftest: str | None = None) -> Path:
    root = tmp_path / "project"
    _write(root, "pytest.ini", "[pytest]\n")
    _write(root, "automation.yaml", "name: Demo\ndefault_environment: qa\nparallel_limit: 1\n")
    _write(root, "environments/qa.yaml", "production: false\napps: {}\n")
    _write(root, "workflows/sales/orders/test_orders.py", cases)
    if conftest is not None:
        _write(root, "conftest.py", conftest)
    return root


@pytest.fixture
def work(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    folder = tmp_path / "work"
    monkeypatch.setenv("STA_FW_WORK_FOLDER", str(folder))
    monkeypatch.setenv("STA_FW_OUTPUT_FOLDER", str(tmp_path / "output"))
    return folder


def _child_environ() -> dict[str, str]:
    # The outer xdist worker's own variables would describe this test session, not the run; a
    # PYTHONDONTWRITEBYTECODE from the shell would hide whether the run turns bytecode off itself.
    return {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("PYTEST_") and key != "PYTHONDONTWRITEBYTECODE"
    }


@contextlib.contextmanager
def _started(request: RunRequest) -> Iterator[RunningRun]:
    run = start_run(request, environ=_child_environ())
    try:
        yield run
    finally:
        run.stop()


def _request(root: Path, *pairs: str, parallel_limit: int | None = None) -> RunRequest:
    return RunRequest(
        project_root=root,
        environment="qa",
        selection=tuple((case_id, "") for case_id in pairs),
        label=f"{len(pairs)} cases",
        parallel_limit=parallel_limit,
    )


def _wait_for_file(path: Path, run: RunningRun) -> None:
    deadline = time.monotonic() + _RUN_TIMEOUT_S
    while not path.exists():
        if not run.poll():
            raise AssertionError(f"Run ended before {path.name} appeared:\n{run.output_tail()}")
        if time.monotonic() >= deadline:
            raise TimeoutError(f"Timed out waiting for {path.name}")
        time.sleep(0.05)


def _run_row(work: Path, run_id: str) -> dict[str, object]:
    return _run_row_in(database_path(work), run_id)


def _run_row_in(db_path: Path, run_id: str) -> dict[str, object]:
    conn = connect_database(db_path)
    try:
        row = conn.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
    finally:
        conn.close()
    assert row is not None
    return dict(row)


def _results(work: Path, run_id: str) -> dict[str, str]:
    conn = connect_database(database_path(work))
    try:
        rows = conn.execute(
            "SELECT case_id, status FROM results WHERE run_id = ?", (run_id,)
        ).fetchall()
    finally:
        conn.close()
    return {str(row["case_id"]): str(row["status"]) for row in rows}


def _run_count(work: Path) -> int:
    conn = connect_database(database_path(work))
    try:
        return int(conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0])
    finally:
        conn.close()


def _seed_running_run(work: Path, run_id: str) -> None:
    db_path = database_path(work)
    ensure_database(db_path)
    RunRecorder(db_path, run_id, run_files_dir(work, run_id), Masker([])).create_run(
        RunMetadata(
            run_id=run_id,
            machine="host",
            user_name="tester",
            environment="qa",
            selection="1 case",
            parallel_limit=1,
            git_commit=None,
            git_dirty=None,
            browser="chromium",
            framework_version="0",
        )
    )


def test_run_of_passing_and_failing_cases_ends_failed_with_results_and_backup(
    tmp_path: Path, work: Path
) -> None:
    root = _make_project(
        tmp_path,
        "import pytest\n\n"
        '@pytest.mark.case_id("ORD-1")\n'
        "def test_one():\n    assert True\n\n"
        '@pytest.mark.case_id("ORD-2")\n'
        "def test_two():\n    assert True\n\n"
        '@pytest.mark.case_id("ORD-3")\n'
        "def test_three():\n    assert 1 == 2\n\n"
        '@pytest.mark.case_id("ORD-4")\n'
        "def test_not_selected():\n    assert True\n",
    )

    with _started(_request(root, "ORD-1", "ORD-2", "ORD-3")) as run:
        state = run.wait(timeout=_RUN_TIMEOUT_S)

    assert state == "failed", run.output_tail()
    assert run.wait() == "failed"
    assert run.stop() == "failed"
    assert not run.poll()
    row = _run_row(work, run.run_id)
    assert row["state"] == "failed"
    assert row["selection"] == "3 cases"
    assert row["parallel_limit"] == 1
    assert _results(work, run.run_id) == {"ORD-1": "passed", "ORD-2": "passed", "ORD-3": "failed"}
    assert run.backup_note is None
    assert list((tmp_path / "output").rglob("backups/*.sqlite"))
    assert "1 failed, 2 passed" in run.output_tail()
    # Nothing the run writes lands in the project.
    assert not list(root.rglob("__pycache__"))
    assert not list(root.rglob(".pytest_cache"))


def test_run_with_parallel_limit_uses_xdist_and_records_every_case(
    tmp_path: Path, work: Path
) -> None:
    root = _make_project(
        tmp_path,
        "import pytest\n\n"
        '@pytest.mark.case_id("ORD-1")\n'
        "def test_one():\n    assert True\n\n"
        '@pytest.mark.case_id("ORD-2")\n'
        "def test_two():\n    assert True\n",
    )

    with _started(_request(root, "ORD-1", "ORD-2", parallel_limit=2)) as run:
        state = run.wait(timeout=_RUN_TIMEOUT_S)

    assert state == "passed", run.output_tail()
    assert _run_row(work, run.run_id)["parallel_limit"] == 2
    assert _results(work, run.run_id) == {"ORD-1": "passed", "ORD-2": "passed"}


def test_a_limit_one_run_goes_on_after_a_case_ends_its_worker(tmp_path: Path, work: Path) -> None:
    # As the time limit's last resort does with a case stuck in native code: xdist replaces the
    # worker and the run carries on with the next case.
    root = _make_project(
        tmp_path,
        "import os\nimport pytest\n"
        "from sta_fw.case_timeout import _exit_after_last_resort\n\n"
        "pytestmark = pytest.mark.serial('orders')\n\n"
        '@pytest.mark.case_id("ORD-1")\n'
        "def test_ends_its_worker(request):\n"
        "    _exit_after_last_resort(request.node, 'Case timed out after 1s', 'case', os._exit)\n\n"
        '@pytest.mark.case_id("ORD-2")\n'
        "def test_next():\n    assert True\n",
    )

    with _started(_request(root, "ORD-1", "ORD-2", parallel_limit=1)) as run:
        state = run.wait(timeout=_RUN_TIMEOUT_S)

    assert _results(work, run.run_id) == {"ORD-1": "failed", "ORD-2": "passed"}, run.output_tail()
    assert state == "failed"


def test_pair_matching_nothing_refuses_the_run_and_writes_no_row(
    tmp_path: Path, work: Path
) -> None:
    root = _make_project(
        tmp_path,
        'import pytest\n\n@pytest.mark.case_id("ORD-1")\ndef test_one():\n    assert True\n',
    )

    with pytest.raises(RunStartError) as excinfo:
        start_run(_request(root, "ORD-1", "ORD-404"), environ=_child_environ())

    assert "ORD-404" in str(excinfo.value)
    assert "ORD-1," not in str(excinfo.value)
    assert not database_path(work).exists()
    assert not (work / "runs").exists()


def test_second_start_while_a_run_is_going_names_the_first_run(tmp_path: Path, work: Path) -> None:
    started = tmp_path / "started.flag"
    release = tmp_path / "release.flag"
    root = _make_project(
        tmp_path,
        _WAIT_HELPER + "import pytest\n\n"
        '@pytest.mark.case_id("ORD-1")\n'
        "def test_waits():\n"
        f"    _write_atomic(Path({str(started)!r}), 'x')\n"
        f"    assert _wait_for(Path({str(release)!r}))\n",
    )

    with _started(_request(root, "ORD-1")) as first:
        _wait_for_file(started, first)
        with pytest.raises(RunStartError) as excinfo:
            start_run(_request(root, "ORD-1"), environ=_child_environ())
        release.write_text("x", encoding="utf-8")
        state = first.wait(timeout=_RUN_TIMEOUT_S)

    assert str(excinfo.value) == f"A run is already in progress in this work folder: {first.run_id}"
    assert state == "passed", first.output_tail()
    assert _run_count(work) == 1


@pytest.mark.parametrize("parallel_limit", [1, 2], ids=["one-worker", "two-workers"])
def test_stop_ends_the_whole_tree_and_finalises_the_run_as_stopped(
    tmp_path: Path, work: Path, parallel_limit: int
) -> None:
    started = tmp_path / "started.flag"
    pids_file = tmp_path / "case.pids"
    grandchild_pid_file = tmp_path / "grandchild.pid"
    never = tmp_path / "never.flag"
    root = _make_project(
        tmp_path,
        _WAIT_HELPER + "import pytest\n\n"
        "pytestmark = pytest.mark.serial('orders')\n\n"
        '@pytest.mark.case_id("ORD-1")\n'
        "def test_first_passes():\n    assert True\n\n"
        '@pytest.mark.case_id("ORD-2")\n'
        "def test_waits_forever():\n"
        "    kwargs = {'stdin': subprocess.DEVNULL, 'stdout': subprocess.DEVNULL,\n"
        "              'stderr': subprocess.DEVNULL}\n"
        "    if sys.platform == 'win32':\n"
        "        kwargs['creationflags'] = subprocess.CREATE_NEW_PROCESS_GROUP\n"
        "    else:\n"
        "        kwargs['start_new_session'] = True\n"
        "    subprocess.Popen([sys.executable, '-c', "
        f"{_GRANDCHILD_CODE!r}, {str(grandchild_pid_file)!r}], **kwargs)\n"
        f"    _write_atomic(Path({str(pids_file)!r}), f'{{os.getpid()}} {{os.getppid()}}')\n"
        f"    _write_atomic(Path({str(started)!r}), 'x')\n"
        f"    assert _wait_for(Path({str(never)!r}))\n\n"
        '@pytest.mark.case_id("ORD-3")\n'
        "def test_after_one():\n    assert True\n\n"
        '@pytest.mark.case_id("ORD-4")\n'
        "def test_after_two():\n    assert True\n",
    )
    watched: list[int] = []
    handles: list[_WatchedProcess] = []
    try:
        with _started(
            _request(root, "ORD-1", "ORD-2", "ORD-3", "ORD-4", parallel_limit=parallel_limit)
        ) as run:
            _wait_for_file(started, run)
            case_pid, case_parent_pid = (int(part) for part in pids_file.read_text().split())
            # The case runs in an xdist worker; its parent is pytest's controller.
            watched = [case_pid, _wait_for_pid_file(grandchild_pid_file), case_parent_pid]
            handles = [_WatchedProcess(pid) for pid in watched]
            assert all(_is_process_alive(pid) for pid in watched)
            # The dashboard stops from its event loop while another thread waits on the run.
            waited: list[str] = []
            waiter = threading.Thread(target=lambda: waited.append(run.wait(_RUN_TIMEOUT_S)))
            waiter.start()

            state = run.stop()
            waiter.join(_RUN_TIMEOUT_S)

        assert state == "stopped"
        assert waited == ["stopped"]
        assert run.stop() == "stopped"
        assert run.wait(timeout=0) == "stopped"
        assert not run.poll()
        assert [pid for pid in watched if _is_process_alive(pid)] == []
        row = _run_row(work, run.run_id)
        assert row["state"] == "stopped"
        assert row["publish_state"] == "published"
        published = run_files_dir(tmp_path / "output" / "Demo", run.run_id)
        assert (published / "COMPLETE").is_file()
        assert json.loads((published / "run.json").read_bytes())["run"]["state"] == "stopped"
        assert _results(work, run.run_id) == {
            "ORD-1": "passed",
            "ORD-2": "stopped",
            "ORD-3": "not run",
            "ORD-4": "not run",
        }
        assert run.backup_note is None
        (backup,) = (tmp_path / "output").rglob("backups/*.sqlite")
        backup_copy = tmp_path / "backup-copy.sqlite"
        shutil.copyfile(backup, backup_copy)
        backed_up = _run_row_in(backup_copy, run.run_id)
        assert backed_up["state"] == "stopped"
        assert backed_up["publish_state"] == "published"
    finally:
        for handle in handles:
            handle.force_kill()
            handle.close()


def test_pytest_killed_from_outside_ends_the_run_as_error(tmp_path: Path, work: Path) -> None:
    started = tmp_path / "started.flag"
    pids_file = tmp_path / "controller.pids"
    never = tmp_path / "never.flag"
    root = _make_project(
        tmp_path,
        _WAIT_HELPER + "import pytest\n\n"
        '@pytest.mark.case_id("ORD-1")\n'
        "def test_waits():\n"
        f"    _write_atomic(Path({str(started)!r}), str(os.getpid()))\n"
        f"    assert _wait_for(Path({str(never)!r}))\n",
        conftest=(
            "import os\n"
            "from pathlib import Path\n\n"
            "def pytest_xdist_node_collection_finished(node, ids):\n"
            f"    Path({str(pids_file)!r}).write_text(f'{{os.getpid()}} {{os.getppid()}}')\n"
        ),
    )

    with contextlib.ExitStack() as cleanup, _started(_request(root, "ORD-1")) as run:
        _wait_for_file(started, run)
        controller_pid, parent_pid = (int(part) for part in pids_file.read_text().split())
        worker = None
        if sys.platform != "win32":
            worker = _WatchedProcess(int(started.read_text()))
            cleanup.callback(worker.close)
            cleanup.callback(worker.force_kill)
            assert worker.pid != controller_pid
            assert _is_process_alive(worker.pid)
        # On Windows the owned child can be the venv launcher, with pytest in the same job.
        with run._tree_lock:
            assert run._tree.poll() is None
            assert controller_pid == run._tree.pid or (
                sys.platform == "win32" and parent_pid == run._tree.pid
            )
            if sys.platform == "win32":
                # Ending pytest itself with a code that is no pytest outcome, as an outside kill
                # does; the run's job would end it with 1, which reads as failing tests.
                os.kill(controller_pid, signal.SIGTERM)
            else:
                os.kill(controller_pid, signal.SIGKILL)
        assert run.wait(timeout=_RUN_TIMEOUT_S) == "error"
        if worker is not None:
            assert not _is_process_alive(worker.pid)
        row = _run_row(work, run.run_id)

    assert row["state"] == "error"
    assert row["finished_at"] is not None
    assert run.wait(timeout=0) == "error"
    assert _results(work, run.run_id) == {"ORD-1": "stopped"}


def test_pytest_ending_with_exit_code_2_unrecorded_ends_the_run_as_error(
    tmp_path: Path, work: Path
) -> None:
    root = _make_project(
        tmp_path,
        _PASSING_CASE,
        # pytest's controller ends once its worker has collected, before the run's end is recorded.
        conftest=(
            "import os\nimport sys\n\n"
            "def pytest_xdist_node_collection_finished(node, ids):\n"
            "    sys.stdout.flush()\n"
            "    os._exit(2)\n"
        ),
    )

    with _started(_request(root, "ORD-1")) as run:
        state = run.wait(timeout=_RUN_TIMEOUT_S)

    assert state == "error", run.output_tail()
    row = _run_row(work, run.run_id)
    assert row["state"] == "error"
    assert "created: 1/1 worker" in str(row["reason"])


def test_a_process_pytest_leaves_holding_the_output_is_ended_with_the_run(
    tmp_path: Path, work: Path
) -> None:
    leftover_pid_file = tmp_path / "leftover.pid"
    root = _make_project(
        tmp_path,
        "import subprocess\nimport sys\nimport pytest\n\n"
        '@pytest.mark.case_id("ORD-1")\n'
        "def test_leaves_a_process():\n"
        "    subprocess.Popen([sys.executable, '-c', "
        f"{_GRANDCHILD_CODE!r}, {str(leftover_pid_file)!r}], stdin=subprocess.DEVNULL)\n",
    )
    # Without output capture the process inherits pytest's own output pipe.
    _write(root, "pytest.ini", "[pytest]\naddopts = -s\n")
    leftover: _WatchedProcess | None = None
    try:
        with _started(_request(root, "ORD-1")) as run:
            leftover = _WatchedProcess(_wait_for_pid_file(leftover_pid_file, timeout_s=60.0))
            state = run.wait(timeout=_RUN_TIMEOUT_S)

        assert state == "passed", run.output_tail()
        assert not _is_process_alive(leftover.pid)
        assert not run._reader.is_alive()
    finally:
        if leftover is not None:
            leftover.force_kill()
            leftover.close()


def test_pytest_refused_after_the_lock_was_taken_ends_the_run_with_its_output(
    tmp_path: Path, work: Path
) -> None:
    # Another process takes the run lock between start_run releasing it and pytest taking it.
    root = _make_project(
        tmp_path,
        'import pytest\n\n@pytest.mark.case_id("ORD-1")\ndef test_one():\n    assert True\n',
        conftest=(
            "import os\n"
            "from pathlib import Path\n"
            "from sta_fw.runlock import RunLock\n\n"
            "_HELD = []\n\n"
            "def pytest_configure(config):\n"
            "    # Only pytest's controller: its xdist workers start while it holds the lock.\n"
            "    if config.getoption('--run-id', default=None) and not hasattr(\n"
            "        config, 'workerinput'\n"
            "    ):\n"
            "        lock = RunLock(Path(os.environ['STA_FW_WORK_FOLDER']))\n"
            f"        lock.acquire({_GRABBED_RUN_ID!r})\n"
            "        _HELD.append(lock)\n"
        ),
    )

    with _started(_request(root, "ORD-1")) as run:
        state = run.wait(timeout=_RUN_TIMEOUT_S)

    assert state == "error"
    row = _run_row(work, run.run_id)
    assert row["state"] == "error"
    assert f"A run is already in progress in this work folder: {_GRABBED_RUN_ID}" in str(
        row["reason"]
    )
    assert _results(work, run.run_id) == {"ORD-1": "not run"}


def test_pytest_that_cannot_start_ends_the_created_run_as_error(
    tmp_path: Path, work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _make_project(
        tmp_path,
        'import pytest\n\n@pytest.mark.case_id("ORD-1")\ndef test_one():\n    assert True\n',
    )

    class _UnstartableTree:
        @classmethod
        def start(cls, *_args: object, **_kwargs: object) -> NoReturn:
            raise FileNotFoundError(2, "No such file or directory")

    # Only the runner's pytest start fails; the catalogue collection still runs for real.
    monkeypatch.setattr(runner, "ProcessTree", _UnstartableTree)

    with pytest.raises(RunStartError, match=r"pytest could not be started \(No such file"):
        start_run(_request(root, "ORD-1"), environ=_child_environ())

    conn = connect_database(database_path(work))
    try:
        rows = conn.execute("SELECT state, reason FROM runs").fetchall()
    finally:
        conn.close()
    assert [(row["state"], row["reason"]) for row in rows] == [
        ("error", "pytest could not be started (No such file or directory)")
    ]
    assert not run_claims._is_claimed(work)


def test_recover_abandoned_runs_closes_running_rows_only_when_the_lock_is_free(
    tmp_path: Path, work: Path
) -> None:
    root = _make_project(tmp_path, "")
    abandoned = "20261217T060000Z_HOST_aband1"
    _seed_running_run(work, abandoned)

    assert recover_abandoned_runs(root) == [abandoned]
    assert _run_row(work, abandoned)["state"] == "interrupted"

    live = "20261217T061000Z_HOST_live01"
    _seed_running_run(work, live)
    with RunLock(work, live):
        assert recover_abandoned_runs(root) == []
    assert _run_row(work, live)["state"] == "running"


_PASSING_CASE = 'import pytest\n\n@pytest.mark.case_id("ORD-1")\ndef test_one():\n    assert True\n'


def test_run_closed_by_another_process_in_the_lock_hand_off_keeps_its_true_state(
    tmp_path: Path, work: Path
) -> None:
    # In the gap between start_run releasing the work folder's lock and pytest taking it, another
    # process takes that lock and closes the runs it believes abandoned.
    closed_file = tmp_path / "closed.json"
    root = _make_project(
        tmp_path,
        _PASSING_CASE,
        conftest=(
            "import json\n"
            "import os\n"
            "from pathlib import Path\n"
            "import pytest\n"
            "from sta_fw.database import database_path\n"
            "from sta_fw.masking import Masker\n"
            "from sta_fw.recorder import close_abandoned_runs\n"
            "from sta_fw.runlock import RunLock\n\n"
            "@pytest.hookimpl(tryfirst=True)\n"
            "def pytest_configure(config):\n"
            "    # Only pytest's controller: its xdist workers start while it holds the lock.\n"
            "    if config.getoption('--run-id', default=None) and not hasattr(\n"
            "        config, 'workerinput'\n"
            "    ):\n"
            "        work = Path(os.environ['STA_FW_WORK_FOLDER'])\n"
            f"        with RunLock(work, {_GRABBED_RUN_ID!r}):\n"
            "            closed = close_abandoned_runs(database_path(work), work, Masker([]))\n"
            f"        Path({str(closed_file)!r}).write_text(json.dumps(closed))\n"
        ),
    )

    with _started(_request(root, "ORD-1")) as run:
        state = run.wait(timeout=_RUN_TIMEOUT_S)

    assert json.loads(closed_file.read_text()) == []
    assert state == "passed", run.output_tail()
    assert _run_row(work, run.run_id)["state"] == "passed"
    assert _results(work, run.run_id) == {"ORD-1": "passed"}


def test_ambient_pytest_options_do_not_change_the_run_but_project_addopts_apply(
    tmp_path: Path, work: Path
) -> None:
    root = _make_project(tmp_path, _PASSING_CASE)
    _write(root, "pytest.ini", "[pytest]\naddopts = -rA\n")
    environ = {
        **_child_environ(),
        "PYTEST_ADDOPTS": "-k nothing_matches",
        "PYTEST_PLUGINS": "no_such_plugin_module",
    }

    run = start_run(_request(root, "ORD-1"), environ=environ)
    try:
        state = run.wait(timeout=_RUN_TIMEOUT_S)
    finally:
        run.stop()

    assert state == "passed", run.output_tail()
    assert _results(work, run.run_id) == {"ORD-1": "passed"}
    # -rA from the project's own pytest.ini lists every passed case in the summary.
    assert "PASSED workflows/sales/orders/test_orders.py::test_one" in run.output_tail()


def test_run_ignores_a_pytest_config_in_a_folder_above_the_project(
    tmp_path: Path, work: Path
) -> None:
    root = _make_project(tmp_path, _PASSING_CASE)
    (root / "pytest.ini").unlink()
    _write(tmp_path, "pytest.ini", "[pytest]\naddopts = -k nothing_matches\n")
    _write(tmp_path, "conftest.py", "raise RuntimeError('a parent conftest was loaded')\n")

    with _started(_request(root, "ORD-1")) as run:
        state = run.wait(timeout=_RUN_TIMEOUT_S)

    assert state == "passed", run.output_tail()
    assert _results(work, run.run_id) == {"ORD-1": "passed"}


def test_pytest_alone_publishes_and_backs_up_a_runner_started_run(
    tmp_path: Path, work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    writes = tmp_path / "backup-writes.log"
    publishes = tmp_path / "publish-calls.log"
    root = _make_project(
        tmp_path,
        _PASSING_CASE,
        conftest=(
            "import sta_fw.backup\n"
            "import sta_fw.publish\n\n"
            "_publish_run = sta_fw.publish.publish_run\n"
            "def _count_publish(project, folders, run_id, **kwargs):\n"
            f"    with open({str(publishes)!r}, 'a', encoding='utf-8') as log:\n"
            "        log.write(f'pytest {run_id}\\n')\n"
            "    return _publish_run(project, folders, run_id, **kwargs)\n\n"
            "_write_backup = sta_fw.backup.write_backup\n\n"
            "def _counting(*args, **kwargs):\n"
            f"    with open({str(writes)!r}, 'a', encoding='utf-8') as log:\n"
            "        log.write('pytest\\n')\n"
            "    return _write_backup(*args, **kwargs)\n\n"
            "def pytest_configure(config):\n"
            "    sta_fw.backup.write_backup = _counting\n"
            "    sta_fw.publish.publish_run = _count_publish\n"
        ),
    )
    # Any backup this process writes, however it reaches the writer, gets a file of its own.
    monkeypatch.setattr(platform, "node", lambda: "RUNNER-PC")
    from sta_fw.publish import publish_run

    def count_parent(*args: object, **kwargs: object) -> object:
        with publishes.open("a", encoding="utf-8") as log:
            log.write("runner\n")
        return publish_run(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(runner, "publish_run", count_parent)

    with _started(_request(root, "ORD-1")) as run:
        state = run.wait(timeout=_RUN_TIMEOUT_S)

    assert state == "passed", run.output_tail()
    assert writes.read_text(encoding="utf-8").splitlines() == ["pytest"]
    assert publishes.read_text(encoding="utf-8").splitlines() == [f"pytest {run.run_id}"]
    assert (run_files_dir(tmp_path / "output" / "Demo", run.run_id) / "COMPLETE").is_file()
    assert run.backup_note is None
    (written,) = (tmp_path / "output").rglob("backups/*.sqlite")
    assert not written.name.endswith("_RUNNER-PC.sqlite")
    backup_copy = tmp_path / "backup-copy.sqlite"
    shutil.copyfile(written, backup_copy)
    assert _run_row_in(backup_copy, run.run_id)["state"] == "passed"
