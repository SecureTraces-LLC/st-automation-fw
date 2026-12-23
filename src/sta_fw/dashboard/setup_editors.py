"""Setup editors that save to the project's own `.env`: passwords and keys, and the output folder.

`.env` is per computer and ignored by git, so a tester's passwords and folder choice stay on their
computer and never reach the shared project files.
"""

from __future__ import annotations

import os
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from functools import partial
from pathlib import Path

from nicegui import run, ui

from sta_fw.config import ConfigError, Project
from sta_fw.dashboard.project_switch import (
    MAX_LISTED_FOLDERS,
    FolderListing,
    SwitchError,
    absolute_folder,
    list_folders,
)
from sta_fw.dashboard.sources import load_configuration
from sta_fw.dashboard.widgets import focus, heading, labelled_text, set_input_value
from sta_fw.secrets import read_dotenv, write_dotenv_values

OUTPUT_FOLDER_VARIABLE = "STA_FW_OUTPUT_FOLDER"
type Saved = Callable[[], Awaitable[None]]
type Report = Callable[[str], None]


@dataclass(frozen=True)
class SecretRow:
    name: str
    environments: tuple[str, ...]
    # "missing", "saved" (in this project's .env) or "computer" (set outside the project).
    source: str


def secret_rows(
    project: Project, environ: Mapping[str, str], dotenv: Mapping[str, str | None]
) -> tuple[SecretRow, ...]:
    """Every secret the environments declare, in first-use order, and where its value comes from.

    The same precedence as a run: the computer's variable wins over `.env`.
    """
    used: dict[str, list[str]] = {}
    for env_name, env_cfg in project.environments.items():
        for name in env_cfg.declared_secrets:
            used.setdefault(name, []).append(env_name)
    rows = []
    for name, environments in used.items():
        if environ.get(name):
            source = "computer"
        elif dotenv.get(name):
            source = "saved"
        else:
            source = "missing"
        rows.append(SecretRow(name, tuple(environments), source))
    return tuple(rows)


def _load_secret_rows(project_root: Path) -> tuple[SecretRow, ...] | str:
    project, _, error = load_configuration(project_root)
    if error is not None or project is None:
        return error or "Could not read the project settings."
    try:
        return secret_rows(project, os.environ, read_dotenv(project.root))
    except ConfigError as exc:
        return str(exc)


_SOURCE_TEXT = {
    "missing": "Not set",
    "saved": "Saved on this computer",
    "computer": "Set by this computer's settings; change it there",
}


class PasswordsPanel:
    """Enter the passwords and keys the environments need, without opening `.env` by hand.

    A typed value goes straight to `.env` and is never shown or sent back to the page.
    """

    def __init__(self, project_root: Path, on_saved: Saved, report: Report) -> None:
        self.project_root = project_root
        self.on_saved = on_saved
        self.report = report
        self.typed: dict[str, str] = {}
        self.inputs: dict[str, ui.element] = {}

    def build(self) -> None:
        with ui.element("section").classes("sta-panel w-full") as self.section:
            title = heading("Passwords and keys", 3)
            self.section.props(f'aria-labelledby="{title.html_id}"')
            ui.label(
                "Enter what the test environments need. Values are saved only on this computer, "
                "in the project's .env file, and are hidden everywhere they appear."
            ).classes("sta-detail")
            self.rows = ui.column().classes("gap-3 w-full min-w-0")
        self.section.set_visibility(False)

    async def refresh(self) -> None:
        rows = await run.io_bound(_load_secret_rows, self.project_root)
        if self.section.is_deleted:
            return
        self.rows.clear()
        self.inputs.clear()
        self.typed.clear()
        if isinstance(rows, str) or not rows:
            self.section.set_visibility(False)
            return
        with self.rows:
            for row in rows:
                self.render_row(row)
        self.section.set_visibility(True)

    def render_row(self, row: SecretRow) -> None:
        with ui.row().classes("items-end gap-3 w-full"):
            used_in = ", ".join(row.environments)
            label = f"{row.name} (used in {used_in}). {_SOURCE_TEXT[row.source]}"
            if row.source == "computer":
                ui.label(label).classes("break-words")
                return
            self.inputs[row.name] = labelled_text(
                label,
                value="",
                on_change=partial(self.typed.__setitem__, row.name),
                secret=True,
            )
            action = "Replace" if row.source == "saved" else "Save"
            button = ui.button(action, on_click=partial(self.save, row.name)).props("outline")
            button.props["aria-label"] = f"{action} {row.name}"

    async def save(self, name: str) -> None:
        value = self.typed.get(name, "")
        if not value.strip():
            self.report(f"Type the value for {name} first.")
            return
        try:
            await run.io_bound(write_dotenv_values, self.project_root, {name: value})
        except ConfigError as exc:
            self.report(f"Could not save {name}. {exc}")
            return
        finally:
            self.typed.pop(name, None)
            control = self.inputs.get(name)
            if control is not None and not control.is_deleted:
                set_input_value(control, "")
        self.report(f"Saved {name} on this computer. Checking Setup again…")
        await self.on_saved()
        await self.refresh()
        if not self.section.is_deleted:
            self.report(f"Saved {name} on this computer.")


