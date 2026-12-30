"""Environment and readiness checks shown on the dashboard Setup page."""

from __future__ import annotations

import contextlib
import os
import re
import shlex
import shutil
import subprocess
import sys
import uuid
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath
from typing import Literal
from urllib.parse import urlsplit

import httpx
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import sync_playwright

from sta_fw.catalogue import child_environment
from sta_fw.config import ConfigError, Project
from sta_fw.desktop import can_show_browser
from sta_fw.folders import (
    DriveTypeLookup,
    FolderProblem,
    Folders,
    PathResolver,
    folder_problems,
    is_in_onedrive,
    is_on_network_share,
)
from sta_fw.secrets import missing_secrets
from sta_fw.tools import BUN_MISSING, TESTED_ALLURE_VERSION, find_allure_tools
from sta_fw.tools import WhichLookup as WhichLookup

type CheckStatus = Literal["ok", "warning", "failed"]
type CommandRunner = Callable[[Sequence[str], Path | None], CommandOutput]
type ChromiumLaunchCheck = Callable[[], bool]

_MIN_PYTHON = (3, 15)
_COMMAND_TIMEOUT_SECONDS = 30.0
_HTTP_TIMEOUT_SECONDS = 5.0
_MAX_HTTP_WORKERS = 8
_VERSION_RE = re.compile(r"(\d+)\.(\d+)(?:\.(\d+))?")
_BUN_POSIX_COMMAND = (
    "curl -q --proto '=https' --proto-redir '=https' --tlsv1.2 -fsSL https://bun.com/install "
    "-o ./bun-install.sh && bash ./bun-install.sh"
)
_BUN_POWERSHELL_DOWNLOAD = (
    "Invoke-WebRequest -UseBasicParsing -MaximumRedirection 0 "
    "-Uri https://bun.com/install.ps1 -OutFile './bun-install.ps1' -ErrorAction Stop"
)
_SYSTEM_POWERSHELL = PureWindowsPath(r"System32\WindowsPowerShell\v1.0\powershell.exe")
_BUN_MIN_WINDOWS_BUILD = 17763
_UV_INSTALL_COMMAND = (
    'powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"'
    if sys.platform == "win32"
    else "curl -LsSf https://astral.sh/uv/install.sh | sh"
)
_UV_MISSING_FIX = f"Install uv with {_UV_INSTALL_COMMAND}, then run uv sync"
_GIT_MISSING_FIX = {
    "win32": "Install Git with winget install --id Git.Git -e --source winget",
    "darwin": "Install Git with xcode-select --install",
    "linux": (
        "Install Git with sudo apt-get install git (Debian or Ubuntu) or sudo dnf install git "
        "(Fedora). See https://git-scm.com/install/ for other distributions"
    ),
}.get(sys.platform, "Install Git using the instructions at https://git-scm.com/install/")

_OUTPUT_FOLDER_FIX = (
    "Check folder permissions or set output_folder in automation.yaml or "
    "STA_FW_OUTPUT_FOLDER to a writable folder outside the project and work folder"
)
_WORK_FOLDER_FIX = (
    "Set work_folder in automation.yaml or STA_FW_WORK_FOLDER to a local folder "
    "outside OneDrive, network shares, the output folder and the project"
)
_SESSION_FOLDER_FIX = (
    "Set session_folder: work in automation.yaml to keep them on this computer only."
)


@dataclass(frozen=True)
class CommandOutput:
    returncode: int
    stdout: str = ""
    stderr: str = ""


@dataclass(frozen=True)
class InstallFix:
    tool: Literal["Bun", "Allure"]
    command: str
    argv: tuple[str, ...]


@dataclass(frozen=True)
class CheckResult:
    name: str
    status: CheckStatus
    detail: str
    fix: str = ""
    install: InstallFix | None = None
    # What the dashboard's Setup page says instead of `fix`, when the page offers its own way.
    setup_fix: str = ""


