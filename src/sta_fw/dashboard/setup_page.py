"""The Setup page: the project's folders, the setup checks and their install fixes."""

from __future__ import annotations

import os
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from queue import SimpleQueue

from nicegui import run, ui

from sta_fw.config import CONFIG_READ_ERROR
from sta_fw.dashboard.display import display_masker
from sta_fw.dashboard.setup_editors import OutputFolderPicker, PasswordsPanel
from sta_fw.dashboard.sources import DASHBOARD_TITLE, load_configuration
from sta_fw.dashboard.widgets import ShellRenderer, focus, heading, page_heading, set_project_title
from sta_fw.folders import Folders
from sta_fw.setup_checks import (
    CheckResult,
    CheckStatus,
    InstallFix,
    run_checks,
    summarize_checks,
)
from sta_fw.setup_fixes import (
    install_in_progress,
    install_outcome,
    install_revision,
    run_install_fix,
)

type FolderOpener = Callable[[Path], None]
type SnapshotCollector = Callable[[Path], object]

_LOADING_FOLDER_TEXT = "Loading..."
_UNAVAILABLE_FOLDER_TEXT = "Fix the project settings to see this folder."

_CHECK_NAMES = {
    "Locked packages": "Required packages",
    "Playwright browser": "Test browser (Playwright)",
}
_CHECK_DETAILS = {
    "In sync with uv.lock": "Installed packages match uv.lock.",
    "Environment is out of sync with uv.lock": "Installed packages do not match uv.lock.",
    "Could not verify locked packages with uv": "Could not use uv to check the installed packages.",
    "Writable": "Reports can be saved here.",
    "Local folder is valid": "Run files can be saved on this computer.",
}
_FIX_COMMANDS = {"uv sync", "uv run playwright install chromium"}

_STATUS_TEXT: dict[CheckStatus, str] = {
    "ok": "OK",
    "warning": "Warning",
    "failed": "Failed",
}

_STATUS_CLASS: dict[CheckStatus, str] = {
    "ok": "sta-status-ok",
    "warning": "sta-status-warning",
    "failed": "sta-status-failed",
}


@dataclass(frozen=True)
class SetupSnapshot:
    title: str
    folders: Folders | None
    results: list[CheckResult]


def _collect_setup_snapshot(project_root: Path) -> SetupSnapshot:
    project, folders, error = load_configuration(project_root)
    title = (
        DASHBOARD_TITLE
        if project is None
        else display_masker(project, os.environ).mask_whole(project.settings.name)
    )
    if error is not None or project is None or folders is None:
        detail = error if error is not None else CONFIG_READ_ERROR
        return SetupSnapshot(
            title=title,
            folders=None,
            results=[
                CheckResult(
                    name="Project settings",
                    status="failed",
                    detail=detail,
                    fix="Fix automation.yaml or files in environments, then select Check again.",
                )
            ],
        )
    results = run_checks(project, folders)
    return SetupSnapshot(title=title, folders=folders, results=results)


def _setup_error_snapshot() -> SetupSnapshot:
    return SetupSnapshot(
        title=DASHBOARD_TITLE,
        folders=None,
        results=[
            CheckResult(
                name="Setup",
                status="failed",
                detail="Could not finish the setup checks.",
                fix="Select Check again",
            )
        ],
    )


def _safe_collect_snapshot(
    project_root: Path,
    *,
    collector: SnapshotCollector = _collect_setup_snapshot,
) -> SetupSnapshot:
    try:
        result = collector(project_root)
    except Exception:
        return _setup_error_snapshot()
    return result if isinstance(result, SetupSnapshot) else _setup_error_snapshot()


def _render_results_rows(
    tbody: ui.element, results: Sequence[CheckResult], confirm: Callable[[InstallFix], None]
) -> dict[str, ui.button]:
    buttons: dict[str, ui.button] = {}
    tbody.clear()
    with tbody:
        for result in results:
            with ui.element("tr"):
                with ui.element("td"):
                    ui.label(_CHECK_NAMES.get(result.name, result.name))
                with ui.element("td"):
                    ui.label(_STATUS_TEXT[result.status]).classes(_STATUS_CLASS[result.status])
                with ui.element("td"):
                    ui.label(_CHECK_DETAILS.get(result.detail, result.detail))
                with ui.element("td"):
                    if result.install is not None:
                        fix = result.install
                        buttons[fix.tool] = ui.button(
                            f"Fix {fix.tool}", on_click=partial(confirm, fix)
                        ).props("outline")
                    else:
                        ui.label(
                            f"Run {result.fix} in a terminal."
                            if result.fix in _FIX_COMMANDS
                            else result.fix
                        )
    return buttons


