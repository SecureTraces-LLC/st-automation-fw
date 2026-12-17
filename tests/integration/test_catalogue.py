from __future__ import annotations

import contextlib
import ctypes
import os
import signal
import sys
import tempfile
import threading
import time
from pathlib import Path

import pytest

from sta_fw.catalogue import CatalogueError, collect_catalogue

pytestmark = pytest.mark.integration

_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_STILL_ACTIVE = 259


def _is_process_alive(pid: int) -> bool:
    if sys.platform == "win32":
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        open_process = kernel32.OpenProcess
        open_process.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
        open_process.restype = ctypes.c_void_p
        get_exit_code = kernel32.GetExitCodeProcess
        get_exit_code.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32)]
        get_exit_code.restype = ctypes.c_int
        close_handle = kernel32.CloseHandle
        close_handle.argtypes = [ctypes.c_void_p]
        close_handle.restype = ctypes.c_int

        handle = open_process(_PROCESS_QUERY_LIMITED_INFORMATION, 0, pid)
        if not handle:
            return False
        try:
            code = ctypes.c_uint32()
            if not get_exit_code(handle, ctypes.byref(code)):
                return False
            return code.value == _STILL_ACTIVE
        finally:
            close_handle(handle)

    if sys.platform.startswith("linux"):
        try:
            stat_text = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
        except OSError:
            return False
        close_paren = stat_text.rfind(")")
        if close_paren == -1:
            return False
        fields = stat_text[close_paren + 1 :].split()
        if not fields:
            return False
        return fields[0] not in {"Z", "X", "x"}

    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _make_project(
    root: Path,
    *,
    dotenv_text: str | None = None,
) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "automation.yaml").write_text(
        "name: Demo\ndefault_environment: qa\n",
        encoding="utf-8",
    )
    shop_dir = root / "apps" / "shop"
    shop_dir.mkdir(parents=True, exist_ok=True)
    (shop_dir / "actions.py").write_text(
        "from sta_fw import App\n\nclass Shop(App):\n    pass\n",
        encoding="utf-8",
    )
    envs = root / "environments"
    envs.mkdir(parents=True, exist_ok=True)
    (envs / "qa.yaml").write_text(
        "production: false\n"
        "apps:\n"
        "  shop:\n"
        "    ui_url: https://qa.shop.example.com\n"
        "    secrets: [SHOP_QA_SECRET]\n",
        encoding="utf-8",
    )
    if dotenv_text is not None:
        (root / ".env").write_text(dotenv_text, encoding="utf-8")
    return root


def _write_case(root: Path, rel_path: str, content: str) -> None:
    target = root / rel_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")


def test_collect_catalogue_returns_entries_and_cleans_temp_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = _make_project(tmp_path / "project")
    _write_case(
        project,
        "workflows/sales/checkout/test_orders.py",
        '"""Checkout orders."""\n\n'
        "import pytest\n\n"
        '@pytest.mark.case_id("ORD-1")\n'
        "@pytest.mark.smoke\n"
        "def test_paid_order():\n"
        '    """Paid order succeeds."""\n'
        "    assert True\n",
    )
    scratch_tmp = tmp_path / "scratch_tmp"
    scratch_tmp.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(scratch_tmp))

    entries = collect_catalogue(project)

    assert len(entries) == 1
    entry = entries[0]
    assert entry.case_id == "ORD-1"
    assert entry.area == "sales"
    assert entry.workflow == "checkout"
    assert entry.scenario_title == "Checkout orders"
    assert entry.case_title == "Paid order succeeds."
    assert entry.tags == ["smoke"]
    assert list(scratch_tmp.iterdir()) == []
    assert list(project.rglob("__pycache__")) == []


