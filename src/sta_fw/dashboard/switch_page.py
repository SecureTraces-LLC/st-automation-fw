"""The Switch project page: pick another project folder and hand it to the launcher."""

from __future__ import annotations

import asyncio
import os
from collections.abc import Callable, Mapping
from functools import partial
from pathlib import Path

from nicegui import app, run, ui

from sta_fw.dashboard.project_switch import (
    MAX_LISTED_FOLDERS,
    FolderEntry,
    FolderListing,
    ProjectChoice,
    SwitchError,
    absolute_folder,
    inspect_project,
    launcher_name,
    list_folders,
    request_switch,
    switch_file,
)
from sta_fw.dashboard.run_store import RUNS
from sta_fw.dashboard.widgets import (
    ShellRenderer,
    TextTag,
    focus,
    heading,
    labelled_text,
    page_heading,
    set_input_value,
    status_line,
)
from sta_fw.setup_fixes import install_in_progress

type Closer = Callable[[], None]

# Long enough for the browser to show the closing message before the connection drops.
_CLOSE_DELAY_S = 1.0


class _SwitchPage:
    def __init__(self, project_root: Path, target: Path, close_dashboard: Closer) -> None:
        self.project_root = project_root
        self.target = target
        self.close_dashboard = close_dashboard
        self.path_text = str(project_root.parent)
        self.listing: FolderListing | None = None
        self.choice: ProjectChoice | None = None
        self.busy = False
        self.closing = False

    def build(self) -> None:
        with ui.row().classes("items-end gap-3"):
            self.path_control = labelled_text(
                "Folder path", value=self.path_text, on_change=self.set_path_text
            )
            self.show_button = ui.button("Show folders", on_click=self.show_typed)
            self.up_button = ui.button("Up one folder", on_click=self.show_parent).props("outline")
        self.status = status_line("")
        self.listing_area = ui.column().classes("w-full min-w-0 gap-2")

        with ui.element("section").classes("sta-panel") as self.confirmation:
            self.confirmation_heading = ui.label("").props(
                'role="heading" aria-level="3" tabindex="-1"'
            )
            self.confirmation.props(f'aria-labelledby="{self.confirmation_heading.html_id}"')
            self.confirmation_path = ui.label("").classes("sta-mono sta-detail break-all")
            TextTag(
                "p",
                "Opening a project runs its code on this computer. Open only projects you trust.",
            )
            TextTag(
                "p",
                "This dashboard closes. The launcher window then prepares the project and opens"
                " its dashboard in a new tab.",
            )
            with ui.row().classes("gap-2"):
                self.cancel_button = ui.button("Cancel", on_click=self.cancel).props("outline")
                self.open_button = ui.button("Open project", on_click=self.open_project)
        self.confirmation.set_visibility(False)
        ui.timer(0.05, partial(self.show, Path(self.path_text)), once=True)

    def set_path_text(self, value: str) -> None:
        self.path_text = value

    def lock(self, busy: bool) -> None:
        # aria-disabled, not disabled: a disabled button drops keyboard focus to the page start.
        self.busy = busy
        enabled = not busy and not self.closing
        has_parent = self.listing is not None and self.listing.parent is not None
        for button, usable in (
            (self.show_button, enabled),
            (self.up_button, enabled and has_parent),
            (self.cancel_button, enabled),
            (self.open_button, enabled),
        ):
            button.props["aria-disabled"] = "false" if usable else "true"
        self.path_control.props.set_bool("readonly", not enabled)

    async def show_typed(self) -> None:
        try:
            folder = absolute_folder(self.path_text)
        except SwitchError as exc:
            self.status.set_text(str(exc))
            return
        await self.show(folder)

    async def show_parent(self) -> None:
        if self.listing is not None and self.listing.parent is not None:
            await self.show(self.listing.parent)

    async def open_folder(self, folder: Path) -> None:
        if await self.show(folder):
            focus(self.listing_heading)

    async def show(self, folder: Path) -> bool:
        if self.busy or self.closing:
            return False
        self.lock(True)
        self.status.set_text("Reading the folder…")
        try:
            listing = await run.io_bound(list_folders, folder)
        except SwitchError as exc:
            if not self.status.is_deleted:
                self.status.set_text(str(exc))
            return False
        finally:
            if not self.status.is_deleted:
                self.lock(False)
        if self.listing_area.is_deleted:
            return False
        self.listing = listing
        self.path_text = str(listing.folder)
        set_input_value(self.path_control, self.path_text)
        self.hide_confirmation()
        self.render_listing(listing)
        self.lock(False)
        projects = sum(entry.is_project for entry in listing.entries)
        self.status.set_text(
            f"Showing {len(listing.entries)} folders, {projects} of them test projects."
        )
        return True

    def render_listing(self, listing: FolderListing) -> None:
        self.listing_area.clear()
        with self.listing_area:
            self.listing_heading = heading("Folders", 3).props('tabindex="-1"')
            ui.label(str(listing.folder)).classes("sta-mono sta-detail break-all")
            if not listing.entries:
                ui.label("There are no folders here.")
                return
            with ui.element("ul").classes("sta-folder-list").props('aria-label="Folders"'):
                for entry in listing.entries:
                    with ui.element("li"):
                        self.entry_button(entry)
            if listing.truncated:
                ui.label(
                    f"Only the first {MAX_LISTED_FOLDERS} folders are shown. Type the full path"
                    " of the project folder above."
                )

    def entry_button(self, entry: FolderEntry) -> ui.button:
        if entry.is_project:
            button = ui.button(
                f"{entry.path.name} (test project)", on_click=partial(self.choose, entry.path)
            )
        else:
            button = ui.button(entry.path.name, on_click=partial(self.open_folder, entry.path))
        return button.props("outline no-caps").classes("sta-folder-button")

    async def choose(self, folder: Path) -> None:
        if self.busy or self.closing:
            return
        self.lock(True)
        try:
            choice = await run.io_bound(inspect_project, folder, current=self.project_root)
        except SwitchError as exc:
            if not self.status.is_deleted:
                self.status.set_text(str(exc))
            return
        finally:
            if not self.status.is_deleted:
                self.lock(False)
        if self.confirmation.is_deleted:
            return
        self.choice = choice
        self.confirmation_heading.set_text(f"Open {choice.name}")
        self.confirmation_path.set_text(str(choice.root))
        self.confirmation.set_visibility(True)
        self.status.set_text(f"Check the project, then select Open project to open {choice.name}.")
        focus(self.confirmation_heading)

    def hide_confirmation(self) -> None:
        self.choice = None
        self.confirmation.set_visibility(False)

    def cancel(self) -> None:
        if self.busy or self.closing:
            return
        self.hide_confirmation()
        self.status.set_text("Switch cancelled.")
        focus(self.path_control)

    def hand_over(self, choice: ProjectChoice) -> str:
        """Writes the switch file and arms the close, with no await so no run can start between."""
        if install_in_progress():
            return "An install is running on Setup. Wait until it ends, then open the project."
        if RUNS.closing:
            return "This dashboard is already closing."
        if not RUNS.close_if_idle():
            return "A run is going. Stop it on Run or wait until it ends, then open the project."
        try:
            request_switch(choice, self.target)
        except SwitchError as exc:
            RUNS.reopen()
            return str(exc)
        except OSError:
            RUNS.reopen()
            return (
                "Could not hand the project to the launcher. Close this dashboard and start the"
                f" project's {launcher_name()}."
            )
        self.closing = True
        # On the event loop, not a page timer, so the close happens even if this page goes away.
        asyncio.get_running_loop().call_later(_CLOSE_DELAY_S, self.close_dashboard)
        return (
            f"Opening {choice.name}. Its dashboard opens in a new tab when it is ready."
            " You can close this tab."
        )

    async def open_project(self) -> None:
        choice = self.choice
        if choice is None or self.busy or self.closing:
            return
        self.lock(True)
        try:
            checked = await run.io_bound(inspect_project, choice.root, current=self.project_root)
        except SwitchError as exc:
            message = str(exc)
        else:
            message = self.hand_over(checked)
        if self.status.is_deleted:
            return
        self.lock(False)
        self.status.set_text(message)


def _render_without_launcher() -> None:
    with (
        ui.element("section")
        .classes("sta-panel")
        .props('aria-label="Switching needs the launcher"')
    ):
        heading("Switching needs the launcher", 3)
        TextTag(
            "p",
            "This dashboard was not started by a project's launcher, so it cannot open another"
            f" project. Close it and start the other project's {launcher_name()}.",
        )


def render_switch_page(
    project_root: Path,
    render_shell: ShellRenderer,
    *,
    environ: Mapping[str, str] = os.environ,
    close_dashboard: Closer = app.shutdown,
) -> None:
    render_shell(active="switch")
    with ui.element("div").classes("sta-page"):
        page_heading(
            "Switch project",
            "Open another test project on this computer. It opens with its own launcher, so it"
            " uses the framework version it was set up with.",
        )
        target = switch_file(environ)
        if target is None:
            _render_without_launcher()
            return
        _SwitchPage(project_root, target, close_dashboard).build()
