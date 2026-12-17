from __future__ import annotations

import contextlib
import json
import os
import signal
import subprocess
import sys
import time
from collections.abc import Iterator, Sequence
from pathlib import Path

import pytest

from sta_fw.config import load_project
from sta_fw.database import connect_readonly, database_path
from sta_fw.folders import resolve_folders

pytestmark = pytest.mark.integration
# Only a guard against a hung command: a run starts several Python processes, which can take
# minutes in all on a loaded Windows machine.
_TIMEOUT = 180
_CLI = [sys.executable, "-B", "-m", "sta_fw.cli"]


def _call(project: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603
        [*_CLI, *args, "--project", str(project)],
        capture_output=True,
        text=True,
        timeout=_TIMEOUT,
        check=False,
    )


@pytest.fixture
def cli_project(tmp_path: Path) -> Path:
    project = tmp_path / "project"
    for folder in ("environments", "suites", "workflows/orders/checkout"):
        (project / folder).mkdir(parents=True)
    (project / "automation.yaml").write_text(
        "name: CLI Example\nparallel_limit: 1\nallure_report: false\n", encoding="utf-8"
    )
    for env in ("qa", "prod"):
        (project / "environments" / f"{env}.yaml").write_text(
            f"production: {str(env == 'prod').lower()}\napps: {{}}\n", encoding="utf-8"
        )
    (project / "suites/smoke.yaml").write_text("name: Smoke\ninclude: [orders]\n", encoding="utf-8")
    (project / "workflows/orders/checkout/test_order.py").write_text(
        'import pytest\n\n@pytest.mark.case_id("ORD-1")\ndef test_order():\n    assert True\n',
        encoding="utf-8",
    )
    return project


def _case_file(project: Path) -> Path:
    return project / "workflows/orders/checkout/test_order.py"


def _published_runs() -> list[Path]:
    return list(Path(os.environ["STA_FW_OUTPUT_FOLDER"]).glob("*/runs/*/*/run.json"))


@pytest.mark.parametrize("fails", [False, True], ids=["passed", "failed"])
def test_run_records_progress_and_publishes(cli_project: Path, fails: bool) -> None:
    case_file = _case_file(cli_project)
    if fails:
        source = case_file.read_text(encoding="utf-8")
        case_file.write_text(source.replace("assert True", "assert False"), encoding="utf-8")

    result = _call(cli_project, "run", "--suite", "smoke", "--env", "qa", "--parallel", "2")

    outcome = "failed" if fails else "passed"
    assert result.returncode == int(fails), result.stdout + result.stderr
    assert f"ORD-1 {outcome}" in result.stdout
    assert outcome in result.stdout.splitlines()[-1]
    assert "Publication: published" in result.stdout.splitlines()[-1]
    (published,) = _published_runs()
    assert (published.parent / "COMPLETE").is_file()
    assert (published.parent / "report.html").is_file()
    payload = json.loads(published.read_bytes())
    assert payload["run"]["state"] == outcome
    assert payload["run"]["selection"] == "Smoke"
    assert payload["run"]["parallel_limit"] == 2
    with contextlib.closing(
        connect_readonly(database_path(Path(os.environ["STA_FW_WORK_FOLDER"])))
    ) as conn:
        row = conn.execute("SELECT state, publish_state FROM runs").fetchone()
        assert tuple(row) == (outcome, "published")


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (["--suite", "unknown", "--env", "qa"], "Unknown suite"),
        (["--suite", "smoke", "--env", "unknown"], "Unknown environment"),
        (["--suite", "smoke", "--env", "qa", "--parallel", "0"], "Parallel limit"),
        (["--suite", "smoke"], "--env"),
        (["--suite", "smoke", "--env", "prod"], "production environment"),
    ],
    ids=["suite", "environment", "parallel", "usage", "production"],
)
def test_run_refuses_invalid_requests(cli_project: Path, args: list[str], message: str) -> None:
    result = _call(cli_project, "run", *args)

    assert result.returncode == 2
    assert message in result.stderr
    assert not _published_runs()