def _is_uv_command(args: Sequence[str]) -> bool:
    if not args:
        return False
    # Split on both separators so Windows paths work in cross-platform unit tests.
    name = args[0].rsplit("/", 1)[-1].rsplit("\\", 1)[-1].lower()
    return name in {"uv", "uv.exe"}


def _setup_child_environment(
    *,
    include_uv: bool = False,
    environ: Mapping[str, str] | None = None,
) -> dict[str, str]:
    source = os.environ if environ is None else environ
    env = child_environment(source)
    if include_uv:
        for key, value in source.items():
            if key.startswith("UV_"):
                env[key] = value
    return env


def _default_run_command(
    args: Sequence[str],
    cwd: Path | None = None,
    *,
    environ: Mapping[str, str] | None = None,
    runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
) -> CommandOutput:
    # Only fixed tool commands whose executable was resolved via `which` are run here.
    env = _setup_child_environment(include_uv=_is_uv_command(args), environ=environ)
    run = subprocess.run if runner is None else runner
    completed = run(
        list(args),
        cwd=cwd,
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=_COMMAND_TIMEOUT_SECONDS,
        check=False,
    )
    return CommandOutput(
        returncode=completed.returncode,
        stdout=completed.stdout,
        stderr=completed.stderr,
    )


def _launch_headless_chromium() -> None:
    with sync_playwright() as pw:
        pw.chromium.launch(headless=True).close()


def chromium_install_exit_code() -> int:
    """Request installation only when Playwright's headless executable is missing."""
    try:
        _launch_headless_chromium()
    except PlaywrightError as exc:
        if "Executable doesn't exist at " in str(exc):
            return 3
    return 0


def _default_check_chromium() -> bool:
    try:
        _launch_headless_chromium()
    except Exception:
        return False
    return True


def _parse_version(text: str) -> tuple[int, int, int] | None:
    match = _VERSION_RE.search(text)
    if match is None:
        return None
    major = int(match.group(1))
    minor = int(match.group(2))
    patch = int(match.group(3)) if match.group(3) is not None else 0
    return (major, minor, patch)


def _safe_origin(url: str) -> str:
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
        port = parts.port
    except ValueError:
        return "invalid address"
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    netloc = f"{host}:{port}" if port is not None else host
    return f"{parts.scheme}://{netloc}" if netloc else parts.scheme


def check_python_version(version_info: tuple[int, int, int] | None = None) -> CheckResult:
    major, minor, micro = sys.version_info[:3] if version_info is None else version_info
    version_text = f"Python {major}.{minor}.{micro}"
    if (major, minor) >= _MIN_PYTHON:
        return CheckResult(name="Python version", status="ok", detail=version_text)
    return CheckResult(
        name="Python version",
        status="failed",
        detail=f"{version_text} (Python {_MIN_PYTHON[0]}.{_MIN_PYTHON[1]} or later is required)",
        fix="Run uv sync so uv installs Python 3.15 for this project",
    )


def check_locked_packages(
    project_root: Path,
    *,
    which: WhichLookup = shutil.which,
    run_command: CommandRunner = _default_run_command,
) -> CheckResult:
    uv_bin = which("uv")
    if uv_bin is None:
        return CheckResult(
            name="Locked packages",
            status="failed",
            detail="uv is not installed or not on PATH",
            fix=_UV_MISSING_FIX,
        )
    try:
        output = run_command([uv_bin, "sync", "--locked", "--check"], project_root)
    except FileNotFoundError:
        return CheckResult(
            name="Locked packages",
            status="failed",
            detail="uv is not installed or not on PATH",
            fix=_UV_MISSING_FIX,
        )
    except OSError, subprocess.TimeoutExpired:
        return CheckResult(
            name="Locked packages",
            status="failed",
            detail="Could not verify locked packages with uv",
            fix="uv sync",
        )
    if output.returncode == 0:
        return CheckResult(
            name="Locked packages",
            status="ok",
            detail="In sync with uv.lock",
        )
    return CheckResult(
        name="Locked packages",
        status="failed",
        detail="Environment is out of sync with uv.lock",
        fix="uv sync",
    )


