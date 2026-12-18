"""The pre-run summary and launch controls shared by Cases and History."""

from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import Callable

from nicegui import background_tasks, run, ui

from sta_fw.config import Project
from sta_fw.dashboard.catalogue_store import (
    CaseRow,
    Pair,
    PreRunSummary,
    prerun_summary,
)
from sta_fw.dashboard.display import display_masker, hide_paths
from sta_fw.dashboard.run_store import RUNS
from sta_fw.dashboard.widgets import (
    heading,
    labelled_number,
    labelled_select,
    page_link,
    status_line,
    text_list,
)
from sta_fw.desktop import NO_DISPLAY_NOTE, can_show_browser
from sta_fw.runner import RunRequest, RunStartError, parallel_limit_bounds, start_run
from sta_fw.runs import is_run_id

_LOG = logging.getLogger(__name__)
_TRACES_NOTE = "Browser recordings (traces) stay on this computer."
_SCREENSHOTS_NOTE = "Screenshots of failures are shared in the output folder."
_SHOWN_NOTE = (
    "The browser shows while cases run. When a sign-in needs a person (a code, a passkey or a "
    "captcha), the case waits for you and the dashboard tells you."
)
_HIDDEN_NOTE = "The browser stays hidden. A sign-in that needs a person fails at once."


async def _release_finished_run(run_id: str) -> None:
    while RUNS.get(run_id) is not None:
        await asyncio.sleep(1)


def _parse_limit(raw: str) -> int | None:
    text = raw.strip()
    if not text or not text.isdigit():
        return None
    return int(text)


