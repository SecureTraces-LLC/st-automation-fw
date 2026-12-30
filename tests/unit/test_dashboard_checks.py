from __future__ import annotations

import errno
import inspect
import json
import logging
import signal
import subprocess
import sys
from collections.abc import Callable, Iterator, Mapping, Sequence
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import httpx
import pytest
from nicegui import app as nicegui_app

from sta_fw.config import AppEnvironment, EnvironmentConfig, Project, ProjectSettings, SessionFolder
from sta_fw.dashboard import run_store
from sta_fw.dashboard.__main__ import parse_args
from sta_fw.dashboard.app import (
    _close_on_hangup,
    _close_on_shutdown,
    _restore_database_on_start,
    _spawn_detached,
    _stop_runs_on_close,
    _sync_runs_on_start,
    build_dashboard,
    open_artifact_file,
    open_in_file_manager,
    run_dashboard,
)
from sta_fw.dashboard.guard import RequestGuard
from sta_fw.dashboard.run_store import RunRegistry
from sta_fw.dashboard.setup_page import _collect_setup_snapshot, _safe_collect_snapshot
from sta_fw.database import DatabaseError, database_path, ensure_database
from sta_fw.folders import Folders
from sta_fw.setup_checks import (
    CheckResult,
    CommandOutput,
    _default_run_command,
    check_allure_tools,
    check_app_addresses,
    check_browser_display,
    check_git,
    check_locked_packages,
    check_output_folder,
    check_playwright_browser,
    check_python_version,
    check_secrets,
    check_session_folder,
    check_work_folder,
    run_checks,
    summarize_checks,
)
from tests.event_loop import run_on_own_thread


def _make_project(
    root: Path,
    *,
    environments: dict[str, EnvironmentConfig] | None = None,
    allure_report: bool = True,
    default_environment: str | None = None,
    session_folder: SessionFolder = "work",
) -> Project:
    if environments is None:
        envs: dict[str, EnvironmentConfig] = {
            "qa": EnvironmentConfig(
                apps={
                    "shop": AppEnvironment(
                        ui_url="https://qa.shop.example",
                        api_url="https://qa.shop.example/api",
                        secrets=("SHOP_TOKEN",),
                    )
                }
            )
        }
    else:
        envs = environments
    apps = tuple(sorted(next(iter(envs.values())).apps))
    settings = ProjectSettings(
        name="Demo Project",
        allure_report=allure_report,
        default_environment=default_environment,
        session_folder=session_folder,
    )
    return Project(root=root, settings=settings, environments=envs, apps=apps)


@pytest.mark.parametrize(
    ("version", "expected_status"),
    [
        ((3, 15, 0), "ok"),
        ((3, 15, 3), "ok"),
        ((3, 16, 0), "ok"),
        ((3, 14, 9), "failed"),
        ((3, 13, 0), "failed"),
    ],
    ids=["3.15.0", "3.15.3", "3.16.0", "3.14.9-too-old", "3.13.0-too-old"],
)
def test_check_python_version(version: tuple[int, int, int], expected_status: str) -> None:
    result = check_python_version(version_info=version)

    assert result.name == "Python version"
    assert result.status == expected_status
    assert f"{version[0]}.{version[1]}.{version[2]}" in result.detail
    assert (result.fix == "") is (expected_status == "ok")


def test_check_locked_packages_ok(tmp_path: Path) -> None:
    calls: list[tuple[list[str], Path | None]] = []

    def fake_run(args: Sequence[str], cwd: Path | None) -> CommandOutput:
        calls.append((list(args), cwd))
        return CommandOutput(returncode=0)

    result = check_locked_packages(
        tmp_path,
        which=lambda name: "/usr/bin/uv" if name == "uv" else None,
        run_command=fake_run,
    )

    assert result == CheckResult(
        name="Locked packages",
        status="ok",
        detail="In sync with uv.lock",
        fix="",
    )
    assert calls == [(["/usr/bin/uv", "sync", "--locked", "--check"], tmp_path)]


def test_check_locked_packages_uv_missing(tmp_path: Path) -> None:
    result = check_locked_packages(
        tmp_path,
        which=lambda _name: None,
        run_command=lambda _args, _cwd: CommandOutput(returncode=0),
    )

    assert result.status == "failed"
    assert "uv" in result.detail.lower()
    assert "uv sync" in result.fix
    assert "https://astral.sh/uv/install" in result.fix
    assert result.install is None


def test_check_locked_packages_out_of_sync(tmp_path: Path) -> None:
    result = check_locked_packages(
        tmp_path,
        which=lambda _name: "/usr/bin/uv",
        run_command=lambda _args, _cwd: CommandOutput(
            returncode=1,
            stderr=f"Would modify {tmp_path}/home/secret",
        ),
    )

    assert result.status == "failed"
    assert "uv sync" in result.fix
    assert str(tmp_path) not in result.detail


def test_check_playwright_browser_launches_and_handles_failure() -> None:
    ok = check_playwright_browser(chromium_launch=lambda: True)
    assert ok.status == "ok"
    assert ok.fix == ""

    failed_false = check_playwright_browser(chromium_launch=lambda: False)
    assert failed_false.status == "failed"
    assert failed_false.fix == "uv run playwright install chromium"

    def _boom() -> bool:
        raise RuntimeError("/home/alice/.cache/ms-playwright/missing")

    failed_exc = check_playwright_browser(chromium_launch=_boom)
    assert failed_exc.status == "failed"
    assert failed_exc.fix == "uv run playwright install chromium"
    assert "/home/alice" not in failed_exc.detail