def test_collect_catalogue_broken_file_raises_error_with_filename_and_cleans_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = _make_project(tmp_path / "project")
    _write_case(
        project,
        "workflows/sales/checkout/test_broken_syntax.py",
        "def broken(:\n    pass\n",
    )
    scratch_tmp = tmp_path / "scratch_tmp"
    scratch_tmp.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(scratch_tmp))

    with pytest.raises(CatalogueError) as exc_info:
        collect_catalogue(project)

    assert "test_broken_syntax.py" in str(exc_info.value)
    assert exc_info.value.exit_code is not None
    assert exc_info.value.exit_code != 0
    assert list(scratch_tmp.iterdir()) == []


def test_collect_catalogue_caps_noisy_output_to_last_64kb(tmp_path: Path) -> None:
    project = _make_project(tmp_path / "project")
    _write_case(
        project,
        "workflows/sales/checkout/test_noisy.py",
        "import sys\n"
        'print("START_NOISY_SENTINEL")\n'
        'print("A" * 210_000)\n'
        'print("END_NOISY_SENTINEL")\n'
        "sys.stdout.flush()\n"
        'raise RuntimeError("boom_after_noise")\n',
    )

    with pytest.raises(CatalogueError) as exc_info:
        collect_catalogue(project)

    err = exc_info.value
    tail_bytes = len(err.output_tail.encode("utf-8"))
    assert 60_000 <= tail_bytes <= 65_536
    assert len(str(err).encode("utf-8")) <= 65_536 + 256
    assert "START_NOISY_SENTINEL" not in err.output_tail
    assert "END_NOISY_SENTINEL" in err.output_tail


def test_collect_catalogue_kills_slow_import_at_timeout(tmp_path: Path) -> None:
    project = _make_project(tmp_path / "project")
    _write_case(
        project,
        "workflows/sales/checkout/test_slow.py",
        "import time\ntime.sleep(30)\n",
    )

    started = time.monotonic()
    with pytest.raises(CatalogueError, match="timed out"):
        collect_catalogue(project, timeout_s=2.0)
    elapsed = time.monotonic() - started

    assert elapsed < 15.0


def test_collect_catalogue_refuses_result_over_max_result_bytes(tmp_path: Path) -> None:
    project = _make_project(tmp_path / "project")
    _write_case(
        project,
        "workflows/sales/checkout/test_many.py",
        "import pytest\n\n"
        '@pytest.mark.case_id("ORD-1")\n'
        "def test_one():\n"
        '    """UNIQUE_CASE_TITLE_SENTINEL."""\n'
        "    assert True\n\n"
        '@pytest.mark.case_id("ORD-2")\n'
        "def test_two():\n"
        "    assert True\n",
    )

    with pytest.raises(CatalogueError) as exc_info:
        collect_catalogue(project, max_result_bytes=200)

    message = str(exc_info.value)
    assert "size limit" in message
    assert "UNIQUE_CASE_TITLE_SENTINEL" not in message


def test_collect_catalogue_hides_parent_env_and_dotenv_secrets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SHOP_QA_SECRET", "parent-secret-value")
    project = _make_project(
        tmp_path / "project",
        dotenv_text="SHOP_QA_SECRET=dotenv-secret-value\n",
    )
    _write_case(
        project,
        "workflows/sales/checkout/test_secret_absent.py",
        "import os\n"
        "import pytest\n\n"
        'assert "SHOP_QA_SECRET" not in os.environ\n'
        'assert os.environ.get("PYTHONUTF8") == "1"\n\n'
        '@pytest.mark.case_id("SEC-1")\n'
        "def test_clean_env():\n"
        "    assert True\n",
    )

    entries = collect_catalogue(project)

    assert [e.case_id for e in entries] == ["SEC-1"]


def test_collect_catalogue_of_project_without_cases_is_empty(tmp_path: Path) -> None:
    project = _make_project(tmp_path / "project")

    assert collect_catalogue(project) == []


