"""The Setup editor that saves passwords and keys to the project's own `.env`.

`.env` is per computer and ignored by git, so a tester's passwords stay on their computer and never
reach the shared project files.
"""

from __future__ import annotations

import os
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

from nicegui import run, ui

from sta_fw.config import ConfigError, Project
from sta_fw.dashboard.sources import load_configuration
from sta_fw.dashboard.widgets import focus, heading, labelled_text
from sta_fw.secrets import MultiLineValueError, read_dotenv, write_dotenv_values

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


# Always the same number of dots, so the page never hints at a value's length.
_HIDDEN_VALUE = "\u2022" * 8


class PasswordsPanel:
    """Enter the passwords and keys the environments need, without opening `.env` by hand.

    A typed value goes straight to `.env`; a saved value is never read back or sent to the page.
    Each row changes on its own, so saving or checking again never clears a box being typed in.
    """

    def __init__(self, project_root: Path, on_saved: Saved, report: Report) -> None:
        self.project_root = project_root
        self.on_saved = on_saved
        self.report = report
        self.views: dict[str, _SecretRowView] = {}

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
        if isinstance(rows, str) or not rows:
            self.rows.clear()
            self.views.clear()
            self.section.set_visibility(False)
            return
        if tuple(self.views) != tuple(row.name for row in rows):
            self.rows.clear()
            self.views.clear()
            with self.rows:
                for row in rows:
                    self.views[row.name] = _SecretRowView(self, row)
        else:
            for row in rows:
                self.views[row.name].update(row)
        self.section.set_visibility(True)


class _SecretRowView:
    def __init__(self, panel: PasswordsPanel, row: SecretRow) -> None:
        self.panel = panel
        self.row = row
        self.typed = ""
        self.changing = False
        self.box: ui.element | None = None
        self.container = ui.row().classes("items-end gap-3 w-full")
        self.render()

    @property
    def is_typing(self) -> bool:
        return self.box is not None and (self.changing or bool(self.typed))

    def update(self, row: SecretRow) -> None:
        """Shows where the value comes from now, unless someone is typing a new one."""
        if row == self.row or self.is_typing:
            self.row = row
            return
        self.row = row
        self.render()

    def render(self, *, focus_on: str | None = None) -> None:
        row = self.row
        name = row.name
        self.container.clear()
        self.box = None
        target: ui.element | None = None
        used_in = ", ".join(row.environments)
        with self.container:
            if row.source == "computer" or (row.source == "saved" and not self.changing):
                with ui.element("div").classes("sta-field"):
                    ui.label(f"{name} (used in {used_in})")
                    with ui.row().classes("items-center gap-3"):
                        ui.label(_HIDDEN_VALUE).classes("sta-mono").props('aria-hidden="true"')
                        if row.source == "computer":
                            ui.label("Set by this computer's settings")
                        else:
                            ui.label("Saved")
                if row.source == "saved":
                    target = self.button("Change", f"Change {name}", self.change)
            else:
                state = "Not set" if row.source == "missing" else "Type a new value"
                self.typed = ""
                self.box = labelled_text(
                    f"{name} (used in {used_in}). {state}",
                    value="",
                    on_change=self.typed_value,
                    secret=True,
                )
                self.button("Save", f"Save {name}", self.save)
                if self.changing:
                    self.button("Cancel", f"Cancel changing {name}", self.cancel)
                target = self.box
        if focus_on is not None and target is not None:
            focus(target)

    def button(self, text: str, label: str, action: Callable[[], object]) -> ui.button:
        button = ui.button(text, on_click=action).props("outline")
        button.props["aria-label"] = label
        return button

    def typed_value(self, value: str) -> None:
        self.typed = value

    def change(self) -> None:
        self.changing = True
        self.render(focus_on="box")

    def cancel(self) -> None:
        self.changing = False
        self.typed = ""
        self.render(focus_on="change")
        self.panel.report(f"Kept the saved value of {self.row.name}.")

    async def save(self) -> None:
        name = self.row.name
        value = self.typed
        if not value.strip():
            self.panel.report(f"Type the value for {name} first.")
            return
        try:
            await run.io_bound(write_dotenv_values, self.panel.project_root, {name: value})
        except MultiLineValueError:
            self.panel.report(
                f"Could not save {name}. Its saved value spans several lines, so it cannot be "
                "changed here. Ask the person who maintains these tests to fix it."
            )
            return
        except ConfigError as exc:
            self.panel.report(f"Could not save {name}. {exc}")
            return
        self.typed = ""
        self.changing = False
        self.row = SecretRow(name, self.row.environments, "saved")
        self.render(focus_on="change")
        self.panel.report(f"Saved {name} on this computer. Checking Setup again…")
        await self.panel.on_saved()
        if not self.container.is_deleted:
            self.panel.report(f"Saved {name} on this computer.")