def check_playwright_browser(
    *,
    chromium_launch: ChromiumLaunchCheck | None = None,
) -> CheckResult:
    check = _default_check_chromium if chromium_launch is None else chromium_launch
    try:
        launched = check()
    except Exception:
        launched = False
    if launched:
        return CheckResult(
            name="Playwright browser",
            status="ok",
            detail="Chromium is installed",
        )
    return CheckResult(
        name="Playwright browser",
        status="failed",
        detail="Chromium could not be launched",
        fix="uv run playwright install chromium",
    )


def check_browser_display(
    *, environ: Mapping[str, str] = os.environ, platform: str = sys.platform
) -> list[CheckResult]:
    """A warning when browser windows cannot show here; nothing when they can."""
    if can_show_browser(environ, platform=platform):
        return []
    return [
        CheckResult(
            name="Visible browser",
            status="warning",
            detail=(
                "No display was found (DISPLAY or WAYLAND_DISPLAY), so runs hide the browser "
                "and a sign-in that needs a person fails"
            ),
            fix="Start the dashboard from a desktop session to show the browser",
        )
    ]


def check_secrets(
    project: Project,
    *,
    environ: Mapping[str, str] = os.environ,
    dotenv: Mapping[str, str | None] | None = None,
) -> list[CheckResult]:
    results: list[CheckResult] = []
    for env_name, env_cfg in project.environments.items():
        name = f"Secrets ({env_name})"
        declared = list(env_cfg.declared_secrets)
        if not declared:
            results.append(CheckResult(name=name, status="ok", detail="No secrets required"))
            continue
        try:
            missing = missing_secrets(declared, project.root, environ=environ, dotenv=dotenv)
        except ConfigError as exc:
            results.append(
                CheckResult(
                    name=name,
                    status="failed",
                    detail=str(exc),
                    fix="Fix .env and save it as UTF-8",
                )
            )
            continue
        missing_set = set(missing)
        present = [secret_name for secret_name in declared if secret_name not in missing_set]
        if not missing:
            results.append(
                CheckResult(
                    name=name,
                    status="ok",
                    detail=f"Set: {', '.join(present)}",
                )
            )
        else:
            missing_names = ", ".join(missing)
            if present:
                detail = f"Set: {', '.join(present)}; missing: {missing_names}"
            else:
                detail = f"Missing: {missing_names}"
            results.append(
                CheckResult(
                    name=name,
                    status="failed",
                    detail=detail,
                    fix=f"Set {missing_names} in the environment or .env",
                    setup_fix=f'Enter {missing_names} under "Passwords and keys" on this page.',
                )
            )
    return results