def test_missing_secrets_block_a_run(cli_project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app = cli_project / "apps" / "shop"
    app.mkdir(parents=True)
    (app / "actions.py").write_text(
        "from sta_fw import App\n\nclass Shop(App):\n    pass\n", encoding="utf-8"
    )
    for env in ("qa", "prod"):
        (cli_project / "environments" / f"{env}.yaml").write_text(
            "apps:\n  shop:\n    secrets: [CLI_EXAMPLE_TOKEN]\n", encoding="utf-8"
        )
    monkeypatch.delenv("CLI_EXAMPLE_TOKEN", raising=False)

    result = _call(cli_project, "run", "--suite", "smoke", "--env", "qa")

    assert result.returncode == 2
    assert "Missing secrets for qa: CLI_EXAMPLE_TOKEN" in result.stderr
    assert not _published_runs()


def test_collection_error_refuses_run(cli_project: Path) -> None:
    _case_file(cli_project).write_text("def invalid(\n", encoding="utf-8")

    result = _call(cli_project, "run", "--suite", "smoke", "--env", "qa")

    assert result.returncode == 2
    assert "Collection failed" in result.stderr
    assert not _published_runs()


def test_run_accepts_selection_file(cli_project: Path, tmp_path: Path) -> None:
    selection = tmp_path / "selection.json"
    selection.write_text('[{"case_id":"ORD-1","variant_id":""}]', encoding="utf-8")
    result = _call(cli_project, "run", f"--selection={selection}", "--env", "qa")

    assert result.returncode == 0, result.stdout + result.stderr
    assert "ORD-1 passed" in result.stdout


@contextlib.contextmanager
def _active_cli(project: Path, *args: str) -> Iterator[subprocess.Popen[str]]:
    with subprocess.Popen(  # noqa: S603
        [*_CLI, *args, "--project", str(project)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    ) as process:
        try:
            yield process
        finally:
            if process.poll() is None:
                process.kill()
                process.communicate(timeout=_TIMEOUT)


def _wait_for_case(process: subprocess.Popen[str], ready: Path) -> None:
    deadline = time.monotonic() + _TIMEOUT
    while not ready.is_file():
        if process.poll() is not None:
            pytest.fail(f"Run exited before the case started: {process.communicate()}")
        if time.monotonic() >= deadline:
            pytest.fail("The case did not start")
        time.sleep(0.05)


def _write_waiting_case(project: Path, ready: Path, release: Path) -> None:
    _case_file(project).write_text(
        "import time\nfrom pathlib import Path\nimport pytest\n\n"
        '@pytest.mark.case_id("ORD-1")\n'
        "def test_waiting_for_release():\n"
        f"    Path({str(ready)!r}).touch()\n"
        "    end = time.monotonic() + 60\n"
        f"    while not Path({str(release)!r}).is_file():\n"
        "        assert time.monotonic() < end\n"
        "        time.sleep(0.05)\n",
        encoding="utf-8",
    )


_RUN_ARGS: Sequence[str] = ("run", "--suite", "smoke", "--env", "qa")


def test_second_cli_run_reports_lock(cli_project: Path, tmp_path: Path) -> None:
    ready, release = tmp_path / "ready", tmp_path / "release"
    _write_waiting_case(cli_project, ready, release)
    with _active_cli(cli_project, *_RUN_ARGS) as first:
        try:
            _wait_for_case(first, ready)
            second = _call(cli_project, *_RUN_ARGS)
            assert second.returncode == 2
            assert "A run is already in progress" in second.stderr
        finally:
            release.touch()
        stdout, stderr = first.communicate(timeout=_TIMEOUT)
        assert first.returncode == 0, stdout + stderr
    assert len(_published_runs()) == 1


@pytest.mark.skipif(sys.platform == "win32", reason="uses POSIX SIGINT to simulate Ctrl+C")
def test_interrupt_stops_and_publishes(cli_project: Path, tmp_path: Path) -> None:
    ready, release = tmp_path / "ready", tmp_path / "release"
    _write_waiting_case(cli_project, ready, release)
    with _active_cli(cli_project, *_RUN_ARGS) as process:
        try:
            _wait_for_case(process, ready)
            process.send_signal(signal.SIGINT)
            stdout, stderr = process.communicate(timeout=_TIMEOUT)
        finally:
            release.touch()
        assert process.returncode == 130, stdout + stderr
        assert "ORD-1 stopped" in stdout
    (published,) = _published_runs()
    assert json.loads(published.read_bytes())["run"]["state"] == "stopped"


@pytest.mark.skipif(sys.platform == "win32", reason="SIGHUP and SIGTERM are POSIX signals")
@pytest.mark.parametrize(
    "signals",
    [("SIGTERM",), ("SIGHUP",), ("SIGTERM", "SIGINT", "SIGHUP")],
    ids=["terminated", "terminal-closed", "more-signals-while-stopping"],
)
def test_a_stop_signal_stops_publishes_and_backs_up_like_ctrl_c(
    cli_project: Path, tmp_path: Path, signals: tuple[str, ...]
) -> None:
    ready, release = tmp_path / "ready", tmp_path / "release"
    _write_waiting_case(cli_project, ready, release)
    with _active_cli(cli_project, *_RUN_ARGS) as process:
        try:
            _wait_for_case(process, ready)
            for name in signals:
                process.send_signal(getattr(signal, name))
            stdout, stderr = process.communicate(timeout=_TIMEOUT)
        finally:
            release.touch()
        assert process.returncode == 130, stdout + stderr
        assert "ORD-1 stopped" in stdout
    (published,) = _published_runs()
    assert json.loads(published.read_bytes())["run"]["state"] == "stopped"
    assert list(Path(os.environ["STA_FW_OUTPUT_FOLDER"]).rglob("backups/*.sqlite"))


# Runs in a console of its own, so the Ctrl+C it sends to that console reaches only the CLI it
# started there; it ignores the event itself.
_CTRL_C_HELPER = """\
import json, os, signal, subprocess, sys, time
from pathlib import Path

command, ready, output, result = json.loads(sys.argv[1])
with open(output, "wb") as stream:
    cli = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=stream, stderr=stream)
    deadline = time.monotonic() + 120
    while not Path(ready).is_file() and cli.poll() is None and time.monotonic() < deadline:
        time.sleep(0.05)
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    os.kill(0, signal.CTRL_C_EVENT)
    try:
        code = cli.wait(timeout=120)
    except subprocess.TimeoutExpired:
        cli.kill()
        code = "timed out"
Path(result).write_text(str(code), encoding="utf-8")
"""


@pytest.mark.windows
@pytest.mark.skipif(sys.platform != "win32", reason="sends a Windows console Ctrl+C event")
def test_windows_ctrl_c_stops_and_publishes(cli_project: Path, tmp_path: Path) -> None:
    ready, release = tmp_path / "ready", tmp_path / "release"
    output, result = tmp_path / "cli.log", tmp_path / "exit-code"
    _write_waiting_case(cli_project, ready, release)
    command = [*_CLI, *_RUN_ARGS, "--project", str(cli_project)]
    helper_command = [
        sys.executable,
        "-c",
        _CTRL_C_HELPER,
        json.dumps([command, str(ready), str(output), str(result)]),
    ]
    if sys.platform != "win32":
        pytest.skip("sends a Windows console Ctrl+C event")
    startupinfo = subprocess.STARTUPINFO()
    startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    startupinfo.wShowWindow = 0
    try:
        helper = subprocess.run(  # noqa: S603
            helper_command,
            creationflags=subprocess.CREATE_NEW_CONSOLE,
            startupinfo=startupinfo,
            timeout=_TIMEOUT,
            check=False,
        )
    finally:
        release.touch()

    log = output.read_text(encoding="utf-8", errors="replace")
    assert helper.returncode == 0, log
    assert result.read_text(encoding="utf-8") == "130", log
    assert "ORD-1 stopped" in log
    (published,) = _published_runs()
    assert json.loads(published.read_bytes())["run"]["state"] == "stopped"


def test_catalogue_lists_apps_and_their_public_actions(cli_project: Path) -> None:
    for app, title in (("shop", "Store front."), ("warehouse", "Fulfilment.")):
        folder = cli_project / "apps" / app
        folder.mkdir(parents=True)
        (folder / "actions.py").write_text(
            f"from sta_fw import App\nclass Example(App):\n    {title!r}\n"
            '    def lookup(self):\n        """Find the order."""\n'
            '    def _private(self):\n        """An internal method."""\n',
            encoding="utf-8",
        )
    for env in ("qa", "prod"):
        (cli_project / "environments" / f"{env}.yaml").write_text(
            "apps: {shop: {}, warehouse: {}}\n", encoding="utf-8"
        )

    result = _call(cli_project, "catalogue")

    assert result.returncode == 0, result.stderr
    assert "shop" in result.stdout
    assert "Store front." in result.stdout
    assert "warehouse" in result.stdout
    assert "Fulfilment." in result.stdout
    assert result.stdout.count("lookup") == result.stdout.count("Find the order.") == 2
    assert "_private" not in result.stdout
    assert "secret(" not in result.stdout


def test_run_restores_history_before_recording(
    cli_project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = _call(cli_project, *_RUN_ARGS)
    assert first.returncode == 0, first.stderr
    fresh_work = tmp_path / "fresh work"
    monkeypatch.setenv("STA_FW_WORK_FOLDER", str(fresh_work))

    second = _call(cli_project, *_RUN_ARGS)

    assert second.returncode == 0, second.stderr
    with contextlib.closing(connect_readonly(database_path(fresh_work))) as conn:
        assert conn.execute("SELECT COUNT(*) FROM runs WHERE state = 'passed'").fetchone()[0] == 2


def test_run_refuses_unusable_backup_without_creating_history(cli_project: Path) -> None:
    folders = resolve_folders(load_project(cli_project))
    backups = folders.output / "backups"
    backups.mkdir(parents=True)
    (backups / "tester_HOST.sqlite").write_bytes(b"damaged backup")

    result = _call(cli_project, *_RUN_ARGS)

    assert result.returncode == 2
    assert "No usable database backup" in result.stderr
    assert not database_path(folders.work).exists()
    assert not _published_runs()


@pytest.mark.parametrize("use_selection", [False, True], ids=["suite", "selection"])
def test_run_refuses_variant_containing_other_environment_secret(
    cli_project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, use_selection: bool
) -> None:
    probe = "foreign-environment-variant-probe"
    monkeypatch.setenv("CLI_PROD_TOKEN", probe)
    app = cli_project / "apps/shop"
    app.mkdir(parents=True)
    (app / "actions.py").write_text("from sta_fw import App\nclass Shop(App): pass\n")
    (cli_project / "environments/qa.yaml").write_text("apps: {shop: {}}\n")
    (cli_project / "environments/prod.yaml").write_text(
        "production: true\napps: {shop: {secrets: [CLI_PROD_TOKEN]}}\n"
    )
    _case_file(cli_project).write_text(
        'import pytest\n@pytest.mark.case_id("ORD-1")\n'
        f'@pytest.mark.parametrize("value", [1], ids=[{probe!r}])\n'
        "def test_order(value):\n    assert value == 1\n"
    )
    selection = tmp_path / "selection.json"
    selection.write_text(json.dumps([{"case_id": "ORD-1", "variant_id": probe}]))
    args = ["--selection", str(selection)] if use_selection else ["--suite", "smoke"]

    result = _call(cli_project, "run", "--env", "qa", *args)

    assert result.returncode == 2
    assert "parametrized variant id contains a secret value" in result.stderr
    assert "ORD-1" in result.stderr
    assert probe not in result.stderr + result.stdout
    assert not database_path(Path(os.environ["STA_FW_WORK_FOLDER"])).exists()
    assert not _published_runs()


@pytest.mark.parametrize("collecting", [True, False], ids=["collection", "handoff"])
def test_second_run_refused_during_collection_or_before_pytest_takes_ownership(
    cli_project: Path, tmp_path: Path, collecting: bool
) -> None:
    ready, release = tmp_path / "ready", tmp_path / "release"
    (cli_project / "conftest.py").write_text(
        "import sys\nimport time\nfrom pathlib import Path\n"
        f"ready = Path({str(ready)!r})\nrelease = Path({str(release)!r})\n"
        f"if {'--collect-only' if collecting else '--run-id'!r} in sys.argv:\n"
        "    try:\n        ready.open('x').close()\n"
        "    except FileExistsError:\n        pass\n"
        "    else:\n        end = time.monotonic() + 60\n"
        "        while not release.exists():\n"
        "            assert time.monotonic() < end\n"
        "            time.sleep(0.05)\n"
    )
    with _active_cli(cli_project, *_RUN_ARGS) as first:
        try:
            _wait_for_case(first, ready)
            second = _call(cli_project, *_RUN_ARGS)
            assert second.returncode == 2
            assert "A run is already in progress" in second.stderr
        finally:
            release.touch()
        stdout, stderr = first.communicate(timeout=_TIMEOUT)
        assert first.returncode == 0, stdout + stderr


def test_unknown_environment_is_not_echoed(cli_project: Path) -> None:
    supplied = "unknown-private-environment-probe"
    result = _call(cli_project, "run", "--suite", "smoke", "--env", supplied)

    assert result.returncode == 2
    assert "available environments: prod, qa" in result.stderr
    assert supplied not in result.stdout + result.stderr


def test_closed_stdout_stops_and_finalises_the_run(cli_project: Path, tmp_path: Path) -> None:
    ready, release = tmp_path / "ready", tmp_path / "release"
    _write_waiting_case(cli_project, ready, release)
    with _active_cli(cli_project, *_RUN_ARGS) as process:
        assert process.stdout is not None
        process.stdout.close()
        try:
            process.wait(timeout=_TIMEOUT)
        finally:
            release.touch()
        assert process.returncode == 1
    (published,) = _published_runs()
    assert json.loads(published.read_bytes())["run"]["state"] == "stopped"


def test_started_error_outcome_exits_one(cli_project: Path) -> None:
    _case_file(cli_project).write_text(
        'import pytest\n@pytest.mark.case_id("ORD-1")\n@pytest.mark.skip\ndef test_order(): pass\n'
    )
    result = _call(cli_project, *_RUN_ARGS)

    assert result.returncode == 1, result.stdout + result.stderr
    assert "Every case was skipped" in result.stdout
    (published,) = _published_runs()
    assert json.loads(published.read_bytes())["run"]["state"] == "error"


def test_run_summarises_the_publication_failure(
    cli_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("STA_FW_OUTPUT_FOLDER", str(cli_project / "forbidden-output"))
    result = _call(cli_project, *_RUN_ARGS)

    assert result.returncode == 0, result.stdout + result.stderr
    *_, final, backup = result.stdout.splitlines()
    assert "not published" in final
    assert "Output folder is not available for publishing" in final
    # pytest's plugin made the backup; its note comes from the run history.
    assert backup == "Backup skipped: Output folder must not be inside the project folder"
    assert not (cli_project / "forbidden-output").exists()


def _catalogue_app(project: Path, source: str) -> None:
    app = project / "apps/shop"
    app.mkdir(parents=True)
    (app / "actions.py").write_text("from sta_fw import App\n" + source, encoding="utf-8")
    for env in ("qa", "prod"):
        (project / f"environments/{env}.yaml").write_text("apps: {shop: {}}\n")


def test_action_catalogue_refuses_oversized_listing(cli_project: Path) -> None:
    _catalogue_app(cli_project, 'class Shop(App):\n    __doc__ = "x" * 5_000_001\n')

    result = _call(cli_project, "catalogue")

    assert result.returncode == 2
    assert "exceeds the" in result.stderr
    assert "size limit" in result.stderr
    assert not result.stdout


def test_action_catalogue_ends_the_import_helpers(cli_project: Path, tmp_path: Path) -> None:
    started, finished = tmp_path / "helper started", tmp_path / "helper finished"
    helper = (
        f"from pathlib import Path\nPath({str(started)!r}).touch()\n"
        f"import time\ntime.sleep(10)\nPath({str(finished)!r}).touch()\n"
    )
    _catalogue_app(
        cli_project,
        "import subprocess, sys, time\nfrom pathlib import Path\n"
        f"subprocess.Popen([sys.executable, '-c', {helper!r}])\n"
        "deadline = time.monotonic() + 20\n"
        f"while not Path({str(started)!r}).exists():\n"
        "    assert time.monotonic() < deadline\n    time.sleep(0.05)\n"
        "class Shop(App):\n    def lookup(self):\n        '''Lookup an order.''';\n",
    )

    result = _call(cli_project, "catalogue")

    assert result.returncode == 0, result.stderr
    assert "lookup()" in result.stdout
    assert started.is_file()
    assert not finished.exists()
