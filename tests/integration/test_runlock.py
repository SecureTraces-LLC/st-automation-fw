from __future__ import annotations

import os
import select
import signal
import subprocess
import sys
import threading
import time
import warnings
from collections.abc import Callable
from pathlib import Path

import pytest

from sta_fw.database import connect_database, database_path, ensure_database
from sta_fw.markers import CatalogueEntry
from sta_fw.masking import Masker
from sta_fw.recorder import RunMetadata, RunRecorder
from sta_fw.runlock import (
    LOCK_FILENAME,
    RunLock,
    RunLockHeldError,
    read_lock_holder,
    run_lock_is_free,
)
from sta_fw.runs import run_files_dir

pytestmark = pytest.mark.integration

# A hung child run fails its test after this long instead of blocking the gate.
_SUBPROCESS_TIMEOUT_SECONDS = 120

# A forked child that hangs fails its test after this long instead of blocking the run.
_CHILD_DEADLINE_SECONDS = 30.0
_RUN_1 = "20261216T101500Z_HOST_abc123"

_AUTOMATION_YAML = (
    "name: Demo\n"
    "default_environment: qa\n"
    "tags:\n"
    "  smoke: Quick check\n"
    "references:\n"
    "  jira: Jira ticket\n"
)

_LOCK_HOLDER_SCRIPT = (
    "import sys, threading\n"
    "from pathlib import Path\n"
    "from sta_fw.runlock import RunLock\n"
    "lock = RunLock(Path(sys.argv[1]))\n"
    "lock.acquire(sys.argv[2])\n"
    "threading.Event().wait()\n"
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
    _write_file(
        pytester.path,
        "environments/qa.yaml",
        "production: false\napps:\n  shop:\n    api_url: https://qa.shop.example.com/api\n",
    )
    return work


def _wait_until(
    predicate: Callable[[], bool],
    *,
    timeout: float = 10.0,
    what: str = "child process to hold run lock",
) -> None:
    deadline = time.monotonic() + timeout
    gate = threading.Event()
    while not predicate():
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise AssertionError(f"Timed out waiting for {what}")
        gate.wait(min(0.02, remaining))


def _start_lock_holder(work: Path, run_id: str) -> subprocess.Popen[str]:
    proc = subprocess.Popen(  # noqa: S603
        [sys.executable, "-c", _LOCK_HOLDER_SCRIPT, str(work), run_id],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )

    def _is_held() -> bool:
        if proc.poll() is not None:
            err = "" if proc.stderr is None else proc.stderr.read()
            raise AssertionError(f"Lock holder exited early ({proc.returncode}): {err}")
        return not run_lock_is_free(work) and read_lock_holder(work) == run_id

    try:
        # Starting Python and importing the package can take long on a loaded machine.
        _wait_until(_is_held, timeout=60.0)
    except BaseException:
        proc.kill()
        proc.wait(timeout=10.0)
        if proc.stdout is not None:
            proc.stdout.close()
        if proc.stderr is not None:
            proc.stderr.close()
        raise
    return proc


def _wait_for_release(work: Path) -> None:
    # Windows releases a killed process's file locks shortly after the process has exited.
    _wait_until(lambda: run_lock_is_free(work), what="the killed holder's lock to be released")


def _kill_and_wait(proc: subprocess.Popen[str]) -> None:
    if proc.poll() is None:
        proc.kill()
    proc.wait(timeout=10.0)
    if proc.stdout is not None:
        proc.stdout.close()
    if proc.stderr is not None:
        proc.stderr.close()


def test_cross_process_lock_blocks_parent_until_child_is_killed(tmp_path: Path) -> None:
    work = tmp_path / "work"
    child_run_id = "20261216T101500Z_HOST_child1"
    parent_run_id = "20261216T101600Z_HOST_prnt01"

    proc = _start_lock_holder(work, child_run_id)
    try:
        assert read_lock_holder(work) == child_run_id
        assert not run_lock_is_free(work)

        parent_lock = RunLock(work)
        with pytest.raises(RunLockHeldError) as exc_info:
            parent_lock.acquire(parent_run_id)
        assert exc_info.value.holder == child_run_id
    finally:
        _kill_and_wait(proc)

    _wait_for_release(work)
    parent_lock = RunLock(work)
    parent_lock.acquire(parent_run_id)
    try:
        assert read_lock_holder(work) == parent_run_id
        assert not run_lock_is_free(work)
    finally:
        parent_lock.release()
    assert run_lock_is_free(work)


def test_record_run_fails_with_usage_error_while_lock_held_but_plain_run_succeeds(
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
    holder_id = "20261216T101500Z_HOST_hold01"

    proc = _start_lock_holder(work, holder_id)
    try:
        blocked = pytester.runpytest_subprocess("--record", timeout=_SUBPROCESS_TIMEOUT_SECONDS)
        assert blocked.ret == pytest.ExitCode.USAGE_ERROR
        assert int(blocked.ret) == 4
        stderr = blocked.stderr.str()
        assert f"A run is already in progress in this work folder: {holder_id}" in stderr
        assert not database_path(work).exists()

        blocked_attach = pytester.runpytest_subprocess(
            "--run-id", "20261216T101600Z_HOST_want01", timeout=_SUBPROCESS_TIMEOUT_SECONDS
        )
        assert blocked_attach.ret == pytest.ExitCode.USAGE_ERROR
        assert (
            f"A run is already in progress in this work folder: {holder_id}"
            in blocked_attach.stderr.str()
        )
        assert not database_path(work).exists()

        plain = pytester.runpytest_subprocess(timeout=_SUBPROCESS_TIMEOUT_SECONDS)
        assert plain.ret == pytest.ExitCode.OK, plain.stdout.str() + plain.stderr.str()
    finally:
        _kill_and_wait(proc)

    _wait_for_release(work)


def test_abandoned_running_run_is_marked_interrupted_by_next_record_run(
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

    abandoned_id = "20261216T101500Z_HOST_abnd01"
    db_path = database_path(work)
    ensure_database(db_path)
    abandoned = RunRecorder(db_path, abandoned_id, run_files_dir(work, abandoned_id), Masker([]))
    abandoned.create_run(
        RunMetadata(
            run_id=abandoned_id,
            machine="HOST",
            user_name="qa",
            environment="qa",
            selection="all",
            parallel_limit=1,
            git_commit=None,
            git_dirty=None,
            browser="chromium",
            framework_version="0.1.0",
        )
    )
    entries = [
        CatalogueEntry(
            case_id="ORD-1",
            variant_id="",
            node_id="workflows/sales/orders/test_orders.py::test_ok",
            area="sales",
            workflow="orders",
            area_title="Sales",
            workflow_title="Orders",
            scenario_title="Orders",
            case_title="Ok",
            tags=[],
            refs=[],
            serial_key=None,
            serial_order=None,
            apps=[],
            file="workflows/sales/orders/test_orders.py",
            line=3,
        ),
        CatalogueEntry(
            case_id="ORD-2",
            variant_id="",
            node_id="workflows/sales/orders/test_orders.py::test_other",
            area="sales",
            workflow="orders",
            area_title="Sales",
            workflow_title="Orders",
            scenario_title="Orders",
            case_title="Other",
            tags=[],
            refs=[],
            serial_key=None,
            serial_order=None,
            apps=[],
            file="workflows/sales/orders/test_orders.py",
            line=6,
        ),
    ]
    abandoned.seed_not_run_results(entries)
    abandoned.record_case_started("ORD-1", "")

    result = pytester.runpytest_subprocess("--record", timeout=_SUBPROCESS_TIMEOUT_SECONDS)
    assert result.ret == pytest.ExitCode.OK, result.stdout.str() + result.stderr.str()
    assert run_lock_is_free(work)
    assert read_lock_holder(work) is None

    conn = connect_database(db_path)
    try:
        old_run = conn.execute(
            "SELECT state, finished_at, stopped_count, not_run_count FROM runs WHERE run_id = ?",
            (abandoned_id,),
        ).fetchone()
        assert old_run is not None
        assert old_run["state"] == "interrupted"
        assert old_run["finished_at"] is not None
        assert old_run["stopped_count"] == 1
        assert old_run["not_run_count"] == 1

        old_results = {
            str(r["case_id"]): (str(r["status"]), r["finished_at"])
            for r in conn.execute(
                "SELECT case_id, status, finished_at FROM results WHERE run_id = ?",
                (abandoned_id,),
            ).fetchall()
        }
        assert old_results["ORD-1"][0] == "stopped"
        assert old_results["ORD-1"][1] is not None
        assert old_results["ORD-2"] == ("not run", None)

        new_runs = conn.execute(
            "SELECT state, passed_count FROM runs WHERE run_id != ?",
            (abandoned_id,),
        ).fetchall()
        assert len(new_runs) == 1
        assert (new_runs[0]["state"], new_runs[0]["passed_count"]) == ("passed", 1)
    finally:
        conn.close()


def test_lock_is_free_after_normal_xdist_and_failed_configure_runs(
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
        "def test_one():\n    assert True\n\n"
        '@pytest.mark.case_id("ORD-2")\n'
        "def test_two():\n    assert True\n",
    )

    normal = pytester.runpytest_subprocess("--record", timeout=_SUBPROCESS_TIMEOUT_SECONDS)
    assert normal.ret == pytest.ExitCode.OK, normal.stdout.str() + normal.stderr.str()
    assert (work / LOCK_FILENAME).is_file()
    assert run_lock_is_free(work)
    assert read_lock_holder(work) is None

    parallel = pytester.runpytest_subprocess(
        "-n", "2", "--record", timeout=_SUBPROCESS_TIMEOUT_SECONDS
    )
    assert parallel.ret == pytest.ExitCode.OK, parallel.stdout.str() + parallel.stderr.str()
    assert run_lock_is_free(work)

    bad_attach = pytester.runpytest_subprocess(
        "--run-id", "20261216T101500Z_HOST_miss01", timeout=_SUBPROCESS_TIMEOUT_SECONDS
    )
    assert bad_attach.ret == pytest.ExitCode.USAGE_ERROR
    assert run_lock_is_free(work)


def _wait_readable(fd: int, pid: int) -> None:
    """Wait for data or end of file on fd; past the deadline, kill the child and fail."""
    if sys.platform == "win32":
        raise RuntimeError("Windows has no fork()")
    ready, _, _ = select.select([fd], [], [], _CHILD_DEADLINE_SECONDS)
    if not ready:
        os.kill(pid, signal.SIGKILL)
        os.waitpid(pid, 0)
        pytest.fail(f"the forked child did not answer within {_CHILD_DEADLINE_SECONDS} s")


def _reap(pid: int, exited_r: int) -> int:
    """The child's exit code, once its end of the exited_r pipe has closed with its exit."""
    _wait_readable(exited_r, pid)
    _, status = os.waitpid(pid, 0)
    return os.waitstatus_to_exitcode(status)


def test_child_forked_without_exec_does_not_keep_the_lock(tmp_path: Path) -> None:
    if sys.platform == "win32":
        pytest.skip("Windows has no fork()")
    work = tmp_path / "work"
    lock = RunLock(work)
    lock.acquire(_RUN_1)
    fd = lock._fd
    assert fd is not None
    to_child_r, to_child_w = os.pipe()
    to_parent_r, to_parent_w = os.pipe()
    with warnings.catch_warnings():
        # Python warns that fork() in a threaded process may deadlock; the child runs no Python
        # code that takes a lock, only os calls, then os._exit.
        warnings.filterwarnings(
            "ignore",
            message=r"This process \(pid=\d+\) is multi-threaded, use of fork\(\) may lead to "
            r"deadlocks in the child\.",
            category=DeprecationWarning,
        )
        pid = os.fork()
    if pid == 0:
        try:
            os.close(to_child_w)
            os.write(to_parent_w, b"r")
            os.read(to_child_r, 1)
        finally:
            os._exit(0)
    os.close(to_child_r)
    os.close(to_parent_w)
    try:
        # The child is running, so the fork hooks have run in it.
        _wait_readable(to_parent_r, pid)
        assert os.read(to_parent_r, 1) == b"r"
        # The parent dies without unlocking: only its descriptor goes away.
        os.close(fd)
        lock._fd = None
        assert run_lock_is_free(work)
    finally:
        os.write(to_child_w, b"x")
        os.close(to_child_w)
        _reap(pid, to_parent_r)
        os.close(to_parent_r)


def test_release_in_a_forked_child_leaves_the_parents_lock(tmp_path: Path) -> None:
    if sys.platform == "win32":
        pytest.skip("Windows has no fork()")
    work = tmp_path / "work"
    lock = RunLock(work)
    lock.acquire(_RUN_1)
    with warnings.catch_warnings():
        warnings.filterwarnings(
            "ignore",
            message=r"This process \(pid=\d+\) is multi-threaded, use of fork\(\) may lead to "
            r"deadlocks in the child\.",
            category=DeprecationWarning,
        )
        exited_r, exited_w = os.pipe()
        pid = os.fork()
    if pid == 0:
        code = 1
        try:
            os.close(exited_r)
            lock.release()
            code = 0
        finally:
            os._exit(code)
    os.close(exited_w)
    try:
        code = _reap(pid, exited_r)
    finally:
        os.close(exited_r)
    try:
        assert code == 0
        assert not run_lock_is_free(work)
        assert read_lock_holder(work) == _RUN_1
    finally:
        lock.release()
    assert run_lock_is_free(work)