def render_setup_page(
    project_root: Path, render_shell: ShellRenderer, folder_opener: FolderOpener
) -> None:
    project_heading = render_shell(active="setup")

    folder_state: dict[str, Path | None] = {"output": None, "work": None}
    checking = False
    installing = False
    selected: InstallFix | None = None
    confirmation_revision = 0
    fix_buttons: dict[str, ui.button] = {}
    create_buttons: dict[str, ui.button] = {}
    output: SimpleQueue[str] = SimpleQueue()

    async def open_folder(key: str) -> None:
        target = folder_state.get(key)
        if target is None:
            return
        try:
            await run.io_bound(folder_opener, target)
        except FileNotFoundError:
            create_buttons[key].set_visibility(True)
            status_label.set_text(
                "This folder does not exist yet. The first run creates it, or select "
                "Create folder to make it now."
            )
        except NotADirectoryError:
            status_label.set_text("This path points to a file. Check the folder setting.")
        except OSError:
            status_label.set_text("Could not open the folder. Try opening the path shown above.")

    async def create_folder(key: str) -> None:
        target = folder_state.get(key)
        if target is None:
            return
        try:
            await run.io_bound(partial(target.mkdir, parents=True, exist_ok=True))
        except OSError:
            status_label.set_text(
                "Could not create the folder. Check that the drive is connected and that you "
                "may write there."
            )
            return
        create_buttons[key].set_visibility(False)
        status_label.set_text("Created the folder.")
        await open_folder(key)

    def copy_path(key: str) -> None:
        target = folder_state.get(key)
        if target is None:
            return
        ui.clipboard.write(str(target))
        status_label.set_text("Copied the folder's path. Paste it into File Explorer.")

    def sync_buttons() -> None:
        locally_busy = checking or installing or selected is not None
        check_again.props["aria-disabled"] = "true" if locally_busy else "false"
        busy = locally_busy or install_in_progress()
        for button in fix_buttons.values():
            button.set_enabled(not busy)
        run_button.set_enabled(not install_in_progress())

    def confirm(fix: InstallFix) -> None:
        nonlocal selected, confirmation_revision
        if checking or installing or selected is not None or install_in_progress():
            return
        selected = fix
        confirmation_revision = install_revision()
        confirmation_heading.set_text(f"Install {fix.tool}")
        command_label.set_text(fix.command)
        confirmation.set_visibility(True)
        sync_buttons()
        focus(confirmation_heading)

    def restore_focus(tool: str) -> None:
        button = fix_buttons.get(tool)
        focus(button if button is not None and button.enabled else check_again)

    def cancel() -> None:
        nonlocal selected
        fix = selected
        if fix is None:
            return
        selected = None
        confirmation.set_visibility(False)
        sync_buttons()
        restore_focus(fix.tool)

    def flush_output() -> None:
        parts = []
        while not output.empty():
            parts.append(output.get_nowait())
        if parts:
            with output_log:
                ui.label("".join(parts)).classes("whitespace-pre-wrap sta-mono sta-detail")

    async def close_stale_confirmation() -> bool:
        nonlocal selected
        fix = selected
        if fix is None or confirmation_revision == install_revision():
            return False
        selected = None
        confirmation.set_visibility(False)
        await refresh_checks()
        if not confirmation.is_deleted:
            restore_focus(fix.tool)
        return True

    async def update_install_ui() -> None:
        sync_buttons()
        flush_output()
        await close_stale_confirmation()

    async def install() -> None:
        nonlocal selected, installing
        fix = selected
        if fix is None or installing or install_in_progress():
            return
        if await close_stale_confirmation():
            return
        selected = None
        installing = True
        confirmation.set_visibility(False)
        output_log.clear()
        install_status.set_text(f"Installing {fix.tool}…")
        progress.set_visibility(True)
        sync_buttons()
        focus(progress_heading)
        try:
            try:
                error = await run.io_bound(run_install_fix, fix, project_root, output.put)
            except Exception:
                error = f"Could not run {fix.tool} installer"
            if progress.is_deleted:
                return
            flush_output()
            install_status.set_text(f"Checking {fix.tool} installation…")
            results = await load_checks()
            if not progress.is_deleted:
                install_status.set_text(install_outcome(fix, error, results))
        finally:
            installing = False
            if not progress.is_deleted:
                sync_buttons()
                restore_focus(fix.tool)

    with ui.element("div").classes("sta-page"):
        page_heading(
            "Setup",
            "Check that this computer is ready. Fix any failed checks before running cases.",
        )

        with ui.element("div").classes("sta-folders"):
            with ui.element("section").classes("sta-panel").props('aria-label="Output folder"'):
                heading("Output folder (shared reports)", 3).classes("sta-folder-title")
                output_path_label = ui.label(_LOADING_FOLDER_TEXT).classes("sta-mono sta-detail")
                with ui.row().classes("items-center gap-2") as output_actions:
                    ui.button("Open output folder", on_click=partial(open_folder, "output")).props(
                        "outline"
                    )
                    ui.button("Copy path", on_click=partial(copy_path, "output")).props(
                        'outline aria-label="Copy path of the output folder"'
                    )
                    create_buttons["output"] = ui.button(
                        "Create folder", on_click=partial(create_folder, "output")
                    ).props('outline aria-label="Create folder: the output folder"')
                    create_buttons["output"].set_visibility(False)
                    choose_output_btn = ui.button(
                        "Choose folder…", on_click=lambda: choose_output()
                    ).props('outline aria-label="Choose folder… for the output folder"')
                output_actions.set_visibility(False)

            with ui.element("section").classes("sta-panel").props('aria-label="Work folder"'):
                heading("Work folder (local run files)", 3).classes("sta-folder-title")
                work_path_label = ui.label(_LOADING_FOLDER_TEXT).classes("sta-mono sta-detail")
                with ui.row().classes("items-center gap-2") as work_actions:
                    ui.button("Open work folder", on_click=partial(open_folder, "work")).props(
                        "outline"
                    )
                    ui.button("Copy path", on_click=partial(copy_path, "work")).props(
                        'outline aria-label="Copy path of the work folder"'
                    )
                    create_buttons["work"] = ui.button(
                        "Create folder", on_click=partial(create_folder, "work")
                    ).props('outline aria-label="Create folder: the work folder"')
                    create_buttons["work"].set_visibility(False)
                work_actions.set_visibility(False)

        def report(message: str) -> None:
            if not status_label.is_deleted:
                status_label.set_text(message)

        picker = OutputFolderPicker(
            project_root, lambda: folder_saved(), choose_output_btn, lambda text: report(text)
        )
        picker.build()

        async def choose_output() -> None:
            await picker.open(folder_state.get("output"))

        async def folder_saved() -> None:
            await refresh_checks()
            if not status_label.is_deleted:
                status_label.set_text(
                    "Saved the output folder for this computer. New runs share their reports "
                    "there; runs shared before stay in the old folder."
                )

        async def load_checks() -> list[CheckResult]:
            nonlocal fix_buttons
            status_label.set_text("Checking this computer…")
            try:
                snapshot = await run.io_bound(_safe_collect_snapshot, project_root)
            except Exception:
                snapshot = _setup_error_snapshot()
            if status_label.is_deleted:
                return []
            set_project_title(project_heading, snapshot.title, "Setup")
            if snapshot.folders is not None:
                folder_state["output"] = snapshot.folders.output
                folder_state["work"] = snapshot.folders.work
                output_path_label.set_text(str(snapshot.folders.output))
                work_path_label.set_text(str(snapshot.folders.work))
                output_actions.set_visibility(True)
                work_actions.set_visibility(True)
            else:
                folder_state["output"] = None
                folder_state["work"] = None
                output_path_label.set_text(_UNAVAILABLE_FOLDER_TEXT)
                work_path_label.set_text(_UNAVAILABLE_FOLDER_TEXT)
                output_actions.set_visibility(False)
                work_actions.set_visibility(False)
            fix_buttons = _render_results_rows(tbody, snapshot.results, confirm)
            status_label.set_text(summarize_checks(snapshot.results))
            await passwords.refresh()
            return snapshot.results

        async def refresh_checks() -> None:
            nonlocal checking
            if checking or installing or selected is not None:
                return
            checking = True
            sync_buttons()
            try:
                await load_checks()
            finally:
                checking = False
                if not status_label.is_deleted:
                    sync_buttons()

        with ui.row().classes("items-center gap-4"):
            check_again = ui.button("Check again", on_click=refresh_checks)
            status_label = ui.label("Checking this computer…").props(
                'role="status" aria-live="polite"'
            )

        with ui.element("section").classes("sta-panel") as confirmation:
            confirmation_heading = ui.label("").props('role="heading" aria-level="3" tabindex="-1"')
            confirmation.props(f'aria-labelledby="{confirmation_heading.html_id}"')
            command_label = ui.label("").classes("sta-mono whitespace-pre-wrap break-all")
            with ui.row().classes("gap-2"):
                ui.button("Cancel", on_click=cancel).props("outline")
                run_button = ui.button("Install", on_click=install).props(
                    f'aria-describedby="{command_label.html_id}"'
                )
        confirmation.set_visibility(False)

        with ui.element("section").classes("sta-panel") as progress:
            progress_heading = ui.label("Installation").props(
                'role="heading" aria-level="3" tabindex="-1"'
            )
            progress.props(f'aria-labelledby="{progress_heading.html_id}"')
            install_status = ui.label("").props('aria-live="polite"')
            output_log = (
                ui.element("div")
                .classes("max-h-64 overflow-auto p-1")
                .props('role="log" aria-label="Installer output" aria-live="polite" tabindex="0"')
            )
        progress.set_visibility(False)

        with (
            ui.element("div")
            .classes("sta-table-wrap w-full")
            .props('role="region" aria-label="Setup checks" tabindex="0"'),
            ui.element("table").classes("sta-table"),
        ):
            with ui.element("caption").classes("sta-table-caption"):
                ui.label("Setup checks")
            with ui.element("thead"), ui.element("tr"):
                for header_text in ("Check", "Status", "What we found", "What to do"):
                    with ui.element("th").props('scope="col"'):
                        ui.label(header_text)
            tbody = ui.element("tbody")

        passwords = PasswordsPanel(project_root, refresh_checks, report)
        passwords.build()

        # Defer the initial check pass until the page renders so the event loop stays responsive.
        ui.timer(0.05, refresh_checks, once=True)
        ui.timer(0.1, update_install_ui)