def test_collect_catalogue_endless_output_times_out_with_bounded_tail(tmp_path: Path) -> None:
    project = _make_project(tmp_path / "project")
    _write_case(
        project,
        "workflows/sales/checkout/test_endless.py",
        'while True:\n    print("ENDLESS_LINE_" + "X" * 1000, flush=True)\n',
    )

    # The limit must outlast pytest's start-up, which is slow on a busy Windows machine; measure it
    # with a project that has no cases.
    warm_up = time.monotonic()
    collect_catalogue(_make_project(tmp_path / "empty"))
    timeout_s = 3.0 + 3 * (time.monotonic() - warm_up)

    started = time.monotonic()
    with pytest.raises(CatalogueError, match="timed out") as exc_info:
        collect_catalogue(project, timeout_s=timeout_s)
    elapsed = time.monotonic() - started

    err = exc_info.value
    assert elapsed < timeout_s + 15.0
    assert "ENDLESS_LINE_" in err.output_tail
    assert len(err.output_tail.encode("utf-8")) <= 65_536


@pytest.mark.parametrize(
    "has_own_pyproject",
    [False, True],
    ids=["without-own-pyproject", "with-own-pyproject"],
)
def test_collect_catalogue_ignores_ancestor_pyproject_testpaths(
    tmp_path: Path, has_own_pyproject: bool
) -> None:
    (tmp_path / "pyproject.toml").write_text(
        '[tool.pytest.ini_options]\ntestpaths = ["elsewhere"]\n',
        encoding="utf-8",
    )
    project = _make_project(tmp_path / "nested" / "project")
    if has_own_pyproject:
        (project / "pyproject.toml").write_text(
            '[project]\nname = "demo"\n',
            encoding="utf-8",
        )
    _write_case(
        project,
        "workflows/sales/checkout/test_orders.py",
        'import pytest\n\n@pytest.mark.case_id("ORD-1")\ndef test_found():\n    assert True\n',
    )

    entries = collect_catalogue(project)

    assert [e.case_id for e in entries] == ["ORD-1"]


def test_collect_catalogue_uses_pytest_ini_next_to_pyproject_without_pytest_table(
    tmp_path: Path,
) -> None:
    project = _make_project(tmp_path / "project")
    (project / "pyproject.toml").write_text('[project]\nname = "demo"\n', encoding="utf-8")
    (project / "pytest.ini").write_text(
        "[pytest]\nmarkers =\n    from_pytest_ini: Registered in pytest.ini\n",
        encoding="utf-8",
    )
    _write_case(
        project,
        "workflows/sales/checkout/test_orders.py",
        "import pytest\n\n"
        '@pytest.mark.case_id("ORD-1")\n'
        "@pytest.mark.from_pytest_ini\n"
        "def test_uses_ini_marker():\n"
        "    assert True\n",
    )

    entries = collect_catalogue(project)

    assert [e.case_id for e in entries] == ["ORD-1"]


@pytest.mark.parametrize(
    ("config_file", "config_body"),
    [
        ("pytest.ini", "[pytest]\naddopts = --junitxml=report.xml\n"),
        (
            "pyproject.toml",
            '[tool.pytest.ini_options]\naddopts = "--junitxml=report.xml"\n',
        ),
    ],
    ids=["pytest-ini", "pyproject-toml"],
)
def test_collect_catalogue_clears_addopts_so_no_report_is_written(
    tmp_path: Path, config_file: str, config_body: str
) -> None:
    project = _make_project(tmp_path / "project")
    (project / config_file).write_text(config_body, encoding="utf-8")
    _write_case(
        project,
        "workflows/sales/checkout/test_orders.py",
        'import pytest\n\n@pytest.mark.case_id("ORD-1")\ndef test_ok():\n    assert True\n',
    )

    entries = collect_catalogue(project)

    assert [e.case_id for e in entries] == ["ORD-1"]
    assert not (project / "report.xml").exists()


def _symlink_or_skip(link: Path, target: Path, *, target_is_directory: bool = False) -> None:
    try:
        link.symlink_to(target, target_is_directory=target_is_directory)
    except OSError, NotImplementedError:
        pytest.skip("symlinks are not supported in this environment")