def check_app_addresses(
    project: Project,
    *,
    http_client: httpx.Client | None = None,
) -> list[CheckResult]:
    targets: list[tuple[str, str, str, str]] = []
    for env_name, env_cfg in project.environments.items():
        for app_name, app_cfg in env_cfg.apps.items():
            if app_cfg.ui_url is not None:
                targets.append((env_name, app_name, "UI", app_cfg.ui_url))
            if app_cfg.api_url is not None:
                targets.append((env_name, app_name, "API", app_cfg.api_url))
    if not targets:
        return []

    def _probe(target: tuple[str, str, str, str]) -> CheckResult:
        env_name, app_name, kind, url = target
        display_origin = _safe_origin(url)
        name = f"App {app_name} ({kind}, {env_name})"
        fix = f"Check that {app_name} {kind} ({env_name}) is running and reachable"
        try:
            if http_client is not None:
                with http_client.stream(
                    "GET",
                    url,
                    timeout=_HTTP_TIMEOUT_SECONDS,
                    follow_redirects=False,
                ) as response:
                    code = response.status_code
            else:
                # One client per probe keeps cookies isolated across apps and environments.
                with (
                    httpx.Client(
                        timeout=_HTTP_TIMEOUT_SECONDS,
                        follow_redirects=False,
                    ) as client,
                    client.stream(
                        "GET",
                        url,
                        timeout=_HTTP_TIMEOUT_SECONDS,
                        follow_redirects=False,
                    ) as response,
                ):
                    code = response.status_code
        except httpx.HTTPError, OSError:
            return CheckResult(
                name=name,
                status="failed",
                detail=f"{app_name} {kind} ({display_origin}): not reachable",
                fix=fix,
            )
        except Exception:
            return CheckResult(
                name=name,
                status="failed",
                detail=f"{app_name} {kind} ({display_origin}): not reachable (invalid address)",
                fix=fix,
            )
        if 200 <= code < 400:
            return CheckResult(
                name=name,
                status="ok",
                detail=f"{app_name} {kind} ({display_origin}): reachable",
            )
        if code in {401, 403}:
            return CheckResult(
                name=name,
                status="ok",
                detail=f"{app_name} {kind} ({display_origin}): needs sign-in",
            )
        return CheckResult(
            name=name,
            status="failed",
            detail=f"{app_name} {kind} ({display_origin}): not reachable (HTTP {code})",
            fix=fix,
        )

    workers = min(len(targets), _MAX_HTTP_WORKERS)
    with ThreadPoolExecutor(max_workers=workers) as pool:
        return list(pool.map(_probe, targets))


def check_git(
    *,
    which: WhichLookup = shutil.which,
    run_command: CommandRunner = _default_run_command,
) -> CheckResult:
    git_bin = which("git")
    if git_bin is None:
        return CheckResult(
            name="Git",
            status="failed",
            detail="Git is not installed or not on PATH",
            fix=_GIT_MISSING_FIX,
        )
    try:
        output = run_command([git_bin, "--version"], None)
    except OSError, subprocess.TimeoutExpired:
        return CheckResult(
            name="Git",
            status="failed",
            detail="Could not run git --version",
            fix=_GIT_MISSING_FIX,
        )
    if output.returncode != 0:
        return CheckResult(
            name="Git",
            status="failed",
            detail="git --version failed",
            fix="Reinstall Git and ensure git is on PATH",
        )
    parsed = _parse_version(output.stdout)
    detail = f"Git {parsed[0]}.{parsed[1]}.{parsed[2]}" if parsed else "Git is installed"
    return CheckResult(name="Git", status="ok", detail=detail)


def check_output_folder(
    folders: Folders,
    project_root: Path,
    *,
    environ: Mapping[str, str] = os.environ,
    platform: str = sys.platform,
    mounts: str | None = None,
    drive_type: DriveTypeLookup | None = None,
    resolve_path: PathResolver | None = None,
    problems: Sequence[FolderProblem] | None = None,
) -> list[CheckResult]:
    all_problems = (
        folder_problems(
            folders,
            project_root,
            environ=environ,
            platform=platform,
            mounts=mounts,
            drive_type=drive_type,
            resolve_path=resolve_path,
        )
        if problems is None
        else list(problems)
    )

    output_problems = [p for p in all_problems if p.blocks_output]
    if output_problems:
        # Skip the write probe so Setup never creates a folder inside a repo or work folder.
        return [
            CheckResult(
                name="Output folder",
                status="failed",
                detail=problem.message,
                fix=_OUTPUT_FOLDER_FIX,
            )
            for problem in output_problems
        ]

    probe = folders.output / f".sta-fw-write-check-{uuid.uuid4().hex}"
    try:
        folders.output.mkdir(parents=True, exist_ok=True)
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
    except OSError:
        with contextlib.suppress(OSError):
            probe.unlink()
        return [
            CheckResult(
                name="Output folder",
                status="failed",
                detail="Output folder is not writable",
                fix=_OUTPUT_FOLDER_FIX,
            )
        ]
    return [CheckResult(name="Output folder", status="ok", detail="Writable")]


