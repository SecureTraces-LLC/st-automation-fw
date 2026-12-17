from __future__ import annotations

import os
import shutil
import subprocess
import sys
import zipfile
from importlib.metadata import version
from pathlib import Path

import pytest

pytestmark = pytest.mark.integration

REPO_ROOT = Path(__file__).resolve().parents[2]

# Only what uv, Python and a browser-free pytest need. The rest of the parent environment can hold
# credentials, which pytest would print with --showlocals if a step failed.
_ENV_ALLOWLIST = (
    "PATH",
    "PATHEXT",
    "SYSTEMROOT",
    "SYSTEMDRIVE",
    "WINDIR",
    "COMSPEC",
    "TEMP",
    "TMP",
    "TMPDIR",
    "HOME",
    "USERPROFILE",
    "APPDATA",
    "LOCALAPPDATA",
    "LANG",
    "LC_ALL",
    "XDG_CACHE_HOME",
    "XDG_DATA_HOME",
    "UV_CACHE_DIR",
    "UV_OFFLINE",
    "UV_PYTHON_INSTALL_DIR",
)


def _child_env() -> dict[str, str]:
    return {key: os.environ[key] for key in _ENV_ALLOWLIST if key in os.environ}


def _run(cmd: list[str], *, cwd: Path | None = None) -> str:
    result = subprocess.run(  # noqa: S603
        cmd,
        check=False,
        capture_output=True,
        text=True,
        env=_child_env(),
        cwd=cwd,
    )
    assert result.returncode == 0, f"{cmd[1:3]} failed:\n{result.stdout}\n{result.stderr}"
    return result.stdout


def test_installed_wheel_loads_pytest_plugin(tmp_path: Path) -> None:
    uv = shutil.which("uv")
    assert uv is not None, "uv executable not found on PATH"
    expected_version = version("st-automation-fw")

    dist_dir = tmp_path / "dist"
    _run([uv, "build", "--wheel", "--out-dir", str(dist_dir), str(REPO_ROOT)])
    wheels = list(dist_dir.glob("*.whl"))
    assert len(wheels) == 1
    wheel = wheels[0]
    with zipfile.ZipFile(wheel) as archive:
        names = set(archive.namelist())
    assert "sta_fw/py.typed" in names
    assert "sta_fw/cleanup.py" in names
    assert "sta_fw/cleanup_claims.py" in names
    assert "sta_fw/setup_fixes.py" in names
    assert "sta_fw/dashboard/history_page.py" in names
    assert "sta_fw/dashboard/history_store.py" in names
    assert "sta_fw/dashboard/run_summary.py" in names
    assert "sta_fw/schema/0001_initial.sql" in names
    assert "sta_fw/schema/0002_publishing.sql" in names
    assert "sta_fw/schema/0003_allure_report.sql" in names
    assert "sta_fw/reports/report.html.j2" in names
    assert {
        "sta_fw/template/automation.yaml",
        "sta_fw/template/.env.example",
        "sta_fw/template/.gitignore",
        "sta_fw/template/.python-version",
        "sta_fw/template/.agents/agent.start.md",
        "sta_fw/template/docs/guide.md",
        "sta_fw/template/docs/running.md",
        "sta_fw/template/pyproject.toml.tmpl",
        "sta_fw/template/start.cmd",
        "sta_fw/template/start.sh",
        "sta_fw/template/workflows/service/health/test_health.py.tmpl",
    } <= names

    venv = tmp_path / "venv"
    _run([uv, "venv", "--python", "3.15", str(venv)])
    venv_python = (
        venv / "Scripts" / "python.exe" if sys.platform == "win32" else venv / "bin" / "python"
    )

    # Constraints from uv.lock pin the transitive dependencies; --locked fails on a stale lock.
    constraints = tmp_path / "constraints.txt"
    _run(
        [
            uv,
            "export",
            "--locked",
            "--no-dev",
            "--no-emit-project",
            "--no-hashes",
            "--output-file",
            str(constraints),
        ],
        cwd=REPO_ROOT,
    )
    _run([uv, "pip", "install", "--python", str(venv_python), "-c", str(constraints), str(wheel)])

    project = tmp_path / "project"
    project.mkdir()
    (project / "test_one.py").write_text("def test_one() -> None:\n    pass\n", encoding="utf-8")

    # -I keeps the checkout and PYTHONPATH off sys.path, so the plugin can only come from the wheel.
    plugin_file = _run(
        [str(venv_python), "-I", "-c", "import sta_fw.plugin; print(sta_fw.plugin.__file__)"],
        cwd=project,
    )
    assert Path(plugin_file.strip()).resolve().is_relative_to(venv.resolve())

    # Without -q, so pytest prints the plugin's report header.
    output = _run(
        [
            str(venv_python),
            "-I",
            "-m",
            "pytest",
            "-W",
            "error",
            "-p",
            "no:cacheprovider",
            str(project),
        ],
        cwd=project,
    )

    assert f"\nsta-fw {expected_version}\n" in output
    assert "1 passed" in output
