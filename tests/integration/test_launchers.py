from __future__ import annotations

import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from sta_fw.project_template import create_project

pytestmark = pytest.mark.integration


@pytest.mark.skipif(sys.platform == "win32", reason="requires a POSIX sh")
@pytest.mark.parametrize(
    ("mode", "exit_code", "expected"),
    [
        ("missing-uv", 1, []),
        ("missing-git", 1, []),
        ("stale-lock", 7, ["sync --locked"]),
        (
            "missing-lock",
            0,
            ["lock", "sync --locked", "chromium probe", "run --locked sta-fw dashboard"],
        ),
        ("lock-failed", 9, ["lock"]),
        (
            "chromium-present",
            0,
            ["sync --locked", "chromium probe", "run --locked sta-fw dashboard"],
        ),
        (
            "chromium-missing",
            0,
            [
                "sync --locked",
                "chromium probe",
                "run --locked playwright install chromium",
                "run --locked sta-fw dashboard",
            ],
        ),
        ("probe-failed", 8, ["sync --locked", "chromium probe"]),
    ],
    ids=[
        "missing-uv",
        "missing-git",
        "stale-lock",
        "missing-lock",
        "lock-failed",
        "chromium-present",
        "chromium-missing",
        "probe-failed",
    ],
)
def test_posix_launcher(tmp_path: Path, mode: str, exit_code: int, expected: list[str]) -> None:
    project = tmp_path / "project with !spaces"
    create_project(project)
    lock = project / "uv.lock"
    if mode not in {"missing-lock", "lock-failed"}:
        lock.write_text("existing lock", encoding="utf-8")
    bin_dir = tmp_path / "fake tools"
    bin_dir.mkdir()
    if mode != "missing-git":
        _write_sh_tool(bin_dir / "git", "exit 0\n")
    if mode != "missing-uv":
        _write_sh_tool(
            bin_dir / "uv",
            """
if [ "$PWD" != "$EXPECTED_CWD" ]; then
    exit 99
fi
case "$*" in
    'lock')
        printf '%s\n' 'lock' >> "$UV_CALLS"
        if [ "$MODE" = lock-failed ]; then exit 9; fi
        printf '%s\n' 'generated lock' > uv.lock
        ;;
    'run --locked python -c '*)
        printf '%s\n' 'chromium probe' >> "$UV_CALLS"
        case "$MODE" in
            chromium-missing) exit 3 ;;
            probe-failed) exit 8 ;;
        esac
        ;;
    'sync --locked')
        printf '%s\n' "$*" >> "$UV_CALLS"
        if [ "$MODE" = stale-lock ] || [ ! -f uv.lock ]; then
            printf '%s\n' "uv sync refused the lock ($MODE)" >&2
            exit 7
        fi
        ;;
    *) printf '%s\n' "$*" >> "$UV_CALLS" ;;
esac
exit 0
""",
        )
    sh = shutil.which("sh")
    assert sh is not None
    calls = tmp_path / "uv calls"
    result = subprocess.run(  # noqa: S603
        [sh, str(project / "start.sh")],
        cwd=tmp_path,
        env={
            "PATH": str(bin_dir),
            "UV_CALLS": str(calls),
            "MODE": mode,
            "EXPECTED_CWD": str(project),
        },
        capture_output=True,
        text=True,
        check=False,
        timeout=15,
    )

    assert result.returncode == exit_code, result.stdout + result.stderr
    assert (calls.read_text(encoding="utf-8").splitlines() if calls.is_file() else []) == expected
    if mode == "missing-uv":
        assert "https://astral.sh/uv/install.sh" in result.stderr
    elif mode == "missing-git":
        assert "apt-get install git" in result.stderr
    elif mode == "stale-lock":
        assert "uv sync refused the lock" in result.stderr
    if mode == "missing-lock":
        assert lock.read_text(encoding="utf-8") == "generated lock\n"
    elif mode == "lock-failed":
        assert not lock.exists()
    else:
        assert lock.read_text(encoding="utf-8") == "existing lock"


def _cmd_environment(bin_dir: Path) -> dict[str, str]:
    # A double-clicked start.cmd gets the user's environment, where cmd.exe still looks in the
    # current folder first; the launcher must turn that off itself.
    env = {
        name: value
        for name, value in os.environ.items()
        if name.upper() != "NODEFAULTCURRENTDIRECTORYINEXEPATH"
    }
    env["PATH"] = str(bin_dir)
    # The launcher also looks in uv's and Git's install folders, which hold the real tools on a
    # developer machine.
    for name in ("UV_INSTALL_DIR", "XDG_BIN_HOME", "XDG_DATA_HOME"):
        env.pop(name, None)
    for name in ("USERPROFILE", "LOCALAPPDATA"):
        env[name] = str(bin_dir.parent / "no installed tools")
    return env