def test_check_secrets_lists_both_set_and_missing_names_without_values(tmp_path: Path) -> None:
    sentinel = "super-secret-sentinel-value-999"
    (tmp_path / ".env").write_text(f"SHOP_TOKEN={sentinel}\n", encoding="utf-8")
    project = _make_project(
        tmp_path,
        environments={
            "qa": EnvironmentConfig(
                apps={
                    "shop": AppEnvironment(
                        ui_url="https://qa.shop.example",
                        secrets=(
                            "SHOP_TOKEN",
                            "SHOP_USER",
                            "SHOP_PASSWORD",
                        ),
                    )
                }
            ),
            "stage": EnvironmentConfig(
                apps={
                    "shop": AppEnvironment(
                        ui_url="https://stage.shop.example",
                        secrets=("SHOP_TOKEN",),
                    )
                }
            ),
            "prod": EnvironmentConfig(
                apps={
                    "shop": AppEnvironment(
                        ui_url="https://prod.shop.example",
                        secrets=("PROD_ONLY_SECRET",),
                    )
                }
            ),
            "empty": EnvironmentConfig(
                apps={
                    "shop": AppEnvironment(
                        ui_url="https://empty.shop.example",
                    )
                }
            ),
        },
    )

    results = check_secrets(project, environ={"SHOP_USER": "alice-value"})

    assert len(results) == 4
    qa_res, stage_res, prod_res, empty_res = results
    assert qa_res.name == "Secrets (qa)"
    assert qa_res.status == "failed"
    assert qa_res.detail == "Set: SHOP_TOKEN, SHOP_USER; missing: SHOP_PASSWORD"
    assert sentinel not in qa_res.detail
    assert sentinel not in qa_res.fix
    assert "alice-value" not in qa_res.detail
    assert qa_res.fix == "Set SHOP_PASSWORD in the environment or .env"
    # The dashboard has its own place to enter them; the command line keeps the .env advice.
    assert qa_res.setup_fix == 'Enter SHOP_PASSWORD under "Passwords and keys" on this page.'

    assert stage_res.name == "Secrets (stage)"
    assert stage_res.status == "ok"
    assert stage_res.detail == "Set: SHOP_TOKEN"
    assert stage_res.fix == ""
    assert sentinel not in stage_res.detail

    assert prod_res.name == "Secrets (prod)"
    assert prod_res.status == "failed"
    assert prod_res.detail == "Missing: PROD_ONLY_SECRET"
    assert "PROD_ONLY_SECRET" in prod_res.fix

    assert empty_res.name == "Secrets (empty)"
    assert empty_res.status == "ok"
    assert empty_res.fix == ""


class _UnreadableBodyStream(httpx.SyncByteStream):
    def __iter__(self) -> Iterator[bytes]:
        raise AssertionError("response body must not be read by Setup probes")


@pytest.mark.parametrize(
    ("status_code", "expected_status", "expected_phrase"),
    [
        (200, "ok", "reachable"),
        (302, "ok", "reachable"),
        (401, "ok", "needs sign-in"),
        (403, "ok", "needs sign-in"),
        (500, "failed", "not reachable"),
        (None, "failed", "not reachable"),
    ],
    ids=["200-ok", "302-redirect", "401-auth", "403-auth", "500-error", "connect-error"],
)
def test_check_app_addresses_statuses_all_envs_stream_no_path(
    tmp_path: Path,
    status_code: int | None,
    expected_status: str,
    expected_phrase: str,
) -> None:
    seen_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_urls.append(str(request.url))
        if status_code is None:
            raise httpx.ConnectError("connection refused", request=request)
        headers = {"Location": "https://other.example/login"} if status_code == 302 else {}
        return httpx.Response(
            status_code,
            headers=headers,
            stream=_UnreadableBodyStream(),
            request=request,
        )

    project = _make_project(
        tmp_path,
        environments={
            "qa": EnvironmentConfig(
                apps={
                    "shop": AppEnvironment(
                        ui_url="https://qa.shop.example:8443/hidden/ui-path",
                        api_url="https://qa.shop.example/secret-api-path",
                    )
                }
            ),
            "prod": EnvironmentConfig(
                apps={
                    "shop": AppEnvironment(
                        ui_url="https://prod.shop.example/internal",
                    )
                }
            ),
        },
    )

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        results = check_app_addresses(project, http_client=client)

    assert [r.name for r in results] == [
        "App shop (UI, qa)",
        "App shop (API, qa)",
        "App shop (UI, prod)",
    ]
    assert len(seen_urls) == 3
    for res in results:
        assert res.status == expected_status
        assert expected_phrase in res.detail
        assert "/hidden" not in res.detail
        assert "/secret-api-path" not in res.detail
        assert "/internal" not in res.detail
        assert (res.fix == "") is (expected_status == "ok")
    assert "https://qa.shop.example:8443" in results[0].detail


def test_check_app_addresses_isolates_invalid_url_exception(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=_UnreadableBodyStream(), request=request)

    project = _make_project(
        tmp_path,
        environments={
            "qa": EnvironmentConfig(
                apps={
                    "bad": AppEnvironment(ui_url="http://192.168.1.999"),
                    "good": AppEnvironment(ui_url="https://qa.good.example"),
                }
            )
        },
    )

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        results = check_app_addresses(project, http_client=client)

    assert [r.name for r in results] == ["App bad (UI, qa)", "App good (UI, qa)"]
    assert results[0].status == "failed"
    assert "not reachable" in results[0].detail
    assert results[1].status == "ok"
    assert "reachable" in results[1].detail