class RunSummaryPanel:
    """One pre-run summary: the selection, the chosen environment and limit, and Start."""

    def __init__(
        self,
        project: Project,
        cases: list[CaseRow],
        label: str,
        *,
        set_starting: Callable[[bool], None],
        cancel: Callable[[], None],
        environment: str | None = None,
        missing: tuple[Pair, ...] = (),
    ) -> None:
        self.client = ui.context.client
        self.set_starting = set_starting
        self.cancel = cancel
        self.project = project
        self.cases = cases
        self.label = label
        self.environment = (
            environment if environment in project.environments else project.default_environment
        )
        self.missing = missing
        self.limit_text = str(project.settings.parallel_limit)
        self.show_browser = project.settings.show_browser
        self.starting = False
        self.check_revision = 0
        self.checked_summary: PreRunSummary | None = None

    def open(self, box: ui.element) -> None:
        box.clear()
        with box:
            self.build()
        box.set_visibility(True)
        self.check_inputs()
        ui.run_javascript(
            "requestAnimationFrame(() => document.getElementById('sta-summary-heading')?.focus())"
        )

    def build(self) -> None:
        low, high = parallel_limit_bounds()
        summary_heading = heading("Review run", 3)
        summary_heading.props.update({"id": "sta-summary-heading", "tabindex": "-1"})
        ui.label(f"Cases to run: {self.label}")
        if self.missing:
            ui.label("These variants no longer exist:")
            text_list(
                [
                    f"{case} (version: {variant})" if variant else case
                    for case, variant in self.missing
                ],
                label="Variants that no longer exist",
            ).classes("break-all")
        with ui.element("div").classes("sta-filter-fields sta-run-options items-end"):
            self.environment_select = labelled_select(
                "Environment",
                [(name, name) for name in self.project.environments],
                value=self.environment,
                on_change=self.set_environment,
            )
            self.limit_input = labelled_number(
                f"Cases at once ({low} to {high})",
                value=self.project.settings.parallel_limit,
                low=low,
                high=high,
                on_change=self.set_limit,
            )
        self.show_browser_box = ui.checkbox(
            "Show the browser while cases run",
            value=self.show_browser,
            on_change=lambda event: self.set_show_browser(bool(event.value)),
        )
        self.details = ui.column().classes("gap-2 sta-run-notes")
        self.status = status_line("").classes("break-words")
        self.error_box = ui.element("div").classes("sta-empty-group")
        with ui.row().classes("items-center gap-3"):
            self.start_button = ui.button("Start run", on_click=self.start)
            self.cancel_button = ui.button("Cancel", on_click=self.cancel).props("outline")

    def check_inputs(self) -> None:
        self.check_revision += 1
        self.checked_summary = None
        self.start_button.disable()
        self.details.clear()
        self.status.set_text("Checking if the run can start…")
        background_tasks.create(
            self.check_summary(
                self.check_revision, self.environment, _parse_limit(self.limit_text)
            ),
            name="Check pre-run summary",
        )

    async def check_summary(self, revision: int, environment: str, limit: int | None) -> None:
        try:
            summary = await run.io_bound(
                prerun_summary, self.project, environment, self.cases, parallel_limit=limit
            )
        except Exception as exc:
            _LOG.warning("Checking a run summary failed: %s", type(exc).__name__)
            if revision == self.check_revision and not self.start_button.is_deleted:
                self.details.clear()
                message = "The run could not be checked. Change an option or reopen the summary."
                self.status.set_text(message)
            return
        if revision != self.check_revision or self.start_button.is_deleted:
            return
        self.checked_summary = summary
        self.render_details(summary)

    def render_details(self, summary: PreRunSummary) -> None:
        self.details.clear()
        with self.details:
            ui.label(f"Cases: {summary.case_count}")
            if summary.serial_keys:
                keys = ", ".join(summary.serial_keys)
                ui.label(f"These groups run one case at a time: {keys}")
            if self.show_browser and not can_show_browser():
                ui.label(f"{NO_DISPLAY_NOTE}.")
            else:
                ui.label(_SHOWN_NOTE if self.show_browser else _HIDDEN_NOTE)
            ui.label(_TRACES_NOTE)
            if summary.screenshots_published:
                ui.label(_SCREENSHOTS_NOTE)
            if summary.blocked:
                text_list(list(summary.problems), label="Problems to fix before starting")
        self.status.set_text(
            "Fix the problems listed above before starting."
            if summary.blocked
            else "Ready to start."
        )
        self.start_button.set_enabled(not summary.blocked and not self.starting)

    def set_environment(self, value: str) -> None:
        if self.starting or self.start_button.is_deleted:
            return
        self.environment = value
        self.check_inputs()

    def set_show_browser(self, value: bool) -> None:
        if self.starting or self.start_button.is_deleted:
            return
        self.show_browser = value
        if self.checked_summary is not None:
            self.render_details(self.checked_summary)

    def set_limit(self, value: str) -> None:
        if self.starting or self.start_button.is_deleted:
            return
        self.limit_text = value
        self.check_inputs()

    async def start(self) -> None:
        if self.starting or self.start_button.is_deleted:
            return
        summary = self.checked_summary
        if summary is None or summary.blocked or summary.parallel_limit is None:
            return
        self.starting = True
        self.set_starting(True)
        self.set_inputs_enabled(False)
        self.error_box.clear()
        self.status.set_text("Starting the run…")
        request = RunRequest(
            project_root=self.project.root,
            environment=summary.environment,
            selection=tuple(case.pair for case in self.cases),
            label=self.label,
            parallel_limit=summary.parallel_limit,
            show_browser=self.show_browser,
        )
        try:
            started = await run.io_bound(RUNS.start, start_run, request)
        except RunStartError as exc:
            masker = await run.io_bound(display_masker, self.project, os.environ)
            message = hide_paths(masker, str(exc))
            holder = exc.holder if exc.holder is not None and is_run_id(exc.holder) else None
            advice = (
                "Wait for the current run to finish, then try again."
                if holder is not None
                else "Check the run settings or go to Setup, then try again."
            )
            self.show_error(f"{message.rstrip('.')}. {advice}", holder)
            return
        except Exception as exc:
            _LOG.warning("Starting a run failed: %s", type(exc).__name__)
            self.show_error("Check Setup, then try again.", None)
            return
        background_tasks.create(_release_finished_run(started.run_id), name="Release finished run")
        if not self.status.is_deleted:
            self.status.set_text(f"Run {started.run_id} started.")
        self.client.open(f"/run/{started.run_id}")

    def show_error(self, message: str, holder: str | None) -> None:
        self.starting = False
        self.set_starting(False)
        if self.start_button.is_deleted:
            return
        self.error_box.clear()
        with self.error_box:
            if holder is not None:
                page_link(f"Open run {holder}", f"/run/{holder}")
        self.set_inputs_enabled(True)
        self.status.set_text(f"The run did not start. {message}")

    def set_inputs_enabled(self, enabled: bool) -> None:
        self.start_button.set_enabled(enabled)
        self.cancel_button.set_enabled(enabled)
        for native in (self.environment_select, self.limit_input):
            native.props.set_bool("disabled", not enabled)
        self.show_browser_box.set_enabled(enabled)