def _skip_if_git_is_in_program_files() -> None:
    # Windows gives every process the real ProgramFiles, so a test cannot hide Git installed there.
    if (Path(os.environ["PROGRAMFILES"]) / "Git" / "cmd" / "git.exe").is_file():
        pytest.skip("Git is installed in Program Files")


def _write_sh_tool(path: Path, script: str) -> None:
    path.write_text(f"#!/bin/sh\n{script}", encoding="utf-8")
    path.chmod(0o755)


@pytest.mark.skipif(sys.platform == "win32", reason="requires a POSIX sh and pseudo-terminal")
@pytest.mark.parametrize(
    ("mode", "answer"),
    [
        ("installed", b"y\n"),
        ("already-installed", b"y\n"),
        ("declined", b"n\n"),
        ("empty", b"\n"),
        ("eof", b"\x04"),
        ("non-terminal", b"y\n"),
        ("no-curl", b"y\n"),
        ("curl-failed", b"y\n"),
        ("project-dir", b"y\n"),
        ("relative-dir", b"y\n"),
    ],
)
def test_posix_launcher_offers_to_install_uv(tmp_path: Path, mode: str, answer: bytes) -> None:
    project = tmp_path / "project with ! & spaces"
    create_project(project)
    bin_dir = tmp_path / "fake tools"
    bin_dir.mkdir()
    for name in ("sh", "mktemp", "rm", "cp", "mkdir"):
        tool = shutil.which(name)
        assert tool is not None
        (bin_dir / name).symlink_to(tool)
    _write_sh_tool(bin_dir / "git", "exit 0\n")
    _write_sh_tool(
        tmp_path / "fake uv",
        """
case "$*" in
    lock) printf '%s\n' 'lock' >> "$UV_CALLS"; : > uv.lock ;;
    'run --locked python -c '*) printf '%s\n' 'chromium probe' >> "$UV_CALLS"; exit 3 ;;
    *) printf '%s\n' "$*" >> "$UV_CALLS" ;;
esac
""",
    )
    _write_sh_tool(
        tmp_path / "fake installer",
        """
: > "$INSTALLER_RAN"
mkdir -p "$INSTALL_BIN" && cp "$FAKE_UV" "$INSTALL_BIN/uv"
""",
    )
    if mode != "no-curl":
        _write_sh_tool(
            bin_dir / "curl",
            """
printf '%s\n' "$@" > "$CURL_CALLS"
cp "$FAKE_INSTALLER" "${10}" || exit 1
[ "$MODE" != curl-failed ]
""",
        )

    home = tmp_path / "fake home ! & spaces"
    install_dir = home / ".local" / "bin"
    tmp_dir = tmp_path / "installer temp"
    tmp_dir.mkdir()
    curl_calls = tmp_path / "curl calls"
    uv_calls = tmp_path / "uv calls"
    installer_ran = tmp_path / "installer ran"
    env = {
        "PATH": str(bin_dir),
        "HOME": str(home),
        "TMPDIR": str(tmp_dir),
        "MODE": mode,
        "INSTALL_BIN": str(install_dir),
        "FAKE_INSTALLER": str(tmp_path / "fake installer"),
        "FAKE_UV": str(tmp_path / "fake uv"),
        "INSTALLER_RAN": str(installer_ran),
        "CURL_CALLS": str(curl_calls),
        "UV_CALLS": str(uv_calls),
    }
    if mode in {"project-dir", "relative-dir"}:
        env["UV_INSTALL_DIR"] = str(project / "bin") if mode == "project-dir" else "../relative-bin"
        env["INSTALL_BIN"] = env["UV_INSTALL_DIR"]
    if mode == "already-installed":
        install_dir.mkdir(parents=True)
        shutil.copy(tmp_path / "fake uv", install_dir / "uv")

    result = _run_posix_launcher(project, bin_dir / "sh", env, answer, tty=mode != "non-terminal")

    assert (
        "Install it now with the official installer from releases.astral.sh? [y/N]" in result.stderr
    ) == (mode not in {"non-terminal", "no-curl", "already-installed"})
    assert result.returncode == (0 if mode in {"installed", "already-installed"} else 1), (
        result.stderr
    )
    if mode in {"installed", "already-installed"}:
        assert uv_calls.read_text().splitlines() == [
            "lock",
            "sync --locked",
            "chromium probe",
            "run --locked playwright install chromium",
            "run --locked sta-fw dashboard",
        ]
    else:
        assert "curl -LsSf https://astral.sh/uv/install.sh | sh" in result.stderr
        assert not uv_calls.exists()
        assert not (project / "uv.lock").exists()
    if mode in {"project-dir", "relative-dir"}:
        assert "uv was not found after installation." in result.stderr
    assert installer_ran.exists() == (mode in {"installed", "project-dir", "relative-dir"})
    if mode in {"installed", "curl-failed", "project-dir", "relative-dir"}:
        args = curl_calls.read_text().splitlines()
        assert args[:-1] == [
            "-q",
            "--proto",
            "=https",
            "--proto-redir",
            "=https",
            "--tlsv1.2",
            "-fsSL",
            "https://releases.astral.sh/installers/uv/latest/uv-installer.sh",
            "-o",
        ]
        installer = Path(args[-1])
        assert installer.name == "uv-installer.sh"
        assert installer.parent.parent == tmp_dir
    else:
        assert not curl_calls.exists()
    assert list(tmp_dir.iterdir()) == []