class OutputFolderPicker:
    """Browse this computer's folders and choose where shared reports go."""

    def __init__(
        self, project_root: Path, on_saved: Saved, opener: ui.button, report: Report
    ) -> None:
        self.project_root = project_root
        self.on_saved = on_saved
        self.report = report
        self.opener = opener
        self.path_text = ""
        self.listing: FolderListing | None = None

    def build(self) -> None:
        with ui.element("section").classes("sta-panel w-full") as self.section:
            self.title = heading("Choose the output folder", 3).props('tabindex="-1"')
            self.section.props(f'aria-labelledby="{self.title.html_id}"')
            ui.label(
                "Pick a folder your team can reach, such as a synced Teams or SharePoint folder. "
                "Runs already shared stay in the old folder."
            ).classes("sta-detail")
            with ui.row().classes("items-end gap-3 w-full"):
                self.path_control = labelled_text(
                    "Folder path", value="", on_change=partial(setattr, self, "path_text")
                )
                ui.button("Show folders", on_click=self.show_typed)
                ui.button("Up one folder", on_click=self.show_parent).props("outline")
            self.listing_area = ui.column().classes("gap-2 w-full min-w-0")
            with ui.row().classes("items-center gap-3"):
                ui.button("Use this folder", on_click=self.use)
                ui.button("Cancel", on_click=self.close).props("outline")
        self.section.set_visibility(False)

    async def open(self, current: Path | None) -> None:
        self.section.set_visibility(True)
        start = current if current is not None and current.parent.is_dir() else Path.home()
        await self.show(start.parent if start == current else start)
        focus(self.title)

    def close(self) -> None:
        self.section.set_visibility(False)
        self.listing_area.clear()
        focus(self.opener)

    async def show_typed(self) -> None:
        try:
            folder = absolute_folder(self.path_text)
        except SwitchError as exc:
            self.report(str(exc))
            return
        await self.show(folder)

    async def show_parent(self) -> None:
        if self.listing is not None and self.listing.parent is not None:
            await self.show(self.listing.parent)

    async def show(self, folder: Path) -> None:
        try:
            listing = await run.io_bound(list_folders, folder)
        except SwitchError as exc:
            self.report(str(exc))
            return
        if self.listing_area.is_deleted:
            return
        self.listing = listing
        self.path_text = str(listing.folder)
        set_input_value(self.path_control, self.path_text)
        self.listing_area.clear()
        with self.listing_area:
            if not listing.entries:
                ui.label("There are no folders inside this one.")
            else:
                with ui.element("ul").classes("sta-folder-list").props('aria-label="Folders"'):
                    for entry in listing.entries:
                        with ui.element("li"):
                            ui.button(
                                entry.path.name, on_click=partial(self.show, entry.path)
                            ).props("outline no-caps").classes("sta-folder-button")
            if listing.truncated:
                ui.label(f"Only the first {MAX_LISTED_FOLDERS} folders are shown.")
        self.report(f"Showing the folders in {listing.folder.name or listing.folder}.")

    async def use(self) -> None:
        try:
            folder = absolute_folder(self.path_text)
        except SwitchError as exc:
            self.report(str(exc))
            return
        if str(folder).startswith("\\\\"):
            self.report(
                "Network paths are not supported. Use a synced folder or a mapped drive instead."
            )
            return
        if not await run.io_bound(folder.is_dir):
            self.report("This folder does not exist. Choose a folder that exists.")
            return
        if os.environ.get(OUTPUT_FOLDER_VARIABLE):
            self.report(
                f"This computer sets {OUTPUT_FOLDER_VARIABLE}, which wins over this choice. "
                "Ask whoever set it up to change it there."
            )
            return
        try:
            await run.io_bound(
                write_dotenv_values, self.project_root, {OUTPUT_FOLDER_VARIABLE: str(folder)}
            )
        except ConfigError as exc:
            self.report(f"Could not save the folder. {exc}")
            return
        self.section.set_visibility(False)
        self.listing_area.clear()
        await self.on_saved()
        focus(self.opener)
