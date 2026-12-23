"""NiceGUI dashboard shell, its pages and what the dashboard does at start and close."""

from __future__ import annotations

import logging
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from functools import partial
from pathlib import Path
from threading import Thread
from typing import cast

from nicegui import app, run, ui
from starlette.responses import PlainTextResponse

from sta_fw.backup import (
    BACKUP_RESTORE_FALLBACK,
    BACKUP_WRITE_FALLBACK,
    backup_error_detail,
    restore_project_database,
    save_backup,
)
from sta_fw.config import ConfigError, Project
from sta_fw.dashboard.cases_page import render_cases_page
from sta_fw.dashboard.display import display_masker
from sta_fw.dashboard.guard import RequestGuard, validate_port
from sta_fw.dashboard.history_page import render_history_page
from sta_fw.dashboard.insights_page import render_insights_page
from sta_fw.dashboard.run_page import render_run_page
from sta_fw.dashboard.run_store import RUNS, stop_started_runs
from sta_fw.dashboard.setup_page import FolderOpener, render_setup_page
from sta_fw.dashboard.sources import DASHBOARD_TITLE, load_configuration, work_folder_problem
from sta_fw.dashboard.styles import DASHBOARD_CSS
from sta_fw.dashboard.switch_page import render_switch_page
from sta_fw.dashboard.upgrade_guard import (
    INSTANCE_PATH,
    UPDATE_WATCH,
    UPDATED_MESSAGE,
    forget_instance,
    record_instance,
)
from sta_fw.dashboard.waiting_notice import render_waiting_notice
from sta_fw.database import DatabaseError, database_path
from sta_fw.desktop import desktop_environment
from sta_fw.folders import Folders
from sta_fw.runner import recover_abandoned_runs
from sta_fw.setup_checks import WhichLookup

_LOG = logging.getLogger(__name__)
_DASHBOARD_STATE: dict[str, Path | None] = {"project_root": None}
_INSTANCE_TOKEN: dict[str, str] = {}
_PRIMARY_COLOR = "#1e40af"
_HISTORY_FALLBACK = "Could not read the local run history"
# Long enough for a stopped run to finalise, publish (an Allure build may take 60 s) and back
# up (a locked database is given 60 s), short enough that a stuck run never blocks closing.
_STOP_RUNS_TIMEOUT_S = 180.0
_NAV_LINKS = (
    ("Setup", "/setup", "setup"),
    ("Cases", "/cases", "cases"),
    ("Run", "/run", "run"),
    ("History", "/history", "history"),
    ("Insights", "/insights", "insights"),
    ("Switch project", "/switch-project", "switch"),
)


def _spawn_detached(
    args: Sequence[str],
    *,
    environ: Mapping[str, str] | None = None,
    runner: Callable[..., object] | None = None,
) -> None:
    env = desktop_environment(os.environ if environ is None else environ)
    launch = subprocess.Popen if runner is None else runner
    creationflags = 0
    if sys.platform == "win32":
        creationflags = subprocess.CREATE_NO_WINDOW
    started = launch(
        list(args),
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=sys.platform != "win32",
        creationflags=creationflags,
    )
    if isinstance(started, subprocess.Popen):
        Thread(target=started.wait, daemon=True).start()


def _open_desktop_path(
    path: Path,
    *,
    verb: str,
    platform: str,
    which: WhichLookup,
    spawn: Callable[[Sequence[str]], object] | None,
    startfile: Callable[[str, str], object] | None,
) -> None:
    target = str(path.absolute())
    if platform == "win32":
        if startfile is not None:
            startfile(target, verb)
            return
        args = [
            sys.executable,
            "-I",
            "-S",
            "-c",
            "import os, sys; os.startfile(sys.argv[1], sys.argv[2])",
            target,
            verb,
        ]
        if spawn is not None:
            outcome = spawn(args)
        elif sys.platform == "win32":
            try:
                outcome = subprocess.run(  # noqa: S603
                    args,
                    env=desktop_environment(os.environ),
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    creationflags=subprocess.CREATE_NO_WINDOW,
                    timeout=15,
                    check=False,
                )
            except subprocess.TimeoutExpired:
                raise OSError("Desktop opener did not respond") from None
        else:
            raise OSError("Desktop opener is not available on this platform")
        if isinstance(outcome, subprocess.CompletedProcess) and outcome.returncode != 0:
            raise OSError("Desktop opener failed")
        return
    launcher = _spawn_detached if spawn is None else spawn
    command = "open" if platform == "darwin" else "xdg-open"
    executable = which(command)
    if executable is None:
        raise OSError(f"{command} is not installed")
    launcher([executable, target])


