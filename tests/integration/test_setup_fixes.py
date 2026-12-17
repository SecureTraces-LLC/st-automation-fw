from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from sta_fw.setup_checks import check_allure_tools

pytestmark = pytest.mark.integration


@pytest.mark.skipif(sys.platform == "win32", reason="exercises the POSIX shell command")
def test_failed_bun_download_never_calls_bash(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    curl = bin_dir / "curl"
    curl.write_text(
        '#!/bin/sh\nwhile [ "$#" -gt 0 ]; do\n'
        '  if [ "$1" = -o ]; then printf partial > "$2"; exit 22; fi\n'
        "  shift\ndone\nprintf partial\nexit 22\n",
        encoding="utf-8",
    )
    bash = bin_dir / "bash"
    bash.write_text("#!/bin/sh\nprintf ran > bash-called\n", encoding="utf-8")
    for command in (curl, bash):
        command.chmod(0o700)
    env = {"PATH": str(bin_dir), "BUN_INSTALL": str(tmp_path / "bun")}
    bun, _ = check_allure_tools(
        True, environ=env, which=lambda name: str(curl) if name == "unzip" else None
    )
    assert bun.install is not None
    outcome = subprocess.run(  # noqa: S603
        bun.install.argv,
        cwd=tmp_path,
        env=env,
        check=False,
        timeout=5,
    )
    assert not (tmp_path / "bash-called").exists()
    assert outcome.returncode == 22


def test_install_lock_refuses_second_process(installer_project_root: Path) -> None:
    code = """
import io, sys, time
from pathlib import Path
from sta_fw import setup_fixes
from sta_fw.setup_checks import CheckResult, InstallFix

root = Path(sys.argv[1])
attempt = sys.argv[2]
fix = InstallFix('Bun', 'Fake Bun', ('never-executed',))

def checks(*args, **kwargs):
    (root / f'check-{attempt}').touch()
    return [CheckResult('Bun', 'warning', 'Missing', install=fix)]

setup_fixes.check_allure_tools = checks

class Installer:
    stdout = io.BytesIO()
    def wait(self, timeout):
        if attempt == 'first':
            deadline = time.monotonic() + 10
            while not (root / 'release').exists() and time.monotonic() < deadline:
                time.sleep(0.02)
        return 0
    def kill_tree(self): pass
    def kill_leftovers(self): pass
    def close(self, **kwargs): pass

def start(*args, **kwargs):
    (root / attempt).touch()
    return Installer()

setup_fixes.ProcessTree.start = start
result = setup_fixes.run_install_fix(fix, root, lambda text: None)
print(result or 'completed')
"""
    env = {**os.environ, "BUN_INSTALL": str(installer_project_root / "bun")}
    args = [sys.executable, "-c", code, str(installer_project_root)]
    with subprocess.Popen(  # noqa: S603
        [*args, "first"], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
    ) as first:
        try:
            # A hang guard only: under full parallel load on Windows, starting Python and importing
            # sta_fw takes several seconds.
            deadline = time.monotonic() + 60
            while not (installer_project_root / "first").exists() and first.poll() is None:
                if time.monotonic() >= deadline:
                    pytest.fail("First fake installer did not start")
                time.sleep(0.02)
            assert (installer_project_root / "first").exists()
            second = subprocess.run(  # noqa: S603
                [*args, "second"], env=env, capture_output=True, text=True, timeout=60, check=True
            )
            assert not (installer_project_root / "second").exists()
            assert not (installer_project_root / "check-second").exists()
            assert "already running" in second.stdout
        finally:
            (installer_project_root / "release").touch()
            output, errors = first.communicate(timeout=60)
    assert first.returncode == 0, errors
    assert output.strip() == "completed"