@pytest.mark.parametrize(
    "dest_arg",
    ["catalogue.json", "nested/catalogue.json"],
    ids=["project-root-file", "nested-file"],
)
def test_sta_fw_catalogue_inside_project_is_refused(
    pytester: pytest.Pytester, dest_arg: str
) -> None:
    _make_project(pytester.path)
    pytester.makeini("[pytest]\n")
    _write_case(
        pytester.path,
        "workflows/sales/checkout/test_orders.py",
        'import pytest\n\n@pytest.mark.case_id("ORD-1")\ndef test_ok():\n    assert True\n',
    )

    result = pytester.runpytest("--collect-only", f"--sta-fw-catalogue={dest_arg}")

    assert result.ret == pytest.ExitCode.USAGE_ERROR
    stderr = result.stderr.str()
    assert "--sta-fw-catalogue" in stderr
    assert str(pytester.path) not in stderr
    assert not (pytester.path / dest_arg).exists()


def test_sta_fw_catalogue_symlink_resolving_inside_project_is_refused(
    pytester: pytest.Pytester, tmp_path: Path
) -> None:
    _make_project(pytester.path)
    pytester.makeini("[pytest]\n")
    _write_case(
        pytester.path,
        "workflows/sales/checkout/test_orders.py",
        'import pytest\n\n@pytest.mark.case_id("ORD-1")\ndef test_ok():\n    assert True\n',
    )
    outside_link = tmp_path / "into_project"
    _symlink_or_skip(outside_link, pytester.path, target_is_directory=True)
    dest = outside_link / "catalogue.json"

    result = pytester.runpytest("--collect-only", f"--sta-fw-catalogue={dest}")

    assert result.ret == pytest.ExitCode.USAGE_ERROR
    assert "--sta-fw-catalogue" in result.stderr.str()
    assert not (pytester.path / "catalogue.json").exists()


def test_collect_catalogue_timeout_kills_detached_grandchild(tmp_path: Path) -> None:
    project = _make_project(tmp_path / "project")
    pid_file = tmp_path / "grandchild.pid"
    grandchild_code = (
        "import os, pathlib, sys, time\n"
        "p = pathlib.Path(sys.argv[1])\n"
        "tmp = p.with_suffix('.tmp')\n"
        "tmp.write_text(str(os.getpid()), encoding='utf-8')\n"
        "os.replace(tmp, p)\n"
        "while True:\n"
        "    time.sleep(60)\n"
    )
    _write_case(
        project,
        "workflows/sales/checkout/test_spawns_grandchild.py",
        "import subprocess\n"
        "import sys\n"
        "import time\n\n"
        f"_PID_FILE = {str(pid_file)!r}\n"
        f"_GRANDCHILD = {grandchild_code!r}\n"
        "_KWARGS = {'stdin': subprocess.DEVNULL}\n"
        "if sys.platform == 'win32':\n"
        "    _KWARGS['creationflags'] = subprocess.CREATE_NEW_PROCESS_GROUP\n"
        "else:\n"
        "    _KWARGS['start_new_session'] = True\n"
        "subprocess.Popen([sys.executable, '-c', _GRANDCHILD, _PID_FILE], **_KWARGS)\n"
        "while True:\n"
        "    time.sleep(60)\n",
    )

    warm_up = time.monotonic()
    collect_catalogue(_make_project(tmp_path / "empty"))
    timeout_s = 3.0 + 3 * (time.monotonic() - warm_up)

    grandchild_pid: int | None = None
    try:
        with pytest.raises(CatalogueError, match="timed out"):
            collect_catalogue(project, timeout_s=timeout_s)

        assert pid_file.is_file()
        grandchild_pid = int(pid_file.read_text(encoding="utf-8").strip())
        assert _has_exited(grandchild_pid)
    finally:
        if grandchild_pid is not None and _is_process_alive(grandchild_pid):
            if sys.platform != "win32":
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    os.kill(grandchild_pid, signal.SIGKILL)
            else:
                with contextlib.suppress(OSError):
                    os.kill(grandchild_pid, signal.SIGTERM)