def open_in_file_manager(
    path: Path,
    *,
    platform: str = sys.platform,
    which: WhichLookup = shutil.which,
    spawn: Callable[[Sequence[str]], object] | None = None,
    startfile: Callable[[str, str], object] | None = None,
) -> None:
    if not path.exists():
        raise FileNotFoundError("Folder does not exist")
    if not path.is_dir():
        raise NotADirectoryError("Path is not a folder")
    _open_desktop_path(
        path, verb="explore", platform=platform, which=which, spawn=spawn, startfile=startfile
    )


def open_artifact_file(
    path: Path,
    *,
    platform: str = sys.platform,
    which: WhichLookup = shutil.which,
    spawn: Callable[[Sequence[str]], object] | None = None,
) -> None:
    if not path.is_file(follow_symlinks=False):
        raise FileNotFoundError("File is missing")
    _open_desktop_path(
        path, verb="open", platform=platform, which=which, spawn=spawn, startfile=None
    )


def _render_shell(title: str, project_root: Path, *, active: str) -> ui.label:
    ui.colors(primary=_PRIMARY_COLOR)
    ui.add_css(DASHBOARD_CSS)
    # Quasar's q-page already renders the page's single <main> landmark; target it directly.
    page_children = ui.context.client.page_container.default_slot.children
    if page_children:
        page_children[0].props('id="main-content" tabindex="-1"')
    with ui.header().classes("sta-header"):
        skip_link = ui.link("Skip to main content", "#main-content").classes("sta-skip-link")
        skip_link.on("click", js_handler="() => document.getElementById('main-content')?.focus()")
        heading = ui.label(title).classes("sta-project").props('role="heading" aria-level="1"')
        with ui.element("nav").props('aria-label="Main"').classes("sta-nav"):
            for text, target, name in _NAV_LINKS:
                link = ui.link(text, target).classes("sta-nav-link")
                if active == name:
                    ui.page_title(f"{text} - {title}")
                    link.props('aria-current="page"')
    render_waiting_notice(project_root)
    _render_update_notice()
    return heading


def _render_update_notice() -> None:
    notice = ui.label(UPDATED_MESSAGE).classes("sta-panel sta-update-notice font-semibold")
    notice.props('role="alert"')
    notice.set_visibility(UPDATE_WATCH.changed())

    def check() -> None:
        if not notice.is_deleted and UPDATE_WATCH.changed():
            notice.set_visibility(True)

    ui.timer(5.0, check)


async def _instance_answer() -> PlainTextResponse:
    return PlainTextResponse(_INSTANCE_TOKEN.get("token", ""))


def _restore_database_on_start(project: Project, folders: Folders) -> bool:
    """Whether this session can safely import history and back it up."""
    try:
        problem = work_folder_problem(folders, project.root)
        if problem is not None:
            _LOG.warning("Skipping database restore: %s", problem)
            return False
        restore_project_database(folders)
        return True
    except Exception as exc:
        _LOG.warning(
            "Database restore failed: %s", backup_error_detail(exc, BACKUP_RESTORE_FALLBACK)
        )
        return False


def _backup_database_on_close(project_root: Path) -> Path | None:
    try:
        project, folders, error = load_configuration(project_root)
        if error is not None or project is None or folders is None:
            return None
        db_path = database_path(folders.work)
        if not db_path.is_file():
            return None
    except Exception as exc:
        _LOG.warning(
            "Database backup on close failed: %s", backup_error_detail(exc, BACKUP_WRITE_FALLBACK)
        )
        return None
    outcome = save_backup(db_path, folders, project.root)
    if outcome.skipped is not None:
        _LOG.warning("Skipping database backup on close: %s", outcome.skipped)
    if outcome.failed is not None:
        _LOG.warning("Database backup on close failed: %s", outcome.failed)
    return outcome.path


def _start_up_error_detail(exc: Exception) -> str:
    """A one-line reason for a failed start-up step that names no folder of the user's."""
    if isinstance(exc, OSError):
        detail = exc.strerror if exc.errno is not None and exc.strerror else ""
    elif isinstance(exc, ConfigError | DatabaseError | sqlite3.Error):
        detail = str(exc)
    else:
        detail = type(exc).__name__
    return detail or _HISTORY_FALLBACK


def _recover_abandoned_runs_on_start(project_root: Path) -> list[str]:
    try:
        return recover_abandoned_runs(project_root)
    except (ConfigError, DatabaseError, sqlite3.Error, OSError) as exc:
        _LOG.warning("Closing abandoned runs failed: %s", _start_up_error_detail(exc))
        return []


def _stop_runs_on_close(timeout_s: float = _STOP_RUNS_TIMEOUT_S) -> None:
    runs = RUNS.close()
    if not runs:
        return
    _LOG.warning("Stopping %d run(s) started here (up to %g s)", len(runs), timeout_s)
    ended, left = stop_started_runs(runs, timeout_s)
    for run_id in ended:
        _LOG.warning("Stopped run %s because the dashboard is closing", run_id)
    for run_id in left:
        _LOG.warning(
            "Run %s did not finish stopping within %g s; the next start closes it as interrupted",
            run_id,
            timeout_s,
        )


