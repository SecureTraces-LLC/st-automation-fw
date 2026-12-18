"""Dashboard-wide launcher and state holder for the sign-in browser child process."""

from __future__ import annotations

import os
import subprocess
import sys
import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from sta_fw.browser_modes import (
    profile_channel,
    profile_in_use_message,
    profile_lock,
    session_root,
)
from sta_fw.config import ConfigError, Project
from sta_fw.dashboard.sources import work_folder_problem
from sta_fw.desktop import desktop_environment
from sta_fw.folders import resolve_folders
from sta_fw.sign_in_browser import EXIT_CLOSED, EXIT_IN_USE

RUNNING_MESSAGE = "The sign-in browser is open. Sign in to each app, then close it."
CLOSED_MESSAGE = "The sign-in browser is closed. You can start the run."
FAILED_MESSAGE = "The sign-in browser could not start."


class SignInProcess(Protocol):
    def poll(self) -> int | None: ...


type ProcessStarter = Callable[[Sequence[str], Mapping[str, str]], SignInProcess]


@dataclass(frozen=True)
class SignInBrowserState:
    running: bool
    message: str | None = None


def exit_message(exit_code: int) -> str:
    if exit_code == EXIT_CLOSED:
        return CLOSED_MESSAGE
    if exit_code == EXIT_IN_USE:
        return profile_in_use_message()
    return FAILED_MESSAGE


def environment_ui_urls(project: Project, env_name: str) -> list[str]:
    environment = project.environments[env_name]
    return [app.ui_url for app in environment.apps.values() if app.ui_url is not None]


def sign_in_browser_command(
    root: Path,
    urls: Sequence[str],
    *,
    python: str | Path = sys.executable,
    channel: str | None = None,
) -> list[str]:
    command = [str(python), "-m", "sta_fw.sign_in_browser", "--root", str(root)]
    if channel is not None:
        command.extend(["--channel", channel])
    for url in urls:
        command.extend(["--url", url])
    return command


def build_launch(
    project: Project,
    env_name: str,
    work_folder: Path,
    *,
    environ: Mapping[str, str] = os.environ,
    python: str | Path = sys.executable,
    platform: str = sys.platform,
) -> tuple[list[str], dict[str, str]]:
    root = session_root(project.root, work_folder, project.settings.session_folder)
    urls = environment_ui_urls(project, env_name)
    command = sign_in_browser_command(
        root,
        urls,
        python=python,
        channel=profile_channel(platform),
    )
    return command, desktop_environment(environ)


def resolve_session_root(project: Project, environ: Mapping[str, str] = os.environ) -> Path:
    folders = resolve_folders(project, environ=environ)
    if project.settings.session_folder == "work":
        problem = work_folder_problem(folders, project.root, environ)
        if problem is not None:
            raise ConfigError(problem)
    return session_root(project.root, folders.work, project.settings.session_folder)


def profile_is_free(project: Project, environ: Mapping[str, str] = os.environ) -> bool:
    root = resolve_session_root(project, environ)
    with profile_lock(root) as locked:
        return locked


def _default_start(command: Sequence[str], env: Mapping[str, str]) -> SignInProcess:
    creationflags = 0
    if sys.platform == "win32":
        creationflags = subprocess.CREATE_NO_WINDOW
    return subprocess.Popen(  # noqa: S603
        list(command),
        env=dict(env),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=sys.platform != "win32",
        creationflags=creationflags,
    )


class SignInBrowserHolder:
    """Tracks the single sign-in browser process started from this dashboard."""

    def __init__(self, starter: ProcessStarter = _default_start) -> None:
        self._starter = starter
        self._lock = threading.Lock()
        self._process: SignInProcess | None = None
        self._message: str | None = None

    def _refresh_locked(self) -> None:
        if self._process is None:
            return
        code = self._process.poll()
        if code is not None:
            self._process = None
            self._message = exit_message(code)

    def state(self) -> SignInBrowserState:
        with self._lock:
            self._refresh_locked()
            if self._process is not None:
                return SignInBrowserState(running=True, message=RUNNING_MESSAGE)
            return SignInBrowserState(running=False, message=self._message)

    def start(self, command: Sequence[str], env: Mapping[str, str]) -> bool:
        with self._lock:
            self._refresh_locked()
            if self._process is not None:
                return False
            try:
                self._process = self._starter(command, env)
            except OSError:
                self._message = FAILED_MESSAGE
                return False
            self._message = RUNNING_MESSAGE
            return True


SIGN_IN_BROWSER = SignInBrowserHolder()


def launch_sign_in_browser(
    project: Project,
    env_name: str,
    *,
    holder: SignInBrowserHolder | None = None,
    environ: Mapping[str, str] = os.environ,
) -> SignInBrowserState:
    target = SIGN_IN_BROWSER if holder is None else holder
    current = target.state()
    if current.running:
        return current
    try:
        folders = resolve_folders(project, environ=environ)
        if project.settings.session_folder == "work":
            problem = work_folder_problem(folders, project.root, environ)
            if problem is not None:
                return SignInBrowserState(running=False, message=FAILED_MESSAGE)
        command, env = build_launch(project, env_name, folders.work, environ=environ)
    except ConfigError, OSError:
        return SignInBrowserState(running=False, message=FAILED_MESSAGE)
    target.start(command, env)
    return target.state()
