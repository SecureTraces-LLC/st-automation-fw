from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path

import pytest

from sta_fw.browser_modes import PROJECT_SESSIONS_DIRNAME, profile_busy_message
from sta_fw.config import (
    BROWSER_LOCATION_VARS,
    AppEnvironment,
    EnvironmentConfig,
    Project,
    ProjectSettings,
)
from sta_fw.dashboard.sign_in_browser import (
    CLOSED_MESSAGE,
    FAILED_MESSAGE,
    RUNNING_MESSAGE,
    SignInBrowserHolder,
    SignInBrowserState,
    build_launch,
    resolve_session_root,
)
from sta_fw.desktop import browser_environment, desktop_environment


class _FakeProcess:
    def __init__(self, returncode: int | None = None) -> None:
        self.returncode = returncode

    def poll(self) -> int | None:
        return self.returncode


def _project(root: Path, *, session_folder: str = "work") -> Project:
    settings = ProjectSettings.model_validate(
        {"name": "Browser Modes Demo", "session_folder": session_folder}
    )
    environments = {
        "qa": EnvironmentConfig(
            apps={
                "shop": AppEnvironment(ui_url="https://shop.example.test"),
                "portal": AppEnvironment(
                    ui_url="https://portal.example.test",
                    api_url="https://api.portal.example.test",
                ),
                "api_only": AppEnvironment(api_url="https://api.example.test"),
            }
        )
    }
    return Project(
        root=root,
        settings=settings,
        environments=environments,
        apps=("api_only", "portal", "shop"),
    )


def test_build_launch_uses_the_root_ui_urls_only_and_browser_env(tmp_path: Path) -> None:
    project = _project(tmp_path / "project", session_folder="work")
    work = tmp_path / "work"
    source_env = {
        "PATH": "/usr/bin",
        "DISPLAY": ":99",
        "SHOP_PASSWORD": "super-secret-value",
        "API_TOKEN": "another-secret",
    }

    command, env = build_launch(
        project,
        "qa",
        work,
        environ=source_env,
        python="/opt/python",
        platform="linux",
    )

    assert command == [
        "/opt/python",
        "-m",
        "sta_fw.sign_in_browser",
        "--root",
        str(work),
        "--url",
        "https://shop.example.test",
        "--url",
        "https://portal.example.test",
    ]
    assert "--channel" not in command
    assert env == browser_environment(source_env)
    assert "SHOP_PASSWORD" not in env
    assert "API_TOKEN" not in env


def test_browser_environment_passes_where_browsers_are_installed_and_no_secret() -> None:
    locations = {
        "PROGRAMFILES": "C:\\Program Files",
        "PROGRAMFILES(X86)": "C:\\Program Files (x86)",
        "PROGRAMW6432": "C:\\Program Files",
        "HOMEDRIVE": "C:",
        "PLAYWRIGHT_BROWSERS_PATH": "C:\\pw-browsers",
        "XDG_CONFIG_HOME": "/home/tester/.config",
    }
    source = {
        **locations,
        "PATH": "/usr/bin",
        "DISPLAY": ":99",
        "SHOP_PASSWORD": "super-secret-value",
        "QA_TOKEN": "another-secret",
    }

    env = browser_environment(source)

    assert set(BROWSER_LOCATION_VARS) == set(locations)
    assert env == {**desktop_environment(source), **locations}
    assert env["DISPLAY"] == ":99"
    assert "SHOP_PASSWORD" not in env
    assert "QA_TOKEN" not in env
    assert browser_environment({"PATH": "/usr/bin"}) == desktop_environment({"PATH": "/usr/bin"})


def test_build_launch_adds_channel_on_windows(tmp_path: Path) -> None:
    project = _project(tmp_path / "project", session_folder="project")

    command, _env = build_launch(
        project,
        "qa",
        project.root / PROJECT_SESSIONS_DIRNAME,
        environ={"PATH": "C:\\Windows"},
        python="python.exe",
        platform="win32",
    )

    assert command == [
        "python.exe",
        "-m",
        "sta_fw.sign_in_browser",
        "--root",
        str(project.root / PROJECT_SESSIONS_DIRNAME),
        "--channel",
        "msedge",
        "--url",
        "https://shop.example.test",
        "--url",
        "https://portal.example.test",
    ]


def test_holder_refuses_second_start_while_running_and_restarts_after_exit() -> None:
    started: list[tuple[list[str], dict[str, str]]] = []
    processes: list[_FakeProcess] = []

    def fake_start(command: Sequence[str], env: Mapping[str, str]) -> _FakeProcess:
        proc = _FakeProcess()
        started.append((list(command), dict(env)))
        processes.append(proc)
        return proc

    holder = SignInBrowserHolder(starter=fake_start)
    assert holder.state() == SignInBrowserState(running=False, message=None)

    assert holder.start(["python", "-m", "sta_fw.sign_in_browser"], {"PATH": "/usr/bin"}) is True
    assert holder.state() == SignInBrowserState(running=True, message=RUNNING_MESSAGE)

    assert holder.start(["python", "-m", "sta_fw.sign_in_browser"], {"PATH": "/usr/bin"}) is False
    assert len(started) == 1
    assert holder.state() == SignInBrowserState(running=True, message=RUNNING_MESSAGE)

    processes[0].returncode = 0
    assert holder.state() == SignInBrowserState(running=False, message=CLOSED_MESSAGE)

    assert holder.start(["python", "-m", "sta_fw.sign_in_browser"], {"PATH": "/usr/bin"}) is True
    assert len(started) == 2
    assert holder.state() == SignInBrowserState(running=True, message=RUNNING_MESSAGE)


@pytest.mark.parametrize(
    ("exit_code", "expected"),
    [
        (0, CLOSED_MESSAGE),
        (3, profile_busy_message()),
        (4, FAILED_MESSAGE),
        (1, FAILED_MESSAGE),
    ],
)
def test_holder_maps_exit_codes_to_messages(exit_code: int, expected: str) -> None:
    proc = _FakeProcess()
    holder = SignInBrowserHolder(starter=lambda _cmd, _env: proc)

    assert holder.start(["python"], {}) is True
    proc.returncode = exit_code

    assert holder.state() == SignInBrowserState(running=False, message=expected)


def test_holder_reports_failure_when_starter_raises_oserror() -> None:
    def broken_start(_command: Sequence[str], _env: Mapping[str, str]) -> _FakeProcess:
        raise OSError("cannot launch")

    holder = SignInBrowserHolder(starter=broken_start)

    assert holder.start(["python"], {}) is False
    assert holder.state() == SignInBrowserState(running=False, message=FAILED_MESSAGE)


def test_session_root_in_the_project_is_created_ignored_by_git(tmp_path: Path) -> None:
    project = _project(tmp_path / "project", session_folder="project")
    project.root.mkdir()
    environ = {"HOME": str(tmp_path / "home"), "STA_FW_WORK_FOLDER": str(tmp_path / "work")}

    root = resolve_session_root(project, environ)

    assert root == project.root / PROJECT_SESSIONS_DIRNAME
    assert (root / ".gitignore").read_text(encoding="utf-8") == "*\n"