def _run_posix_launcher(
    project: Path, sh: Path, env: dict[str, str], answer: bytes, *, tty: bool
) -> subprocess.CompletedProcess[str]:
    command = [str(sh), str(project / "start.sh")]
    if not tty:
        return subprocess.run(  # noqa: S603
            command,
            cwd=project.parent,
            env=env,
            input=answer.decode("ascii"),
            capture_output=True,
            text=True,
            check=False,
            timeout=15,
        )
    pty = pytest.importorskip("pty")
    master, slave = pty.openpty()
    try:
        os.write(master, answer)
        return subprocess.run(  # noqa: S603
            command,
            cwd=project.parent,
            env=env,
            stdin=slave,
            capture_output=True,
            text=True,
            check=False,
            timeout=15,
        )
    finally:
        os.close(slave)
        os.close(master)


@pytest.mark.windows
@pytest.mark.skipif(sys.platform != "win32", reason="requires native Windows cmd.exe")
@pytest.mark.parametrize("missing", [False, True], ids=["chromium-present", "chromium-missing"])
def test_windows_launcher_handles_spaces(tmp_path: Path, missing: bool) -> None:
    project = tmp_path / "project with !spaces"
    create_project(project)
    lock = project / "uv.lock"
    if not missing:
        lock.write_text("existing lock", encoding="ascii")
    bin_dir = tmp_path / "fake tools"
    bin_dir.mkdir()
    (project / "uv.cmd").write_text("@exit /b 83\n", encoding="ascii")
    (bin_dir / "git.cmd").write_text("@exit /b 0\n", encoding="ascii")
    (bin_dir / "uv.cmd").write_text(
        "@echo off\n"
        'if /i not "%CD%"=="%EXPECTED_CWD%" exit /b 99\n'
        'if "%~3"=="python" goto probe\n'
        'if "%~1"=="lock" (\n'
        "    >uv.lock echo generated lock\n"
        ")\n"
        'if "%~1"=="sync" if not exist uv.lock exit /b 7\n'
        '>>"%UV_CALLS%" echo %*\n'
        "exit /b 0\n"
        ":probe\n"
        '>>"%UV_CALLS%" echo chromium probe\n'
        f"exit /b {3 if missing else 0}\n",
        encoding="ascii",
    )
    calls = tmp_path / "uv calls"
    env = _cmd_environment(bin_dir)
    env["EXPECTED_CWD"] = str(project)
    env["UV_CALLS"] = str(calls)
    cmd = env["COMSPEC"]
    result = subprocess.run(  # noqa: S603
        [cmd, "/d", "/v:on", "/c", "start.cmd"],
        cwd=project,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=15,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    expected = ["lock"] if missing else []
    expected.extend(["sync --locked", "chromium probe"])
    if missing:
        expected.append("run --locked playwright install chromium")
    expected.append("run --locked sta-fw dashboard")
    assert calls.read_text(encoding="utf-8").splitlines() == expected
    assert lock.read_text(encoding="ascii").strip() == (
        "generated lock" if missing else "existing lock"
    )


@pytest.mark.skipif(sys.platform == "win32", reason="requires a POSIX sh")
@pytest.mark.parametrize("tool", ["uv", "git"])
def test_posix_launcher_does_not_resolve_project_tools(tmp_path: Path, tool: str) -> None:
    project = tmp_path / "project with !spaces"
    create_project(project)
    _write_sh_tool(project / tool, "exit 83\n")
    bin_dir = tmp_path / "fake tools"
    bin_dir.mkdir()
    other = "git" if tool == "uv" else "uv"
    _write_sh_tool(bin_dir / other, "exit 83\n")
    sh = shutil.which("sh")
    assert sh is not None

    result = subprocess.run(  # noqa: S603
        [sh, str(project / "start.sh")],
        cwd=tmp_path,
        env={"PATH": f".:{project}:{bin_dir}"},
        capture_output=True,
        text=True,
        check=False,
        timeout=15,
    )

    assert result.returncode == 1, result.stderr
    assert f"{'Git' if tool == 'git' else 'uv'} is required" in result.stderr


@pytest.mark.skipif(sys.platform == "win32", reason="requires a POSIX sh")
def test_posix_launcher_installs_when_only_headless_shell_is_missing(tmp_path: Path) -> None:
    project = tmp_path / "project"
    create_project(project)
    (project / "uv.lock").touch()
    bin_dir = tmp_path / "fake tools"
    bin_dir.mkdir()
    _write_sh_tool(bin_dir / "git", "exit 0\n")
    _write_sh_tool(
        bin_dir / "uv",
        """
if [ "$*" = "sync --locked" ]; then exit 0; fi
shift 2
if [ "$1" = python ]; then shift; exec "$TEST_PYTHON" "$@"; fi
printf '%s\n' "$*" >> "$UV_CALLS"
""",
    )
    fake_browser = tmp_path / "chromium"
    fake_browser.touch()
    (tmp_path / "sitecustomize.py").write_text(
        "from contextlib import contextmanager\nfrom types import SimpleNamespace\n"
        "import playwright.sync_api as playwright\n"
        "class Chromium:\n"
        f"    executable_path = {str(fake_browser)!r}\n"
        "    def launch(self, *, headless=True):\n"
        "        assert headless\n"
        "        raise playwright.Error(\"BrowserType.launch: Executable doesn't exist at "
        '/missing/chromium_headless_shell/chrome-headless-shell")\n'
        "class Playwright:\n"
        "    def start(self): return self\n"
        "    def stop(self): pass\n"
        "    def __enter__(self): return self\n"
        "    def __exit__(self, *args): pass\n"
        "    chromium = Chromium()\n"
        "playwright.sync_playwright = Playwright\n",
        encoding="utf-8",
    )
    sh = shutil.which("sh")
    assert sh is not None
    calls = tmp_path / "uv calls"
    result = subprocess.run(  # noqa: S603
        [sh, str(project / "start.sh")],
        cwd=tmp_path,
        env={
            "PATH": str(bin_dir),
            "PYTHONPATH": str(tmp_path),
            "TEST_PYTHON": sys.executable,
            "UV_CALLS": str(calls),
        },
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )

    assert result.returncode == 0, result.stderr
    assert calls.read_text().splitlines() == ["playwright install chromium", "sta-fw dashboard"]


def test_windows_launcher_disables_delayed_expansion_before_working_with_paths(
    tmp_path: Path,
) -> None:
    project = tmp_path / "project"
    create_project(project)
    lines = (project / "start.cmd").read_text().splitlines()
    assert lines[1].lower() == "setlocal enableextensions disabledelayedexpansion"
    assert any("%%~$PATH:I" in line for line in lines)


@pytest.mark.windows
@pytest.mark.skipif(sys.platform != "win32", reason="requires native Windows cmd.exe")
@pytest.mark.parametrize("missing", ["uv", "git"])
def test_windows_launcher_ignores_project_tools_when_path_is_missing_one(
    tmp_path: Path, missing: str
) -> None:
    if missing == "git":
        _skip_if_git_is_in_program_files()
    project = tmp_path / "project with !spaces"
    create_project(project)
    (project / f"{missing}.cmd").write_text("@exit /b 83\n")
    bin_dir = tmp_path / "fake tools"
    bin_dir.mkdir()
    other = "git" if missing == "uv" else "uv"
    (bin_dir / f"{other}.cmd").write_text("@exit /b 83\n")
    env = _cmd_environment(bin_dir)
    result = subprocess.run(  # noqa: S603
        [env["COMSPEC"], "/d", "/v:on", "/c", "start.cmd"],
        cwd=project,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=15,
    )

    assert result.returncode == 1, result.stdout + result.stderr
    assert f"{'Git' if missing == 'git' else 'uv'} is required" in result.stderr


def _write_windows_exe(bin_dir: Path, source_dir: Path, name: str, script: str) -> None:
    from distlib.scripts import ScriptMaker

    source = source_dir / f"{name}.py"
    source.write_text(f"#!python\n{script}", encoding="utf-8")
    maker = ScriptMaker(str(source_dir), str(bin_dir))
    maker.variants = {""}
    maker.make(source.name)
    assert (bin_dir / f"{name}.exe").is_file()


@pytest.mark.windows
@pytest.mark.skipif(sys.platform != "win32", reason="requires native Windows cmd.exe")
def test_windows_launcher_does_not_install_uv_on_empty_input(tmp_path: Path) -> None:
    project = tmp_path / "project with ! & spaces"
    create_project(project)
    bin_dir = tmp_path / "fake tools"
    bin_dir.mkdir()
    system_root = tmp_path / "fake system"
    powershell_dir = system_root / "System32" / "WindowsPowerShell" / "v1.0"
    powershell_dir.mkdir(parents=True)
    _write_windows_exe(
        powershell_dir,
        tmp_path,
        "powershell",
        'import os\nfrom pathlib import Path\nPath(os.environ["INSTALLER_RAN"]).touch()\n',
    )
    shutil.copyfile(powershell_dir / "powershell.exe", bin_dir / "powershell.exe")
    installer_ran = tmp_path / "installer ran"
    env = _cmd_environment(bin_dir)
    env["SYSTEMROOT"] = str(system_root)
    env["INSTALLER_RAN"] = str(installer_ran)

    result = subprocess.run(  # noqa: S603
        [env["COMSPEC"], "/d", "/v:on", "/c", "start.cmd"],
        cwd=project,
        env=env,
        input="",
        capture_output=True,
        text=True,
        check=False,
        timeout=15,
    )

    assert result.returncode == 1, result.stdout + result.stderr
    assert (
        "Install it now with the official installer from releases.astral.sh? [y/N]" in result.stdout
    )
    assert 'powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"' in (
        result.stderr
    )
    assert not installer_ran.exists()


@pytest.mark.windows
@pytest.mark.skipif(sys.platform != "win32", reason="requires native Windows cmd.exe")
@pytest.mark.parametrize("installed", ["program", "folder", "program-but-winget-fails"])
def test_windows_launcher_installs_git_with_winget(tmp_path: Path, installed: str) -> None:
    _skip_if_git_is_in_program_files()
    project = tmp_path / "project with ! & spaces"
    create_project(project)
    (project / "uv.lock").touch()
    bin_dir = tmp_path / "fake tools ! & spaces"
    bin_dir.mkdir()
    (bin_dir / "winget.cmd").write_text(
        "@echo off\n"
        '>"%WINGET_CALLS%" echo %*\n'
        + (
            'mkdir "%GIT_BIN%\\git.exe" || exit /b 77\n'
            if installed == "folder"
            else 'mkdir "%GIT_BIN%" || exit /b 77\ncopy /y "%COMSPEC%" "%GIT_BIN%\\git.exe" >nul\n'
        )
        + ("exit /b 1\n" if installed == "program-but-winget-fails" else ""),
        encoding="ascii",
    )
    _write_windows_exe(
        bin_dir,
        tmp_path,
        "winget",
        "import os, subprocess, sys\n"
        'cmd, winget = os.environ["COMSPEC"], os.environ["FAKE_WINGET"]\n'
        'args = " ".join(sys.argv[1:])\n'
        """raise SystemExit(subprocess.call(f'"{cmd}" /d /e:on /v:off /s /c ""{winget}" {args}"'))
""",
    )
    (bin_dir / "uv.cmd").write_text(
        "@echo off\n"
        'for %%I in (git.exe) do if /i not "%%~$PATH:I"=="%GIT_BIN%\\git.exe" exit /b 83\n'
        'if "%~3"=="python" (\n'
        '    >>"%UV_CALLS%" echo chromium probe\n'
        "    exit /b 0\n"
        ")\n"
        '>>"%UV_CALLS%" echo %*\n'
        "exit /b 0\n",
        encoding="ascii",
    )
    env = _cmd_environment(bin_dir)
    app_data = tmp_path / "fake local app data ! & spaces"
    git_bin = app_data / "Programs" / "Git" / "cmd"
    winget_calls = tmp_path / "winget calls"
    uv_calls = tmp_path / "uv calls"
    env["LOCALAPPDATA"] = str(app_data)
    env["GIT_BIN"] = str(git_bin)
    env["FAKE_WINGET"] = str(bin_dir / "winget.cmd")
    env["WINGET_CALLS"] = str(winget_calls)
    env["UV_CALLS"] = str(uv_calls)
    answer = tmp_path / "answer"
    answer.write_bytes(b"y\r\n")
    with answer.open("rb") as stdin:
        result = subprocess.run(  # noqa: S603
            [env["COMSPEC"], "/d", "/v:on", "/c", "start.cmd"],
            cwd=project,
            env=env,
            stdin=stdin,
            capture_output=True,
            text=True,
            check=False,
            timeout=15,
        )

    assert "Install it now with winget (winget install --id Git.Git -e --source winget)? [y/N]" in (
        result.stdout
    )
    assert winget_calls.read_text().strip() == "install --id Git.Git -e --source winget"
    if installed == "folder":
        assert result.returncode == 1, result.stdout + result.stderr
        assert "Git is required. Install it with:" in result.stderr
        assert not uv_calls.exists()
        return
    assert result.returncode == 0, result.stdout + result.stderr
    assert (git_bin / "git.exe").is_file()
    assert uv_calls.read_text().splitlines() == [
        "sync --locked",
        "chromium probe",
        "run --locked sta-fw dashboard",
    ]


def _write_windows_uv(bin_dir: Path, source_dir: Path) -> None:
    _write_windows_exe(
        bin_dir,
        source_dir,
        "uv",
        "import os, sys\n"
        "args = sys.argv[1:]\n"
        'line = "chromium probe" if "python" in args else " ".join(args)\n'
        'with open(os.environ["UV_CALLS"], "a", encoding="utf-8") as calls:\n'
        '    calls.write(line + "\\n")\n',
    )


def _run_start_cmd(
    project: Path, env: dict[str, str], answer: str
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603
        [env["COMSPEC"], "/d", "/v:on", "/c", "start.cmd"],
        cwd=project,
        env=env,
        input=answer,
        capture_output=True,
        text=True,
        check=False,
        timeout=15,
    )


@pytest.mark.windows
@pytest.mark.skipif(sys.platform != "win32", reason="requires native Windows cmd.exe")
def test_windows_launcher_uses_tools_installed_outside_path(tmp_path: Path) -> None:
    project = tmp_path / "project with ! & spaces"
    create_project(project)
    (project / "uv.lock").touch()
    bin_dir = tmp_path / "fake tools"
    bin_dir.mkdir()
    profile = tmp_path / "fake profile ! & spaces"
    uv_dir = profile / ".local" / "bin"
    uv_dir.mkdir(parents=True)
    _write_windows_uv(uv_dir, tmp_path)
    app_data = tmp_path / "fake local app data ! & spaces"
    git_dir = app_data / "Programs" / "Git" / "cmd"
    git_dir.mkdir(parents=True)
    shutil.copyfile(os.environ["COMSPEC"], git_dir / "git.exe")
    uv_calls = tmp_path / "uv calls"
    env = _cmd_environment(bin_dir)
    env["USERPROFILE"] = str(profile)
    env["LOCALAPPDATA"] = str(app_data)
    env["UV_CALLS"] = str(uv_calls)

    result = _run_start_cmd(project, env, "")

    assert result.returncode == 0, result.stdout + result.stderr
    assert "[y/N]" not in result.stdout
    assert uv_calls.read_text(encoding="utf-8").splitlines() == [
        "sync --locked",
        "chromium probe",
        "run --locked sta-fw dashboard",
    ]


@pytest.mark.windows
@pytest.mark.skipif(sys.platform != "win32", reason="requires native Windows cmd.exe")
def test_windows_launcher_installs_uv_with_the_official_installer(tmp_path: Path) -> None:
    project = tmp_path / "project with ! & spaces"
    create_project(project)
    (project / "uv.lock").touch()
    bin_dir = tmp_path / "fake tools"
    bin_dir.mkdir()
    shutil.copyfile(os.environ["COMSPEC"], bin_dir / "git.exe")
    staged_uv = tmp_path / "staged uv"
    staged_uv.mkdir()
    _write_windows_uv(staged_uv, tmp_path)
    system_root = tmp_path / "fake system"
    powershell_dir = system_root / "System32" / "WindowsPowerShell" / "v1.0"
    powershell_dir.mkdir(parents=True)
    _write_windows_exe(
        powershell_dir,
        tmp_path,
        "powershell",
        "import os, shutil, sys\n"
        "from pathlib import Path\n"
        'args = "\\n".join(sys.argv[1:])\n'
        'Path(os.environ["POWERSHELL_ARGS"]).write_text(args, encoding="utf-8")\n'
        'target = Path(os.environ["USERPROFILE"], ".local", "bin")\n'
        "target.mkdir(parents=True)\n"
        'shutil.copyfile(os.environ["STAGED_UV"], target / "uv.exe")\n',
    )
    profile = tmp_path / "fake profile ! & spaces"
    powershell_args = tmp_path / "powershell args"
    uv_calls = tmp_path / "uv calls"
    env = _cmd_environment(bin_dir)
    env["SYSTEMROOT"] = str(system_root)
    env["USERPROFILE"] = str(profile)
    env["STAGED_UV"] = str(staged_uv / "uv.exe")
    env["POWERSHELL_ARGS"] = str(powershell_args)
    env["UV_CALLS"] = str(uv_calls)

    result = _run_start_cmd(project, env, "y\r\n")

    assert result.returncode == 0, result.stdout + result.stderr
    assert (
        "Install it now with the official installer from releases.astral.sh? [y/N]" in result.stdout
    )
    args = powershell_args.read_text(encoding="utf-8").splitlines()
    assert args[:3] == ["-NoProfile", "-NonInteractive", "-Command"]
    command = args[3]
    assert command.startswith("[Net.ServicePointManager]::SecurityProtocol")
    assert "[Net.SecurityProtocolType]::Tls12" in command
    assert "-MaximumRedirection 0" in command
    assert "-Uri https://releases.astral.sh/installers/uv/latest/uv-installer.ps1 " in command
    assert "Remove-Item -LiteralPath $folder -Recurse -Force" in command
    assert uv_calls.read_text(encoding="utf-8").splitlines() == [
        "sync --locked",
        "chromium probe",
        "run --locked sta-fw dashboard",
    ]


_POSIX_SWITCHING_UV = """
printf '%s %s\\n' "${PWD##*/}" "$*" >> "$UV_CALLS"
case "$*" in
    'run --locked python -c '*) exit 0 ;;
    'run --locked sta-fw dashboard')
        if [ "$PWD" = "$FIRST_PROJECT" ]; then
            if [ -n "$SWITCH_TO" ]; then
                printf '%s\\n' "$SWITCH_TO" > "$STA_FW_SWITCH_FILE"
            fi
            exit "$FIRST_EXIT"
        fi
        if [ -n "${STA_FW_SWITCH_FILE-}" ] && [ ! -e "$STA_FW_SWITCH_FILE" ]; then
            exit 98
        fi
        exit 0
        ;;
esac
exit 0
"""


@pytest.mark.skipif(sys.platform == "win32", reason="requires a POSIX sh")
@pytest.mark.parametrize(
    ("case", "exit_code", "second_runs"),
    [("switch", 0, True), ("no-switch", 5, False), ("no-launcher", 5, False)],
)
def test_posix_launcher_hands_over_to_the_chosen_project(
    tmp_path: Path, case: str, exit_code: int, second_runs: bool
) -> None:
    first = tmp_path / "first"
    second = tmp_path / "second é & $x !y"
    create_project(first)
    create_project(second)
    for project in (first, second):
        (project / "uv.lock").write_text("existing lock", encoding="utf-8")
    if case == "no-launcher":
        (second / "start.sh").unlink()
    bin_dir = tmp_path / "fake tools"
    bin_dir.mkdir()
    _write_sh_tool(bin_dir / "git", "exit 0\n")
    _write_sh_tool(bin_dir / "uv", _POSIX_SWITCHING_UV)
    temp = tmp_path / "temp"
    temp.mkdir()
    calls = tmp_path / "uv calls"
    sh = shutil.which("sh")
    assert sh is not None

    result = subprocess.run(  # noqa: S603
        [sh, str(first / "start.sh")],
        cwd=tmp_path,
        env={
            "PATH": str(bin_dir),
            "TMPDIR": str(temp),
            "UV_CALLS": str(calls),
            "FIRST_PROJECT": str(first),
            "FIRST_EXIT": "0" if case == "switch" else "5",
            "SWITCH_TO": "" if case == "no-switch" else str(second),
        },
        capture_output=True,
        text=True,
        check=False,
        timeout=15,
    )

    assert result.returncode == exit_code, result.stdout + result.stderr
    expected = [
        "first sync --locked",
        f"first run --locked python -c {_CHROMIUM_PROBE}",
        "first run --locked sta-fw dashboard",
    ]
    if second_runs:
        expected += [
            f"{second.name} sync --locked",
            f"{second.name} run --locked python -c {_CHROMIUM_PROBE}",
            f"{second.name} run --locked sta-fw dashboard",
        ]
    assert calls.read_text(encoding="utf-8").splitlines() == expected
    assert list(temp.iterdir()) == []


_CHROMIUM_PROBE = (
    "from sta_fw.setup_checks import chromium_install_exit_code;"
    " raise SystemExit(chromium_install_exit_code())"
)


_WINDOWS_SWITCHING_UV = (
    "@echo off\n"
    'if /i "%CD%"=="%FIRST_PROJECT%" (set "WHO=first") else set "WHO=second"\n'
    'if "%~3"=="python" (\n'
    '    >>"%UV_CALLS%" echo %WHO% chromium probe\n'
    "    exit /b 0\n"
    ")\n"
    '>>"%UV_CALLS%" echo %WHO% %*\n'
    'if not "%~3"=="sta-fw" exit /b 0\n'
    'if "%WHO%"=="second" exit /b 0\n'
    'if defined SWITCH_PAYLOAD copy /y "%SWITCH_PAYLOAD%" "%STA_FW_SWITCH_FILE%" >nul\n'
    "exit /b %FIRST_EXIT%\n"
)


@pytest.mark.windows
@pytest.mark.skipif(sys.platform != "win32", reason="requires native Windows cmd.exe")
@pytest.mark.parametrize(
    ("case", "exit_code", "second_runs"),
    [("switch", 0, True), ("no-switch", 5, False), ("no-launcher", 5, False)],
)
def test_windows_launcher_hands_over_to_the_chosen_project(
    tmp_path: Path, case: str, exit_code: int, second_runs: bool
) -> None:
    first = tmp_path / "first"
    second = tmp_path / "second é 中 %x% & !y ^z"
    create_project(first)
    create_project(second)
    for project in (first, second):
        (project / "uv.lock").write_text("existing lock", encoding="ascii")
    if case == "no-launcher":
        (second / "start.cmd").unlink()
    bin_dir = tmp_path / "fake tools"
    bin_dir.mkdir()
    (bin_dir / "git.cmd").write_text("@exit /b 0\n", encoding="ascii")
    (bin_dir / "uv.cmd").write_text(_WINDOWS_SWITCHING_UV, encoding="ascii")
    payload = tmp_path / "payload.txt"
    payload.write_bytes(f"{second}\r\n".encode())
    temp = tmp_path / "temp"
    temp.mkdir()
    calls = tmp_path / "uv calls"
    env = _cmd_environment(bin_dir)
    env.update(
        {
            "TEMP": str(temp),
            "UV_CALLS": str(calls),
            "FIRST_PROJECT": str(first),
            "FIRST_EXIT": "0" if case == "switch" else "5",
        }
    )
    if case != "no-switch":
        env["SWITCH_PAYLOAD"] = str(payload)

    result = subprocess.run(  # noqa: S603
        [env["COMSPEC"], "/d", "/v:on", "/c", "start.cmd"],
        cwd=first,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=15,
    )

    assert result.returncode == exit_code, result.stdout + result.stderr
    expected = [
        "first sync --locked",
        "first chromium probe",
        "first run --locked sta-fw dashboard",
    ]
    if second_runs:
        expected += [
            "second sync --locked",
            "second chromium probe",
            "second run --locked sta-fw dashboard",
        ]
    assert calls.read_text(encoding="utf-8").splitlines() == expected
    assert list(temp.iterdir()) == []


_POSIX_WAITING_UV = """
case "$*" in
    'run --locked sta-fw dashboard')
        trap 'exit 1' HUP
        trap 'exit 130' INT
        printf '%s\\n' "${STA_FW_SWITCH_FILE-unset}" > "$DASHBOARD_STARTED"
        while [ ! -e "$STOP_DASHBOARD" ]; do command -p sleep 0.05; done
        ;;
esac
exit 0
"""


def _start_waiting_launcher(tmp_path: Path, temp: Path) -> tuple[subprocess.Popen[bytes], Path]:
    project = tmp_path / "project"
    create_project(project)
    (project / "uv.lock").write_text("existing lock", encoding="utf-8")
    bin_dir = tmp_path / "fake tools"
    bin_dir.mkdir()
    _write_sh_tool(bin_dir / "git", "exit 0\n")
    _write_sh_tool(bin_dir / "uv", _POSIX_WAITING_UV)
    started = tmp_path / "started"
    sh = shutil.which("sh")
    assert sh is not None
    with (tmp_path / "stderr").open("wb") as stderr:
        proc = subprocess.Popen(  # noqa: S603
            [sh, str(project / "start.sh")],
            cwd=tmp_path,
            env={
                "PATH": str(bin_dir),
                "TMPDIR": str(temp),
                "DASHBOARD_STARTED": str(started),
                "STOP_DASHBOARD": str(tmp_path / "stop"),
            },
            stdout=subprocess.DEVNULL,
            stderr=stderr,
            start_new_session=True,
        )
    deadline = time.monotonic() + 10
    while not started.is_file():
        assert proc.poll() is None, (tmp_path / "stderr").read_text(encoding="utf-8")
        assert time.monotonic() < deadline
        time.sleep(0.05)
    return proc, started


@pytest.mark.skipif(sys.platform == "win32", reason="requires a POSIX sh")
def test_posix_launcher_removes_the_switch_file_when_the_terminal_closes(tmp_path: Path) -> None:
    temp = tmp_path / "temp"
    temp.mkdir()
    proc, _started = _start_waiting_launcher(tmp_path, temp)
    assert len(list(temp.iterdir())) == 1

    if sys.platform != "win32":
        os.killpg(proc.pid, signal.SIGHUP)

    assert proc.wait(timeout=10) == 129
    assert list(temp.iterdir()) == []


@pytest.mark.skipif(sys.platform == "win32", reason="requires a POSIX sh")
def test_posix_launcher_stopped_directly_waits_for_the_dashboard_then_cleans_up(
    tmp_path: Path,
) -> None:
    temp = tmp_path / "temp"
    temp.mkdir()
    proc, _started = _start_waiting_launcher(tmp_path, temp)

    proc.send_signal(signal.SIGTERM)
    time.sleep(0.3)
    assert proc.poll() is None
    (tmp_path / "stop").touch()

    assert proc.wait(timeout=10) == 143
    assert list(temp.iterdir()) == []


@pytest.mark.skipif(sys.platform == "win32", reason="requires a POSIX sh")
def test_posix_launcher_starts_without_switching_when_no_temporary_file_can_be_made(
    tmp_path: Path,
) -> None:
    (tmp_path / "stop").touch()
    proc, started = _start_waiting_launcher(tmp_path, tmp_path / "missing temp")

    assert proc.wait(timeout=10) == 0
    assert started.read_text(encoding="utf-8") == "unset\n"
    assert "cannot switch projects" in (tmp_path / "stderr").read_text(encoding="utf-8")


@pytest.mark.skipif(sys.platform == "win32", reason="requires a POSIX sh")
def test_posix_launcher_removes_the_switch_file_after_ctrl_c(tmp_path: Path) -> None:
    temp = tmp_path / "temp"
    temp.mkdir()
    proc, _started = _start_waiting_launcher(tmp_path, temp)

    if sys.platform != "win32":
        os.killpg(proc.pid, signal.SIGINT)

    assert proc.wait(timeout=10) == 130
    assert list(temp.iterdir()) == []