def _has_exited(pid: int, *, timeout: float = 10.0) -> bool:
    # SIGKILL and job termination are delivered asynchronously, so a killed process can
    # still be running for a moment after the tree was ended.
    deadline = time.monotonic() + timeout
    gate = threading.Event()
    while _is_process_alive(pid):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        gate.wait(min(0.02, remaining))
    return True


def _write_helper_spawning_case(project: Path, pid_file: Path, *, detached: bool) -> None:
    helper_code = (
        "import os, pathlib, sys, time\n"
        "p = pathlib.Path(sys.argv[1])\n"
        "tmp = p.with_suffix('.tmp')\n"
        "tmp.write_text(str(os.getpid()), encoding='utf-8')\n"
        "os.replace(tmp, p)\n"
        "time.sleep(120)\n"
    )
    detach_lines = (
        "if sys.platform == 'win32':\n"
        "    _KWARGS['creationflags'] = subprocess.CREATE_NEW_PROCESS_GROUP\n"
        "else:\n"
        "    _KWARGS['start_new_session'] = True\n"
        if detached
        else ""
    )
    # The helper inherits the collector's stdout pipe and keeps it open after collection ends.
    _write_case(
        project,
        "workflows/sales/checkout/test_leaves_helper.py",
        "import os\n"
        "import pathlib\n"
        "import subprocess\n"
        "import sys\n"
        "import time\n"
        "import pytest\n\n"
        f"_PID_FILE = pathlib.Path({str(pid_file)!r})\n"
        f"_HELPER = {helper_code!r}\n"
        "_KWARGS = {'stdin': subprocess.DEVNULL}\n"
        f"{detach_lines}"
        "subprocess.Popen([sys.executable, '-c', _HELPER, str(_PID_FILE)], **_KWARGS)\n"
        "_deadline = time.monotonic() + 20\n"
        "while not _PID_FILE.exists() and time.monotonic() < _deadline:\n"
        "    time.sleep(0.05)\n\n"
        '@pytest.mark.case_id("CHK-1")\n'
        "def test_checkout():\n"
        "    assert True\n",
    )


@pytest.mark.parametrize("detached", [False, True], ids=["same-group", "detached"])
def test_collect_catalogue_returns_when_a_helper_keeps_the_output_pipe_open(
    tmp_path: Path, detached: bool
) -> None:
    project = _make_project(tmp_path / "project")
    pid_file = tmp_path / "helper.pid"
    _write_helper_spawning_case(project, pid_file, detached=detached)

    outcome: list[object] = []

    def _collect() -> None:
        try:
            outcome.append(collect_catalogue(project, timeout_s=60.0))
        except BaseException as exc:
            outcome.append(exc)

    collector = threading.Thread(target=_collect, daemon=True)
    helper_pid: int | None = None
    try:
        collector.start()
        collector.join(timeout=45.0)
        assert not collector.is_alive(), "collect_catalogue did not return"
        assert len(outcome) == 1
        entries = outcome[0]
        assert isinstance(entries, list), entries
        assert [entry.case_id for entry in entries] == ["CHK-1"]
        helper_pid = int(pid_file.read_text(encoding="utf-8").strip())
        if not detached:
            assert _has_exited(helper_pid)
    finally:
        if helper_pid is None and pid_file.is_file():
            helper_pid = int(pid_file.read_text(encoding="utf-8").strip())
        if helper_pid is not None and _is_process_alive(helper_pid):
            if sys.platform != "win32":
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    os.kill(helper_pid, signal.SIGKILL)
            else:
                with contextlib.suppress(OSError):
                    os.kill(helper_pid, signal.SIGTERM)