def check_work_folder(
    folders: Folders,
    project_root: Path,
    *,
    environ: Mapping[str, str] = os.environ,
    platform: str = sys.platform,
    mounts: str | None = None,
    drive_type: DriveTypeLookup | None = None,
    resolve_path: PathResolver | None = None,
    problems: Sequence[FolderProblem] | None = None,
) -> list[CheckResult]:
    all_problems = (
        folder_problems(
            folders,
            project_root,
            environ=environ,
            platform=platform,
            mounts=mounts,
            drive_type=drive_type,
            resolve_path=resolve_path,
        )
        if problems is None
        else list(problems)
    )
    work_problems = [p for p in all_problems if p.blocks_work]
    if not work_problems:
        return [CheckResult(name="Work folder", status="ok", detail="Local folder is valid")]
    return [
        CheckResult(
            name="Work folder",
            status="failed",
            detail=problem.message,
            fix=_WORK_FOLDER_FIX,
        )
        for problem in work_problems
    ]


def check_session_folder(
    project: Project,
    *,
    environ: Mapping[str, str] = os.environ,
    platform: str = sys.platform,
    mounts: str | None = None,
    drive_type: DriveTypeLookup | None = None,
    resolve_path: PathResolver | None = None,
) -> list[CheckResult]:
    """A warning when project-stored sessions live in OneDrive or on a network share."""
    if project.settings.session_folder != "project":
        return []
    if is_in_onedrive(project.root, environ=environ, platform=platform):
        location = "in OneDrive"
    elif is_on_network_share(
        project.root,
        platform=platform,
        mounts=mounts,
        drive_type=drive_type,
        resolve_path=resolve_path,
    ):
        location = "on a network share"
    else:
        return []
    return [
        CheckResult(
            name="Session folder",
            status="warning",
            detail=(
                f"Sign-in sessions are kept in the project folder, which is {location}, "
                "so they are copied there with it."
            ),
            fix=_SESSION_FOLDER_FIX,
        )
    ]