async def _close_on_shutdown() -> None:
    """Runs never outlive the dashboard, and the close backup holds how they ended."""
    try:
        await run.io_bound(_stop_runs_on_close)
    except Exception as exc:
        _LOG.warning("Stopping dashboard runs on close failed: %s", type(exc).__name__)
    project_root = _DASHBOARD_STATE["project_root"]
    if project_root is None:
        return
    await run.io_bound(_backup_database_on_close, project_root)


async def _sync_runs_on_start(project: Project, folders: Folders) -> None:
    from sta_fw.publish import import_published_runs, publish_pending

    try:
        await run.io_bound(publish_pending, project, folders)
    except Exception as exc:
        _LOG.warning("Publishing pending runs failed: %s", _start_up_error_detail(exc))
    try:
        await run.io_bound(import_published_runs, project, folders)
    except Exception as exc:
        _LOG.warning("Importing published runs failed: %s", _start_up_error_detail(exc))


def build_dashboard(
    project_root: Path,
    port: int,
    *,
    folder_opener: FolderOpener = open_in_file_manager,
    backup_on_close: bool = True,
    project_title: str = DASHBOARD_TITLE,
) -> None:
    valid_port = validate_port(port)
    app.user_middleware = [
        m for m in app.user_middleware if cast(object, m.cls) is not RequestGuard
    ]
    app.add_middleware(RequestGuard, port=valid_port)
    _DASHBOARD_STATE["project_root"] = project_root if backup_on_close else None
    if _close_on_shutdown not in app._shutdown_handlers:
        app.on_shutdown(_close_on_shutdown)
    render_shell = partial(_render_shell, project_title, project_root)
    if not any(getattr(route, "path", None) == INSTANCE_PATH for route in app.routes):
        app.add_api_route(INSTANCE_PATH, _instance_answer, methods=["GET"])

    @ui.page("/")
    def index() -> None:
        render_setup_page(project_root, render_shell, folder_opener)

    @ui.page("/setup")
    def setup() -> None:
        render_setup_page(project_root, render_shell, folder_opener)

    @ui.page("/cases")
    def cases() -> None:
        render_cases_page(project_root, render_shell)

    @ui.page("/run")
    def current_run() -> None:
        render_run_page(project_root, render_shell, None, folder_opener)

    @ui.page("/run/{run_id}")
    def run_by_id(run_id: str) -> None:
        render_run_page(project_root, render_shell, run_id, folder_opener)

    @ui.page("/history")
    def history() -> None:
        render_history_page(project_root, render_shell, open_artifact_file, folder_opener)

    @ui.page("/insights")
    def insights() -> None:
        render_insights_page(project_root, render_shell)

    @ui.page("/switch-project")
    def switch_project() -> None:
        render_switch_page(project_root, render_shell)


def _close_on_hangup(_signum: int, _frame: object) -> None:
    signal.raise_signal(signal.SIGTERM)


def run_dashboard(
    project_root: Path,
    port: int,
    open_browser: bool = True,
    *,
    folder_opener: FolderOpener = open_in_file_manager,
) -> None:
    valid_port = validate_port(port)
    project, folders, error = load_configuration(project_root)
    project_title = (
        DASHBOARD_TITLE
        if project is None
        else display_masker(project, os.environ).mask_whole(project.settings.name)
    )
    backup_on_close = True
    if error is None and project is not None and folders is not None:
        backup_on_close = _restore_database_on_start(project, folders)
        if backup_on_close:
            _recover_abandoned_runs_on_start(project_root)
            app.on_startup(partial(_sync_runs_on_start, project, folders))
    build_dashboard(
        project_root,
        valid_port,
        folder_opener=folder_opener,
        backup_on_close=backup_on_close,
        project_title=project_title,
    )
    fingerprint = UPDATE_WATCH.start(project_root)
    _INSTANCE_TOKEN["token"] = record_instance(project_root, valid_port, fingerprint)
    handle_hangup = sys.platform != "win32" and signal.getsignal(signal.SIGHUP) is signal.SIG_DFL
    if sys.platform != "win32" and handle_hangup:
        # A closed terminal sends SIGHUP, which uvicorn leaves fatal; as SIGTERM it closes the
        # dashboard the way Ctrl+C does, so its runs are stopped and backed up.
        signal.signal(signal.SIGHUP, _close_on_hangup)
    try:
        ui.run(
            host="127.0.0.1",
            port=valid_port,
            reload=False,
            show=open_browser,
            title=DASHBOARD_TITLE,
            show_welcome_message=False,
            language="en-US",
        )
    finally:
        forget_instance(project_root, _INSTANCE_TOKEN.pop("token", ""))
        if sys.platform != "win32" and handle_hangup:
            signal.signal(signal.SIGHUP, signal.SIG_DFL)
