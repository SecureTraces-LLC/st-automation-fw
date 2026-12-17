from __future__ import annotations

import os
import shutil
import signal
import subprocess
import sys
from contextlib import suppress
from importlib.resources import files
from pathlib import Path

import pytest
from dotenv import dotenv_values

from sta_fw.processes import ProcessTree
from sta_fw.publish import COMPLETE_FILENAME, RUN_JSON_FILENAME
from sta_fw.published_run import PublishedRun

EXAMPLE = Path(__file__).resolve().parents[2] / "example"
_RUN_TIMEOUT = 180
_STOP_TIMEOUT = 30
_CLI_ENTRYPOINT = """\
import signal
from sta_fw.cli import main

if hasattr(signal, "SIGBREAK"):
    signal.signal(signal.SIGBREAK, signal.default_int_handler)
raise SystemExit(main())
"""

pytestmark = pytest.mark.integration
_RUN_LEFTOVERS = {"__pycache__", ".pytest_cache"}


@pytest.mark.parametrize(
    "name", ["start.sh", "start.cmd", ".gitignore", "docs/guide.md", "docs/running.md"]
)
def test_the_example_keeps_shared_template_files(name: str) -> None:
    template = files("sta_fw").joinpath("template", name)

    assert (EXAMPLE / name).read_bytes() == template.read_bytes()


def test_a_direct_pytest_run_in_the_example_writes_nothing_into_it(tmp_path: Path) -> None:
    copy = tmp_path / "example"
    shutil.copytree(
        EXAMPLE,
        copy,
        ignore=shutil.ignore_patterns(".env", ".venv", "__pycache__", ".pytest_cache"),
    )
    environ = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("PYTEST_") and key != "PYTHONDONTWRITEBYTECODE"
    }
    environ["STA_FW_WORK_FOLDER"] = str(tmp_path / "work")
    environ["STA_FW_OUTPUT_FOLDER"] = str(tmp_path / "output")

    # Collects every case and runs none, so no practice site is reached.
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-k", "no_such_case"],
        cwd=copy,
        env=environ,
        capture_output=True,
        text=True,
        timeout=_RUN_TIMEOUT,
        check=False,
    )

    assert result.returncode == pytest.ExitCode.NO_TESTS_COLLECTED, result.stdout + result.stderr
    assert "deselected" in result.stdout
    assert [path for path in copy.rglob("*") if path.name in _RUN_LEFTOVERS] == []


@pytest.mark.browser
@pytest.mark.network
@pytest.mark.skipif(
    os.environ.get("STA_FW_NETWORK_TESTS") != "1",
    reason="Set STA_FW_NETWORK_TESTS=1 to run against the public practice sites",
)
def test_example_smoke_suite_publishes_a_complete_run(tmp_path: Path) -> None:
    log = tmp_path / "sta-fw.log"
    command = [
        sys.executable,
        "-B",
        "-c",
        _CLI_ENTRYPOINT,
        "run",
        "--suite",
        "smoke",
        "--env",
        "public",
    ]
    with (
        log.open("wb") as stream,
        ProcessTree.start(
            command,
            cwd=EXAMPLE,
            env={**os.environ, **_public_credentials()},
            stdout=stream,
        ) as cli,
    ):
        exit_code = _wait_for_cli(cli, log)

    assert exit_code == 0, log.read_text(encoding="utf-8", errors="replace")
    output = Path(os.environ["STA_FW_OUTPUT_FOLDER"])
    (manifest,) = output.glob(f"*/runs/*/*/{RUN_JSON_FILENAME}")
    assert manifest.with_name(COMPLETE_FILENAME).is_file()
    snapshot = PublishedRun.model_validate_json(manifest.read_bytes())
    assert snapshot.schema_version == 2
    assert snapshot.run.state == "passed"
    assert snapshot.run.environment == "public"
    assert snapshot.run.selection == "Smoke"
    assert sorted((case.case_id, case.variant_id) for case in snapshot.results) == [
        ("AUTH-1", ""),
        ("AUTH-2", ""),
        ("AUTH-3", ""),
        ("POST-1", ""),
        ("POST-2", ""),
        ("POST-3", "first-post"),
        ("POST-3", "second-post"),
    ]
    assert all(case.status == "passed" for case in snapshot.results)


def _wait_for_cli(cli: ProcessTree, log: Path) -> int:
    try:
        return cli.wait(timeout=_RUN_TIMEOUT)
    except subprocess.TimeoutExpired:
        with suppress(OSError):
            if sys.platform == "win32":
                os.kill(cli.pid, signal.CTRL_BREAK_EVENT)
            else:
                os.kill(cli.pid, signal.SIGINT)
        try:
            cli.wait(timeout=_STOP_TIMEOUT)
        except subprocess.TimeoutExpired:
            cli.kill_tree()
        pytest.fail(
            f"sta-fw did not finish within {_RUN_TIMEOUT}s\n"
            f"{log.read_text(encoding='utf-8', errors='replace')}"
        )
    finally:
        cli.kill_leftovers()


def _public_credentials() -> dict[str, str]:
    values = dotenv_values(EXAMPLE / ".env.example", interpolate=False)
    return {name: value for name, value in values.items() if value}