def _powershell_quote(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _windows_bun_fix(environ: Mapping[str, str]) -> InstallFix:
    system_root = PureWindowsPath(environ.get("SystemRoot") or environ.get("SYSTEMROOT") or "")
    if not system_root.is_absolute():
        system_root = PureWindowsPath(r"C:\Windows")
    exe = str(system_root / _SYSTEM_POWERSHELL)
    quoted_exe = _powershell_quote(exe)
    options = "-NoProfile -NonInteractive"
    script = (
        f"$ErrorActionPreference = 'Stop'; {_BUN_POWERSHELL_DOWNLOAD}; "
        f"& {quoted_exe} {options} -ExecutionPolicy Bypass -File './bun-install.ps1'; "
        "exit $LASTEXITCODE"
    )
    return InstallFix(
        "Bun",
        f"& {quoted_exe} {options} -Command {_powershell_quote(script)}",
        (exe, "-NoProfile", "-NonInteractive", "-Command", script),
    )


def _missing_bun(
    platform: str, which: WhichLookup, windows_build: int | None, environ: Mapping[str, str]
) -> CheckResult:
    if platform == "win32":
        if windows_build is None and sys.platform == "win32":
            windows_build = sys.getwindowsversion().build
        if windows_build is not None and windows_build < _BUN_MIN_WINDOWS_BUILD:
            return CheckResult(
                "Bun", "warning", BUN_MISSING, "Bun requires Windows 10 1809 or later"
            )
        install = _windows_bun_fix(environ)
    elif platform.startswith("linux") or platform == "darwin":
        if platform.startswith("linux") and which("unzip") is None:
            return CheckResult("Bun", "warning", BUN_MISSING, "Install unzip first")
        install = InstallFix("Bun", _BUN_POSIX_COMMAND, ("/bin/sh", "-c", _BUN_POSIX_COMMAND))
    else:
        return CheckResult("Bun", "warning", BUN_MISSING, "See https://bun.com/docs/installation")
    return CheckResult("Bun", "warning", BUN_MISSING, install=install)


def check_allure_tools(
    enabled: bool,
    *,
    environ: Mapping[str, str] = os.environ,
    platform: str = sys.platform,
    which: WhichLookup | None = None,
    windows_build: int | None = None,
) -> list[CheckResult]:
    if not enabled:
        return []
    tools = find_allure_tools(environ=environ, platform=platform, which=which)
    if tools.bun is None:
        lookup = which or (lambda name: shutil.which(name, path=environ.get("PATH", os.defpath)))
        bun = _missing_bun(platform, lookup, windows_build, environ)
    else:
        bun = CheckResult("Bun", "ok", "Bun is installed")
    if tools.cli is not None:
        return [bun, CheckResult("Allure", "ok", tools.allure_detail)]
    if tools.bun is None:
        return [bun, CheckResult("Allure", "warning", tools.allure_detail, "Install Bun first")]
    args = (str(tools.bun), "install", "-g", f"allure@{TESTED_ALLURE_VERSION}")
    command = (
        f"& {_powershell_quote(args[0])} {' '.join(args[1:])}"
        if platform == "win32"
        else shlex.join(args)
    )
    allure = CheckResult(
        "Allure", "warning", tools.allure_detail, install=InstallFix("Allure", command, args)
    )
    return [bun, allure]


def run_checks(
    project: Project,
    folders: Folders,
    *,
    python_version: tuple[int, int, int] | None = None,
    which: WhichLookup | None = None,
    run_command: CommandRunner = _default_run_command,
    chromium_launch: ChromiumLaunchCheck | None = None,
    http_client: httpx.Client | None = None,
    environ: Mapping[str, str] = os.environ,
    dotenv: Mapping[str, str | None] | None = None,
    platform: str = sys.platform,
    mounts: str | None = None,
    drive_type: DriveTypeLookup | None = None,
    resolve_path: PathResolver | None = None,
) -> list[CheckResult]:
    lookup = shutil.which if which is None else which
    placement_problems = folder_problems(
        folders,
        project.root,
        environ=environ,
        platform=platform,
        mounts=mounts,
        drive_type=drive_type,
        resolve_path=resolve_path,
    )
    results: list[CheckResult] = [
        check_python_version(version_info=python_version),
        check_locked_packages(project.root, which=lookup, run_command=run_command),
        check_playwright_browser(chromium_launch=chromium_launch),
        *check_browser_display(environ=environ, platform=platform),
    ]
    results.extend(check_secrets(project, environ=environ, dotenv=dotenv))
    results.extend(check_app_addresses(project, http_client=http_client))
    results.append(check_git(which=lookup, run_command=run_command))
    results.extend(check_output_folder(folders, project.root, problems=placement_problems))
    results.extend(check_work_folder(folders, project.root, problems=placement_problems))
    results.extend(
        check_session_folder(
            project,
            environ=environ,
            platform=platform,
            mounts=mounts,
            drive_type=drive_type,
            resolve_path=resolve_path,
        )
    )
    results.extend(
        check_allure_tools(
            project.settings.allure_report,
            environ=environ,
            platform=platform,
            which=which,
        )
    )
    return results


def summarize_checks(results: Sequence[CheckResult]) -> str:
    ok_count = sum(r.status == "ok" for r in results)
    warn_count = sum(r.status == "warning" for r in results)
    failed_count = sum(r.status == "failed" for r in results)
    return f"{len(results)} checks: {ok_count} OK, {warn_count} warnings, {failed_count} failed"