def test_check_app_addresses_uses_fresh_client_without_sharing_cookies(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen_cookies: dict[str, str | None] = {}
    created_clients = 0

    def handler(request: httpx.Request) -> httpx.Response:
        seen_cookies[request.url.path] = request.headers.get("cookie")
        headers = (
            {"Set-Cookie": "session=leaked-cookie; Path=/"} if request.url.path == "/first" else {}
        )
        return httpx.Response(
            200,
            headers=headers,
            stream=_UnreadableBodyStream(),
            request=request,
        )

    real_client = httpx.Client

    def make_client(**kwargs: Any) -> httpx.Client:
        nonlocal created_clients
        created_clients += 1
        return real_client(transport=httpx.MockTransport(handler), **kwargs)

    # Run probes sequentially so a shared cookie jar would deterministically leak to the second.
    monkeypatch.setattr("sta_fw.setup_checks._MAX_HTTP_WORKERS", 1)
    monkeypatch.setattr("sta_fw.setup_checks.httpx.Client", make_client)

    project = _make_project(
        tmp_path,
        environments={
            "qa": EnvironmentConfig(
                apps={
                    "shop": AppEnvironment(
                        ui_url="https://shared.example/first",
                        api_url="https://shared.example/second",
                    )
                }
            )
        },
    )

    results = check_app_addresses(project)

    assert [r.status for r in results] == ["ok", "ok"]
    assert created_clients == 2
    assert seen_cookies == {"/first": None, "/second": None}


def test_check_git_ok_and_missing() -> None:
    ok = check_git(
        which=lambda name: "/usr/bin/git" if name == "git" else None,
        run_command=lambda _args, _cwd: CommandOutput(returncode=0, stdout="git version 2.48.1\n"),
    )
    assert ok.status == "ok"
    assert "2.48.1" in ok.detail
    assert ok.fix == ""

    missing = check_git(
        which=lambda _name: None,
        run_command=lambda _args, _cwd: CommandOutput(returncode=0),
    )
    assert missing.status == "failed"
    assert missing.fix != ""
    assert missing.install is None

    broken = check_git(
        which=lambda _name: "/usr/bin/git",
        run_command=lambda _args, _cwd: CommandOutput(returncode=1),
    )
    assert broken.status == "failed"
    assert broken.fix != ""


def test_check_output_folder_writable_and_unwritable(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    out_root = tmp_path / "out"
    folders = Folders(output_root=out_root, output=out_root / "demo", work=tmp_path / "work")

    ok = check_output_folder(
        folders,
        repo,
        environ={},
        platform="linux",
        mounts="/dev/sda1 / ext4 rw 0 0\n",
    )
    assert len(ok) == 1
    assert ok[0].status == "ok"
    assert ok[0].fix == ""
    assert folders.output.is_dir()
    assert list(folders.output.iterdir()) == []

    blocker = tmp_path / "not_a_dir"
    blocker.write_text("file", encoding="utf-8")
    bad_folders = Folders(
        output_root=blocker,
        output=blocker / "demo",
        work=tmp_path / "work",
    )

    failed = check_output_folder(
        bad_folders,
        repo,
        environ={},
        platform="linux",
        mounts="/dev/sda1 / ext4 rw 0 0\n",
    )
    assert len(failed) == 1
    assert failed[0].status == "failed"
    assert str(tmp_path) not in failed[0].detail
    assert "STA_FW_OUTPUT_FOLDER" in failed[0].fix


def test_output_folder_inside_project_fails_output_and_skips_write_probe(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    work = tmp_path / "work"
    repo.mkdir()
    work.mkdir()
    bad_out_root = repo / "reports"
    folders = Folders(output_root=bad_out_root, output=bad_out_root / "demo", work=work)

    out_results = check_output_folder(
        folders,
        repo,
        environ={},
        platform="linux",
        mounts="/dev/sda1 / ext4 rw 0 0\n",
    )
    work_results = check_work_folder(
        folders,
        repo,
        environ={},
        platform="linux",
        mounts="/dev/sda1 / ext4 rw 0 0\n",
    )

    assert len(out_results) == 1
    assert out_results[0].name == "Output folder"
    assert out_results[0].status == "failed"
    assert "project" in out_results[0].detail.lower()
    assert "output_folder" in out_results[0].fix
    assert "STA_FW_OUTPUT_FOLDER" in out_results[0].fix
    assert not bad_out_root.exists()

    assert len(work_results) == 1
    assert work_results[0].name == "Work folder"
    assert work_results[0].status == "ok"


def test_check_output_folder_requires_project_root(tmp_path: Path) -> None:
    folders = Folders(
        output_root=tmp_path / "out",
        output=tmp_path / "out" / "demo",
        work=tmp_path / "work",
    )
    sig = inspect.signature(check_output_folder)
    assert sig.parameters["project_root"].default is inspect.Parameter.empty
    check_fn: Any = check_output_folder
    with pytest.raises(TypeError, match="project_root"):
        check_fn(folders)


def test_setup_work_equal_to_output_root_fails_output_without_creating_folder(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    shared = tmp_path / "shared"
    project = _make_project(repo, allure_report=False)
    folders = Folders(output_root=shared, output=shared / "demo", work=shared)

    def http_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=_UnreadableBodyStream(), request=request)

    with httpx.Client(transport=httpx.MockTransport(http_handler)) as client:
        results = run_checks(
            project,
            folders,
            python_version=(3, 15, 3),
            which=lambda name: f"/usr/bin/{name}",
            run_command=lambda _args, _cwd: CommandOutput(returncode=0, stdout="git version 2.48"),
            chromium_launch=lambda: True,
            http_client=client,
            environ={"SHOP_TOKEN": "present-value"},
            platform="linux",
            mounts="/dev/sda1 / ext4 rw 0 0\n",
        )

    assert not shared.exists()
    by_name = {r.name: r for r in results}
    assert by_name["Output folder"].status == "failed"
    assert by_name["Work folder"].status == "failed"


def test_default_run_command_filters_env_and_uses_devnull_stdin(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    uv_cache = str(tmp_path / "uv-cache")
    monkeypatch.setenv("STA_FW_TEST_CANARY", "must-not-leak")
    monkeypatch.setenv("UV_CACHE_DIR", uv_cache)
    calls: list[dict[str, Any]] = []

    def fake_runner(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append({"args": args, **kwargs})
        return subprocess.CompletedProcess(args, 0, stdout="ok", stderr="")

    _default_run_command(["/usr/bin/git", "--version"], None, runner=fake_runner)
    _default_run_command(
        ["/usr/bin/uv", "sync", "--locked", "--check"],
        tmp_path,
        runner=fake_runner,
    )
    _default_run_command(
        [r"C:\tools\uv.exe", "sync", "--locked", "--check"],
        tmp_path,
        runner=fake_runner,
    )

    assert len(calls) == 3
    git_call, uv_call, win_uv_call = calls
    assert git_call["stdin"] == subprocess.DEVNULL
    git_env: Mapping[str, str] = git_call["env"]
    assert "STA_FW_TEST_CANARY" not in git_env
    assert "UV_CACHE_DIR" not in git_env
    assert git_env["PYTHONUTF8"] == "1"

    assert uv_call["stdin"] == subprocess.DEVNULL
    uv_env: Mapping[str, str] = uv_call["env"]
    assert "STA_FW_TEST_CANARY" not in uv_env
    assert uv_env["UV_CACHE_DIR"] == uv_cache
    assert uv_env["PYTHONUTF8"] == "1"

    win_uv_env: Mapping[str, str] = win_uv_call["env"]
    assert "STA_FW_TEST_CANARY" not in win_uv_env
    assert win_uv_env["UV_CACHE_DIR"] == uv_cache


def test_spawn_detached_filters_env_and_uses_devnull_stdin(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("STA_FW_TEST_CANARY", "must-not-leak")
    monkeypatch.setenv("UV_CACHE_DIR", str(tmp_path / "uv-cache"))
    monkeypatch.setenv("DISPLAY", ":0")
    monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", "unix:path=/run/user/1000/bus")
    calls: list[dict[str, Any]] = []

    def fake_runner(args: list[str], **kwargs: Any) -> object:
        calls.append({"args": args, **kwargs})
        return None

    _spawn_detached(["/usr/bin/xdg-open", str(tmp_path)], runner=fake_runner)

    assert len(calls) == 1
    assert calls[0]["stdin"] == subprocess.DEVNULL
    child_env: Mapping[str, str] = calls[0]["env"]
    assert "STA_FW_TEST_CANARY" not in child_env
    assert "UV_CACHE_DIR" not in child_env
    assert child_env["PYTHONUTF8"] == "1"
    assert child_env["DISPLAY"] == ":0"
    assert child_env["DBUS_SESSION_BUS_ADDRESS"] == "unix:path=/run/user/1000/bus"


def test_check_work_folder_ok_and_onedrive(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    out_root = tmp_path / "out"
    work = tmp_path / "work"
    repo.mkdir()
    out_root.mkdir()
    work.mkdir()
    clean = Folders(output_root=out_root, output=out_root / "demo", work=work)

    ok_results = check_work_folder(
        clean,
        repo,
        environ={},
        platform="linux",
        mounts="/dev/sda1 / ext4 rw 0 0\n",
    )
    assert len(ok_results) == 1
    assert ok_results[0].status == "ok"
    assert ok_results[0].fix == ""

    onedrive = tmp_path / "OneDrive"
    onedrive.mkdir()
    bad = Folders(output_root=out_root, output=out_root / "demo", work=onedrive / "work")

    bad_results = check_work_folder(
        bad,
        repo,
        environ={"OneDrive": str(onedrive)},
        platform="linux",
        mounts="/dev/sda1 / ext4 rw 0 0\n",
    )
    assert len(bad_results) == 1
    assert bad_results[0].status == "failed"
    assert "OneDrive" in bad_results[0].detail
    assert "work_folder" in bad_results[0].fix
    assert "STA_FW_WORK_FOLDER" in bad_results[0].fix


def test_check_allure_tools_disabled_returns_nothing() -> None:
    results = check_allure_tools(enabled=False, which=lambda _name: pytest.fail("Tool lookup"))

    assert results == []


def _allure_install(bun_home: Path, version: str) -> Path:
    package = bun_home / "install/global/node_modules/allure"
    package.mkdir(parents=True, exist_ok=True)
    (package / "cli.js").touch()
    (package / "package.json").write_text(json.dumps({"version": version}))
    return package


@pytest.mark.parametrize(
    ("platform", "home_key", "exe"),
    [
        ("linux", "HOME", "bun"),
        ("darwin", "HOME", "bun"),
        ("win32", "USERPROFILE", "bun.exe"),
    ],
    ids=["linux", "macos", "windows"],
)
def test_check_allure_tools_ok_and_warnings(
    tmp_path: Path,
    platform: str,
    home_key: str,
    exe: str,
) -> None:
    environ = {home_key: str(tmp_path)}
    warnings = check_allure_tools(
        enabled=True,
        which=lambda name: "/usr/bin/unzip" if name == "unzip" else None,
        environ=environ,
        platform=platform,
        windows_build=17763,
    )
    assert [r.name for r in warnings] == ["Bun", "Allure"]
    assert [r.status for r in warnings] == ["warning", "warning"]
    fix = warnings[0].install
    assert fix is not None
    assert fix.tool == "Bun"
    if platform == "win32":
        assert fix.argv[1:4] == ("-NoProfile", "-NonInteractive", "-Command")
    else:
        assert fix.argv == ("/bin/sh", "-c", fix.command)
    assert "https://bun.com/install" in fix.command
    for command in (fix.command, *fix.argv):
        assert "http://" not in command
        assert "bun.com" not in command.replace("https://bun.com", "")
    assert warnings[1].install is None

    def find_bun(name: str) -> str | None:
        return str(tmp_path / "it's here" / exe) if name == exe else None

    bun, allure = check_allure_tools(True, which=find_bun, environ=environ, platform=platform)
    assert bun.status == "ok"
    assert bun.install is None
    assert allure.install is not None
    assert allure.install.tool == "Allure"
    assert allure.install.argv == (
        str(tmp_path / "it's here" / exe),
        "install",
        "-g",
        "allure@3.34.1",
    )
    if platform == "win32":
        escaped_exe = allure.install.argv[0].replace("'", "''")
        assert allure.install.command == f"& '{escaped_exe}' install -g allure@3.34.1"
    assert "http://" not in allure.install.command

    _allure_install(tmp_path / ".bun", "3.34.1")
    missing_bun, installed_allure = check_allure_tools(
        True, which=lambda _name: None, environ=environ, platform=platform
    )
    assert missing_bun.status == "warning"
    assert installed_allure.status == "ok"
    assert installed_allure.install is None
    ok = check_allure_tools(enabled=True, which=find_bun, environ=environ, platform=platform)
    assert [r.status for r in ok] == ["ok", "ok"]
    assert ok[1].detail == "Allure 3.34.1"
    assert all(r.fix == "" for r in ok)

    custom = tmp_path / "custom-install"
    _allure_install(custom, "2.99.0")
    wrong_version = check_allure_tools(
        enabled=True,
        which=find_bun,
        environ={**environ, "BUN_INSTALL": str(custom)},
        platform=platform,
    )
    assert [r.status for r in wrong_version] == ["ok", "warning"]
    assert wrong_version[1].detail == "Allure 2.99.0 (Allure 3 is required)"


@pytest.mark.parametrize(
    ("platform", "build", "message"),
    [("linux", None, "Install unzip first"), ("win32", 17762, "Windows 10 1809")],
    ids=["missing-unzip", "older-windows"],
)
def test_bun_prerequisite_blocks_fix(
    tmp_path: Path, platform: str, build: int | None, message: str
) -> None:
    bun, allure = check_allure_tools(
        True,
        which=lambda _name: None,
        environ={"HOME": str(tmp_path), "USERPROFILE": str(tmp_path)},
        platform=platform,
        windows_build=build,
    )

    assert message in bun.fix
    assert bun.install is None
    assert allure.install is None


@pytest.mark.parametrize("platform", ["linux", "darwin", "win32"])
def test_bun_download_requires_https_redirects_and_a_completed_file(platform: str) -> None:
    bun, _ = check_allure_tools(
        True,
        environ={"BUN_INSTALL": "missing-bun-home"},
        platform=platform,
        which=lambda name: "/tools/unzip" if name == "unzip" else None,
    )
    fix = bun.install
    assert fix is not None
    for command in (fix.command, fix.argv[-1]):
        if platform == "win32":
            assert "-MaximumRedirection 0" in command
            assert "-ErrorAction Stop" in command
            assert command.index("-OutFile") < command.index("-ExecutionPolicy Bypass -File")
        else:
            assert command.startswith("curl -q --proto '=https' --proto-redir '=https' --tlsv1.2")
            assert "-o ./bun-install.sh && bash ./bun-install.sh" in command


@pytest.mark.parametrize("system_root", [None, r"D:\Windows With Spaces"])
def test_bun_uses_absolute_system_powershell(system_root: str | None) -> None:
    env = {"BUN_INSTALL": "missing-bun-home"}
    if system_root is not None:
        env["SYSTEMROOT"] = system_root
    bun, _ = check_allure_tools(True, environ=env, platform="win32", which=lambda _: None)
    assert bun.install is not None
    root = system_root or r"C:\Windows"
    assert bun.install.argv[0] == root + r"\System32\WindowsPowerShell\v1.0\powershell.exe"
    assert bun.install.argv[0] in bun.install.argv[-1]


def test_run_checks_preserves_fixed_order(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    out_root = tmp_path / "out"
    work = tmp_path / "work"
    repo.mkdir()
    out_root.mkdir()
    work.mkdir()

    project = _make_project(repo, allure_report=True)
    folders = Folders(output_root=out_root, output=out_root / "demo", work=work)
    bun_home = tmp_path / "bun"
    _allure_install(bun_home, "3.34.1")

    def fake_which(name: str) -> str | None:
        return f"/usr/bin/{name}"

    def fake_run(args: Sequence[str], _cwd: Path | None) -> CommandOutput:
        exe = args[0]
        if exe.endswith("git"):
            return CommandOutput(returncode=0, stdout="git version 2.48.0\n")
        assert exe.endswith("uv")
        return CommandOutput(returncode=0)

    def http_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=_UnreadableBodyStream(), request=request)

    with httpx.Client(transport=httpx.MockTransport(http_handler)) as client:
        results = run_checks(
            project,
            folders,
            python_version=(3, 15, 3),
            which=fake_which,
            run_command=fake_run,
            chromium_launch=lambda: True,
            http_client=client,
            environ={"SHOP_TOKEN": "present-value", "BUN_INSTALL": str(bun_home), "DISPLAY": ":0"},
            platform="linux",
            mounts="/dev/sda1 / ext4 rw 0 0\n",
        )

    assert [r.name for r in results] == [
        "Python version",
        "Locked packages",
        "Playwright browser",
        "Secrets (qa)",
        "App shop (UI, qa)",
        "App shop (API, qa)",
        "Git",
        "Output folder",
        "Work folder",
        "Bun",
        "Allure",
    ]
    assert all(r.status == "ok" for r in results)
    assert summarize_checks(results) == "11 checks: 11 OK, 0 warnings, 0 failed"


def test_open_in_file_manager_per_platform_and_validation(tmp_path: Path) -> None:
    started: list[tuple[str, str]] = []
    spawned: list[list[str]] = []

    open_in_file_manager(
        tmp_path,
        platform="win32",
        startfile=lambda target, verb: started.append((target, verb)),
    )
    open_in_file_manager(
        tmp_path,
        platform="darwin",
        which=lambda name: f"/usr/bin/{name}",
        spawn=lambda args: spawned.append(list(args)),
    )
    open_in_file_manager(
        tmp_path,
        platform="linux",
        which=lambda name: f"/usr/bin/{name}",
        spawn=lambda args: spawned.append(list(args)),
    )

    assert started == [(str(tmp_path), "explore")]
    assert spawned == [
        ["/usr/bin/open", str(tmp_path)],
        ["/usr/bin/xdg-open", str(tmp_path)],
    ]

    with pytest.raises(FileNotFoundError):
        open_in_file_manager(
            tmp_path / "does-not-exist",
            platform="win32",
            startfile=lambda target, verb: started.append((target, verb)),
        )

    regular_file = tmp_path / "plain.txt"
    regular_file.write_text("hi", encoding="utf-8")
    with pytest.raises(NotADirectoryError):
        open_in_file_manager(
            regular_file,
            platform="linux",
            which=lambda name: f"/usr/bin/{name}",
            spawn=lambda args: spawned.append(list(args)),
        )

    assert len(started) == 1
    assert len(spawned) == 2


@pytest.mark.parametrize("platform", ["linux", "darwin"], ids=["linux", "darwin"])
def test_open_in_file_manager_raises_oserror_when_tool_missing(
    tmp_path: Path,
    platform: str,
) -> None:
    spawned: list[list[str]] = []

    with pytest.raises(OSError, match="not installed") as exc_info:
        open_in_file_manager(
            tmp_path,
            platform=platform,
            which=lambda _name: None,
            spawn=lambda args: spawned.append(list(args)),
        )

    assert type(exc_info.value) is OSError
    assert spawned == []


def test_artifact_openers_pass_the_file_as_one_argument(tmp_path: Path) -> None:
    report = tmp_path / "a report & notes.html"
    report.write_text("report", encoding="utf-8")
    calls: list[list[str]] = []

    open_artifact_file(
        report,
        platform="linux",
        which=lambda name: f"/usr/bin/{name}",
        spawn=lambda args: calls.append(list(args)),
    )
    open_artifact_file(report, platform="win32", spawn=lambda args: calls.append(list(args)))

    posix, windows = calls
    assert posix == ["/usr/bin/xdg-open", str(report)]
    assert windows[:4] == [sys.executable, "-I", "-S", "-c"]
    assert windows[-2:] == [str(report), "open"]


def test_collect_setup_snapshot_turns_oserror_into_fixed_message(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _raise_oserror(_root: Path) -> Project:
        raise PermissionError("/home/alice/private/automation.yaml")

    monkeypatch.setattr("sta_fw.dashboard.sources.load_project", _raise_oserror)

    snapshot = _collect_setup_snapshot(tmp_path)

    assert snapshot.folders is None
    assert len(snapshot.results) == 1
    assert snapshot.results[0].name == "Project settings"
    assert snapshot.results[0].status == "failed"
    assert snapshot.results[0].detail == "automation.yaml or an environment file cannot be read"
    assert "/home/alice" not in snapshot.results[0].detail


def test_safe_snapshot_turns_unexpected_exception_into_setup_failure(
    tmp_path: Path,
) -> None:
    def _boom(_root: Path) -> object:
        raise RuntimeError("/home/alice/boom")

    snapshot = _safe_collect_snapshot(tmp_path, collector=_boom)

    assert snapshot.folders is None
    assert len(snapshot.results) == 1
    assert snapshot.results[0].name == "Setup"
    assert snapshot.results[0].status == "failed"
    assert "/home/alice" not in snapshot.results[0].detail
    assert summarize_checks(snapshot.results) == "1 checks: 0 OK, 0 warnings, 1 failed"


@pytest.mark.parametrize("bad_port", [0, 80, 1023, 65536], ids=["0", "80", "1023", "65536"])
def test_build_and_run_dashboard_reject_invalid_ports(tmp_path: Path, bad_port: int) -> None:
    with pytest.raises(ValueError, match="1024"):
        build_dashboard(tmp_path, bad_port)
    with pytest.raises(ValueError, match="1024"):
        run_dashboard(tmp_path, bad_port, open_browser=False)


def test_build_dashboard_registers_guard_once(tmp_path: Path) -> None:
    original = list(nicegui_app.user_middleware)
    try:
        build_dashboard(tmp_path, 8765)
        build_dashboard(tmp_path, 8766)
        guards = [m for m in nicegui_app.user_middleware if cast(object, m.cls) is RequestGuard]
        assert len(guards) == 1
    finally:
        nicegui_app.user_middleware = original


@pytest.mark.parametrize("hangup", ["default", "ignored", "custom"])
def test_dashboard_only_handles_default_hangup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, hangup: str
) -> None:
    if sys.platform == "win32":
        pytest.skip("Windows has no SIGHUP")

    def custom(_signum: int, _frame: object) -> None:
        pass

    handlers: dict[str, signal.Handlers | Callable[[int, object], None]] = {
        "default": signal.SIG_DFL,
        "ignored": signal.SIG_IGN,
        "custom": custom,
    }
    initial = handlers[hangup]
    observed: list[object] = []
    monkeypatch.setattr("sta_fw.dashboard.app.build_dashboard", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        "sta_fw.dashboard.app.ui.run",
        lambda **kwargs: observed.append(signal.getsignal(signal.SIGHUP)),
    )
    previous = signal.signal(signal.SIGHUP, initial)
    try:
        run_dashboard(tmp_path, 8765, open_browser=False)
        assert signal.getsignal(signal.SIGHUP) is initial
    finally:
        signal.signal(signal.SIGHUP, previous)

    assert observed == [_close_on_hangup if hangup == "default" else initial]


def test_cli_parse_args_port_range() -> None:
    assert parse_args(["--port", "0"]).port == 0
    assert parse_args(["--port", "1024"]).port == 1024
    assert parse_args(["--port", "65535"]).port == 65535

    for raw in ("-1", "1", "80", "1023", "65536"):
        with pytest.raises(SystemExit):
            parse_args(["--port", raw])


@pytest.mark.parametrize("artifact", [False, True], ids=["folder", "report"])
def test_windows_opener_propagates_failed_child(tmp_path: Path, artifact: bool) -> None:
    target = tmp_path
    if artifact:
        target = tmp_path / "report.html"
        target.touch()

    def failed(args: Sequence[str]) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(args, 1)

    opener = open_artifact_file if artifact else open_in_file_manager
    with pytest.raises(OSError, match="Desktop opener failed"):
        opener(target, platform="win32", spawn=failed)


def test_dashboard_start_refuses_a_linked_database_and_says_why(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    elsewhere = tmp_path / "elsewhere" / "automation.sqlite"
    ensure_database(elsewhere)
    work = tmp_path / "work"
    work.mkdir()
    try:
        database_path(work).symlink_to(elsewhere)
    except OSError:
        pytest.skip("this account cannot create symbolic links")
    project = _make_project(tmp_path / "project")
    folders = Folders(tmp_path / "out", tmp_path / "out" / "Demo", work, "Demo")

    with caplog.at_level(logging.WARNING, logger="sta_fw.dashboard.app"):
        assert not _restore_database_on_start(project, folders)

    assert [record.getMessage() for record in caplog.records] == [
        "Skipping database restore: The work folder cannot be used: "
        "The work folder's automation.sqlite must be a regular file, not a link or folder"
    ]


def test_dashboard_start_logs_a_failed_publish_and_import(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def fail_publish(*_args: object) -> None:
        raise DatabaseError("The local run history was made by a newer framework")

    def fail_import(*_args: object) -> None:
        raise PermissionError(errno.EACCES, "Permission denied", str(tmp_path))

    async def direct(function: Any, *args: Any) -> Any:
        return function(*args)

    monkeypatch.setattr("sta_fw.publish.publish_pending", fail_publish)
    monkeypatch.setattr("sta_fw.publish.import_published_runs", fail_import)
    monkeypatch.setattr("sta_fw.dashboard.app.run.io_bound", direct)
    project = _make_project(tmp_path / "project")
    folders = Folders(tmp_path / "out", tmp_path / "out" / "Demo", tmp_path / "work", "Demo")

    with caplog.at_level(logging.WARNING, logger="sta_fw.dashboard.app"):
        run_on_own_thread(_sync_runs_on_start(project, folders))

    assert [record.getMessage() for record in caplog.records] == [
        "Publishing pending runs failed: The local run history was made by a newer framework",
        "Importing published runs failed: Permission denied",
    ]


class _OrderedRun:
    def __init__(self, run_id: str, events: list[str]) -> None:
        self.run_id = run_id
        self.end_note: str | None = None
        self.backup_note: str | None = None
        self.going = True
        self.events = events

    def poll(self) -> bool:
        return self.going

    def stop(self) -> str:
        self.events.append(f"stop {self.run_id}")
        self.going = False
        return "stopped"


def test_closing_stops_the_dashboards_runs_before_the_close_backup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    events: list[str] = []
    messages_at_stop: list[str] = []
    registry = RunRegistry()

    class OrderedRun(_OrderedRun):
        def stop(self) -> str:
            messages_at_stop.extend(caplog.messages)
            return super().stop()

    registry.register(OrderedRun("20261216T101500Z_HOST_going1", events))
    monkeypatch.setattr(run_store, "time", SimpleNamespace(monotonic=lambda: 0.0))

    async def direct(function: Any, *args: Any) -> Any:
        return function(*args)

    monkeypatch.setattr("sta_fw.dashboard.app.RUNS", registry)
    monkeypatch.setattr("sta_fw.dashboard.app.run.io_bound", direct)
    monkeypatch.setattr(
        "sta_fw.dashboard.app._backup_database_on_close",
        lambda root: events.append(f"backup {root.name}"),
    )
    monkeypatch.setattr("sta_fw.dashboard.app._DASHBOARD_STATE", {"project_root": tmp_path})

    with caplog.at_level(logging.WARNING, logger="sta_fw.dashboard.app"):
        run_on_own_thread(_close_on_shutdown())

    assert events == ["stop 20261216T101500Z_HOST_going1", f"backup {tmp_path.name}"]
    assert messages_at_stop == ["Stopping 1 run(s) started here (up to 180 s)"]
    assert [record.getMessage() for record in caplog.records] == [
        "Stopping 1 run(s) started here (up to 180 s)",
        "Stopped run 20261216T101500Z_HOST_going1 because the dashboard is closing",
    ]


def test_close_backup_still_runs_when_stopping_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    backups: list[Path] = []

    def fail() -> None:
        raise RuntimeError("could not start a stop thread")

    async def direct(function: Any, *args: Any) -> Any:
        return function(*args)

    monkeypatch.setattr("sta_fw.dashboard.app._stop_runs_on_close", fail)
    monkeypatch.setattr("sta_fw.dashboard.app.run.io_bound", direct)
    monkeypatch.setattr("sta_fw.dashboard.app._backup_database_on_close", backups.append)
    monkeypatch.setattr("sta_fw.dashboard.app._DASHBOARD_STATE", {"project_root": tmp_path})

    run_on_own_thread(_close_on_shutdown())

    assert backups == [tmp_path]
    assert caplog.messages == ["Stopping dashboard runs on close failed: RuntimeError"]


def test_a_run_that_does_not_end_in_time_is_left_for_the_next_start(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    clock = 0.0
    waits: list[float] = []

    class StuckThread:
        def __init__(self, **_kwargs: object) -> None:
            self.daemon = False

        def start(self) -> None:
            pass

        def join(self, timeout: float) -> None:
            nonlocal clock
            waits.append(timeout)
            clock += timeout

    registry = RunRegistry()
    events: list[str] = []
    registry.register(_OrderedRun("20261216T101500Z_HOST_stuck1", events))
    registry.register(_OrderedRun("20261216T101500Z_HOST_stuck2", events))
    monkeypatch.setattr("sta_fw.dashboard.app.RUNS", registry)
    monkeypatch.setattr(run_store, "threading", SimpleNamespace(Thread=StuckThread))
    monkeypatch.setattr(run_store, "time", SimpleNamespace(monotonic=lambda: clock))

    with caplog.at_level(logging.WARNING, logger="sta_fw.dashboard.app"):
        _stop_runs_on_close(0.1)

    assert waits == [0.1, 0.0]
    assert clock == 0.1
    assert caplog.messages[0] == "Stopping 2 run(s) started here (up to 0.1 s)"
    assert caplog.messages[1:] == [
        f"Run 20261216T101500Z_HOST_stuck{i} did not finish stopping within 0.1 s;"
        " the next start closes it as interrupted"
        for i in (1, 2)
    ]


def test_check_browser_display_warns_on_linux_without_a_display() -> None:
    [result] = check_browser_display(environ={"HOME": "/home/x"}, platform="linux")

    assert result.name == "Visible browser"
    assert result.status == "warning"
    assert "DISPLAY or WAYLAND_DISPLAY" in result.detail
    assert result.fix


@pytest.mark.parametrize(
    ("platform", "environ"),
    [
        ("linux", {"DISPLAY": ":0"}),
        ("linux", {"WAYLAND_DISPLAY": "wayland-0"}),
        ("win32", {}),
        ("darwin", {}),
    ],
    ids=["x11", "wayland", "windows", "macos"],
)
def test_check_browser_display_is_silent_when_a_window_can_show(
    platform: str, environ: dict[str, str]
) -> None:
    assert check_browser_display(environ=environ, platform=platform) == []


@pytest.mark.parametrize(
    "var_name",
    ["OneDrive", "OneDriveCommercial", "OneDriveConsumer"],
    ids=["OneDrive", "OneDriveCommercial", "OneDriveConsumer"],
)
def test_check_session_folder_warns_when_project_is_in_onedrive(var_name: str) -> None:
    project = _make_project(Path(r"C:\Work\OneDrive\project"), session_folder="project")

    [result] = check_session_folder(
        project,
        environ={var_name: r"c:\work\onedrive"},
        platform="win32",
        drive_type=lambda _root: 3,
    )

    assert result == CheckResult(
        name="Session folder",
        status="warning",
        detail=(
            "Sign-in sessions are kept in the project folder, which is in OneDrive, "
            "so they are copied there with it."
        ),
        fix="Set session_folder: work in automation.yaml to keep them on this computer only.",
    )


@pytest.mark.parametrize(
    ("project_root", "platform", "mounts", "drive_type", "resolve_path"),
    [
        (Path(r"\\fileserver\share\project"), "win32", None, lambda _root: 3, None),
        (Path(r"Z:\project"), "win32", None, lambda _root: 4, None),
        (
            Path(r"C:\Work\project_link"),
            "win32",
            None,
            lambda _root: 3,
            lambda _path: Path(r"\\fileserver\share\project"),
        ),
        (
            Path("/mnt/cifs/project"),
            "linux",
            "/dev/sda1 / ext4 rw 0 0\n//srv/share /mnt/cifs cifs rw 0 0\n",
            None,
            None,
        ),
    ],
    ids=["windows-unc", "windows-mapped-drive", "windows-junction-to-unc", "linux-cifs"],
)
def test_check_session_folder_warns_when_project_is_on_network_share(
    project_root: Path,
    platform: str,
    mounts: str | None,
    drive_type: Callable[[str], int | None] | None,
    resolve_path: Callable[[Path], Path] | None,
) -> None:
    project = _make_project(project_root, session_folder="project")

    [result] = check_session_folder(
        project,
        environ={},
        platform=platform,
        mounts=mounts,
        drive_type=drive_type,
        resolve_path=resolve_path,
    )

    assert result == CheckResult(
        name="Session folder",
        status="warning",
        detail=(
            "Sign-in sessions are kept in the project folder, which is on a network share, "
            "so they are copied there with it."
        ),
        fix="Set session_folder: work in automation.yaml to keep them on this computer only.",
    )


def test_check_session_folder_is_silent_for_local_project(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    linux_project = _make_project(repo, session_folder="project")
    assert (
        check_session_folder(
            linux_project,
            environ={"OneDrive": str(tmp_path / "OneDrive")},
            platform="linux",
            mounts="/dev/sda1 / ext4 rw 0 0\n",
        )
        == []
    )

    windows_project = _make_project(Path(r"C:\Repos\demo"), session_folder="project")
    assert (
        check_session_folder(
            windows_project,
            environ={"OneDrive": r"C:\Work\OneDrive"},
            platform="win32",
            drive_type=lambda _root: 3,
        )
        == []
    )


@pytest.mark.parametrize(
    ("project_root", "environ", "platform", "mounts", "drive_type"),
    [
        (Path(r"C:\Work\OneDrive\project"), {"OneDrive": r"C:\Work\OneDrive"}, "win32", None, None),
        (Path(r"\\fileserver\share\project"), {}, "win32", None, lambda _root: 3),
        (
            Path("/mnt/cifs/project"),
            {},
            "linux",
            "/dev/sda1 / ext4 rw 0 0\n//srv/share /mnt/cifs cifs rw 0 0\n",
            None,
        ),
    ],
    ids=["onedrive", "windows-unc", "linux-cifs"],
)
def test_check_session_folder_is_silent_when_sessions_live_in_work_folder(
    project_root: Path,
    environ: dict[str, str],
    platform: str,
    mounts: str | None,
    drive_type: Callable[[str], int | None] | None,
) -> None:
    project = _make_project(project_root, session_folder="work")

    assert (
        check_session_folder(
            project,
            environ=environ,
            platform=platform,
            mounts=mounts,
            drive_type=drive_type,
        )
        == []
    )


def test_run_checks_includes_session_folder_warning(tmp_path: Path) -> None:
    onedrive = tmp_path / "OneDrive"
    repo = onedrive / "repo"
    out_root = tmp_path / "out"
    work = tmp_path / "work"
    repo.mkdir(parents=True)
    out_root.mkdir()
    work.mkdir()

    project = _make_project(repo, allure_report=False, session_folder="project")
    folders = Folders(output_root=out_root, output=out_root / "demo", work=work)

    def http_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=_UnreadableBodyStream(), request=request)

    with httpx.Client(transport=httpx.MockTransport(http_handler)) as client:
        results = run_checks(
            project,
            folders,
            python_version=(3, 15, 3),
            which=lambda name: f"/usr/bin/{name}",
            run_command=lambda _args, _cwd: CommandOutput(returncode=0, stdout="git version 2.48"),
            chromium_launch=lambda: True,
            http_client=client,
            environ={"SHOP_TOKEN": "present-value", "DISPLAY": ":0", "OneDrive": str(onedrive)},
            platform="linux",
            mounts="/dev/sda1 / ext4 rw 0 0\n",
        )

    session_results = [r for r in results if r.name == "Session folder"]
    assert len(session_results) == 1
    assert session_results[0].status == "warning"
    assert "in OneDrive" in session_results[0].detail
