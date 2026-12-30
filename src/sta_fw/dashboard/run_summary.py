"""The pre-run summary and launch controls shared by Cases and History."""

from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import Callable

from nicegui import background_tasks, run, ui

from sta_fw.browser_modes import (
    BROWSER_MODES,
    MODE_LABELS,
    MY_BROWSER_ONE_AT_A_TIME,
    mode_parallel_limit,
    mode_shows_browser,
    profile_in_use_message,
    runs_one_shown_case,
)
from sta_fw.config import BrowserMode, ConfigError, Project
from sta_fw.dashboard import sign_in_browser
from sta_fw.dashboard.auto_retry import RETRIES, is_retry_label, plan_retry
from sta_fw.dashboard.catalogue_store import (
    CaseRow,
    Pair,
    PreRunSummary,
    prerun_summary,
)
from sta_fw.dashboard.display import display_masker, hide_paths
from sta_fw.dashboard.run_store import RUNS
from sta_fw.dashboard.sources import load_page_sources
from sta_fw.dashboard.widgets import (
    heading,
    labelled_number,
    labelled_select,
    page_link,
    set_input_value,
    status_line,
    text_list,
)
from sta_fw.desktop import NO_DISPLAY_NOTE, can_show_browser
from sta_fw.files import PathOutsideBaseError
from sta_fw.runner import (
    RunRequest,
    RunStartError,
    parallel_limit_bounds,
    start_run,
)
from sta_fw.runs import is_run_id

_LOG = logging.getLogger(__name__)
_TRACES_NOTE = "Browser recordings stay on this computer."
_SCREENSHOTS_NOTE = "Screenshots of failures are shared in the output folder."
_SHOWN_NOTE = (
    "The browser shows while cases run. When a sign-in needs a person (a code, a passkey or a "
    "captcha), the case waits for you and the dashboard tells you."
)
_HIDDEN_NOTE = "The browser stays hidden. A sign-in that needs a person fails at once."
_SIGN_IN_PROFILE_NOTE = (
    "Cases start with the sessions of the sign-in profile. Open the sign-in browser to sign in "
    "once; close it before you start the run."
)
_MY_BROWSER_SESSIONS_NOTE = (
    "Cases run in your own Edge or Chrome. Browser recordings and screenshots of failed cases can "
    "hold your own sessions."
)
_SIGN_IN_POLL_INTERVAL_S = 1.0


async def _release_finished_run(run_id: str) -> None:
    while RUNS.get(run_id) is not None:
        await asyncio.sleep(1)


async def _retry_failed_when_done(run_id: str, request: RunRequest) -> None:
    """Once the run has ended, start one run of the cases that failed in it."""
    await _release_finished_run(run_id)
    if RUNS.closing:
        return
    try:
        sources = await run.io_bound(load_page_sources, request.project_root)
        retry = await run.io_bound(plan_retry, request, run_id, sources.db_path)
        if retry is None:
            return
        started = await run.io_bound(RUNS.start, start_run, retry)
    except Exception as exc:
        _LOG.warning("Starting the automatic retry failed: %s", type(exc).__name__)
        return
    RETRIES.add(run_id, started.run_id)
    await _release_finished_run(started.run_id)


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
        browser_mode: BrowserMode | None = None,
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
        self.browser_mode: BrowserMode = (
            browser_mode if browser_mode is not None else project.settings.browser_mode
        )
        self.missing = missing
        self.user_limit_text = str(project.settings.parallel_limit)
        self.user_show_browser = project.settings.show_browser
        self.retry_failed = project.settings.retry_failed_cases and not is_retry_label(label)
        self._syncing_controls = False
        self.starting = False
        self.launching_sign_in = False
        self.sign_in_running = False
        self._watching_sign_in = False
        self.check_revision = 0
        self.checked_summary: PreRunSummary | None = None

    @property
    def effective_limit_text(self) -> str:
        return "1" if runs_one_shown_case(self.browser_mode) else self.user_limit_text

    @property
    def effective_show_browser(self) -> bool:
        return mode_shows_browser(self.browser_mode, self.user_show_browser)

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
            self.browser_select = labelled_select(
                "Browser",
                [(mode, MODE_LABELS[mode]) for mode in BROWSER_MODES],
                value=self.browser_mode,
                on_change=self.set_browser_mode,
            )
            self.limit_input = labelled_number(
                f"Cases at once ({low} to {high})",
                value=mode_parallel_limit(self.browser_mode, self.project.settings.parallel_limit),
                low=low,
                high=high,
                on_change=self.set_limit,
            )
        self.show_browser_box = ui.checkbox(
            "Show the browser while cases run",
            value=self.effective_show_browser,
            on_change=lambda event: self.set_show_browser(bool(event.value)),
        )
        self.retry_box = ui.checkbox(
            "If tests fail, run them once more to see if they fail again",
            value=self.retry_failed,
            on_change=lambda event: setattr(self, "retry_failed", bool(event.value)),
        )
        self.retry_note = ui.label(
            "Tests that create orders or other records will create them again."
        ).classes("sta-detail")
        self.retry_box.props["aria-describedby"] = self.retry_note.html_id
        self.retry_box.set_visibility(not is_retry_label(self.label))
        self.retry_note.set_visibility(not is_retry_label(self.label))
        self.details = ui.column().classes("gap-2 sta-run-notes")
        with ui.row().classes("items-center gap-3") as self.sign_in_box:
            self.sign_in_button = ui.button(
                "Open sign-in browser", on_click=self.open_sign_in_browser
            ).props("outline")
            self.sign_in_status = status_line("").classes("break-words")
        self.status = status_line("").classes("break-words")
        self.error_box = ui.element("div").classes("sta-empty-group")
        with ui.row().classes("items-center gap-3"):
            self.start_button = ui.button("Start run", on_click=self.start)
            self.cancel_button = ui.button("Cancel", on_click=self.cancel).props("outline")
        state = sign_in_browser.SIGN_IN_BROWSER.state()
        self.sign_in_running = state.running
        self._watching_sign_in = state.running
        if state.running:
            self.sign_in_status.set_text(state.message or sign_in_browser.RUNNING_MESSAGE)
        self._sync_mode_controls()
        self._sync_sign_in_controls()
        self.sign_in_timer = ui.timer(_SIGN_IN_POLL_INTERVAL_S, self.poll_sign_in_browser)

    def _can_start(self) -> bool:
        if self.starting or self.checked_summary is None or self.checked_summary.blocked:
            return False
        return not (self.browser_mode == "sign_in_profile" and self.sign_in_running)

    def _sync_mode_controls(self) -> None:
        is_my_browser = runs_one_shown_case(self.browser_mode)
        set_input_value(self.limit_input, self.effective_limit_text)
        self.limit_input.props.set_bool("disabled", self.starting or is_my_browser)
        self._syncing_controls = True
        try:
            if bool(self.show_browser_box.value) != self.effective_show_browser:
                self.show_browser_box.set_value(self.effective_show_browser)
        finally:
            self._syncing_controls = False
        self.show_browser_box.set_enabled(not self.starting and not is_my_browser)
        # A case in your own browser needs you there; it is not retried behind your back.
        self.retry_box.set_enabled(not self.starting and not is_my_browser)
        self.sign_in_box.set_visibility(self.browser_mode == "sign_in_profile")

    def _sync_sign_in_controls(self) -> None:
        self.sign_in_button.set_enabled(
            not self.starting and not self.launching_sign_in and not self.sign_in_running
        )
        self.start_button.set_enabled(self._can_start())

    def _apply_sign_in_state(
        self, state: sign_in_browser.SignInBrowserState, *, started_here: bool = False
    ) -> None:
        self.sign_in_running = state.running
        if state.running:
            self._watching_sign_in = True
            self.sign_in_status.set_text(state.message or sign_in_browser.RUNNING_MESSAGE)
        elif started_here or self._watching_sign_in:
            self._watching_sign_in = False
            self.sign_in_status.set_text(state.message or "")
        self._sync_sign_in_controls()

    def poll_sign_in_browser(self) -> None:
        if self.start_button.is_deleted:
            self.sign_in_timer.cancel()
            return
        self._apply_sign_in_state(sign_in_browser.SIGN_IN_BROWSER.state())

    async def open_sign_in_browser(self) -> None:
        if (
            self.starting
            or self.launching_sign_in
            or self.sign_in_running
            or self.start_button.is_deleted
        ):
            return
        self.launching_sign_in = True
        self._sync_sign_in_controls()
        try:
            state = await run.io_bound(
                sign_in_browser.launch_sign_in_browser, self.project, self.environment
            )
        except Exception as exc:
            _LOG.warning("Opening the sign-in browser failed: %s", type(exc).__name__)
            state = sign_in_browser.SignInBrowserState(
                running=False, message=sign_in_browser.FAILED_MESSAGE
            )
        finally:
            self.launching_sign_in = False
        if self.start_button.is_deleted:
            return
        self._apply_sign_in_state(state, started_here=True)

    def check_inputs(self) -> None:
        self.check_revision += 1
        self.checked_summary = None
        self.start_button.disable()
        self.details.clear()
        self.status.set_text("Checking if the run can start…")
        background_tasks.create(
            self.check_summary(
                self.check_revision, self.environment, _parse_limit(self.effective_limit_text)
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
            if (
                not runs_one_shown_case(self.browser_mode)
                and self.effective_show_browser
                and not can_show_browser()
            ):
                ui.label(f"{NO_DISPLAY_NOTE}.")
            else:
                ui.label(_SHOWN_NOTE if self.effective_show_browser else _HIDDEN_NOTE)
            ui.label(_TRACES_NOTE)
            if summary.screenshots_published:
                ui.label(_SCREENSHOTS_NOTE)
            if self.browser_mode == "sign_in_profile":
                ui.label(_SIGN_IN_PROFILE_NOTE)
            elif self.browser_mode == "my_browser":
                ui.label(MY_BROWSER_ONE_AT_A_TIME)
                ui.label(_MY_BROWSER_SESSIONS_NOTE)
            if summary.blocked:
                text_list(list(summary.problems), label="Problems to fix before starting")
        self.status.set_text(
            "Fix the problems listed above before starting."
            if summary.blocked
            else "Ready to start."
        )
        self._sync_sign_in_controls()

    def set_environment(self, value: str) -> None:
        if self.starting or self.start_button.is_deleted:
            return
        self.environment = value
        self.check_inputs()

    def set_browser_mode(self, value: str) -> None:
        if self.starting or self.start_button.is_deleted:
            return
        mode = next((known for known in BROWSER_MODES if known == value), None)
        if mode is None or mode == self.browser_mode:
            return
        limit_changes = runs_one_shown_case(self.browser_mode) or runs_one_shown_case(mode)
        self.browser_mode = mode
        self._sync_mode_controls()
        if limit_changes:
            self.check_inputs()
        elif self.checked_summary is not None:
            self.render_details(self.checked_summary)
        else:
            self._sync_sign_in_controls()

    def set_show_browser(self, value: bool) -> None:
        if (
            self._syncing_controls
            or self.starting
            or self.start_button.is_deleted
            or runs_one_shown_case(self.browser_mode)
        ):
            return
        self.user_show_browser = value
        if self.checked_summary is not None:
            self.render_details(self.checked_summary)

    def set_limit(self, value: str) -> None:
        if self.starting or self.start_button.is_deleted or runs_one_shown_case(self.browser_mode):
            return
        self.user_limit_text = value
        self.check_inputs()

    async def start(self) -> None:
        if self.starting or self.start_button.is_deleted:
            return
        summary = self.checked_summary
        if summary is None or summary.blocked or summary.parallel_limit is None:
            return
        if (
            self.browser_mode == "sign_in_profile"
            and sign_in_browser.SIGN_IN_BROWSER.state().running
        ):
            self.poll_sign_in_browser()
            self.show_error(f"{profile_in_use_message()}.", None)
            return
        self.starting = True
        self.set_starting(True)
        self.set_inputs_enabled(False)
        self.error_box.clear()
        self.status.set_text("Starting the run…")
        if self.browser_mode == "sign_in_profile":
            try:
                profile_free = await run.io_bound(
                    sign_in_browser.profile_is_free, self.project, os.environ
                )
            except (ConfigError, PathOutsideBaseError) as exc:
                masker = await run.io_bound(display_masker, self.project, os.environ)
                message = hide_paths(masker, str(exc))
                self.show_error(
                    f"{message.rstrip('.')}. "
                    "Check the run settings or go to Setup, then try again.",
                    None,
                )
                return
            except OSError as exc:
                _LOG.warning("Checking the sign-in profile lock failed: %s", type(exc).__name__)
                self.show_error("Check Setup, then try again.", None)
                return
            if not profile_free:
                self.show_error(f"{profile_in_use_message()}.", None)
                return
        request = RunRequest(
            project_root=self.project.root,
            environment=summary.environment,
            selection=tuple(case.pair for case in self.cases),
            label=self.label,
            parallel_limit=summary.parallel_limit,
            show_browser=self.effective_show_browser,
            browser_mode=self.browser_mode,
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
        if self.retry_failed and not runs_one_shown_case(self.browser_mode):
            background_tasks.create(
                _retry_failed_when_done(started.run_id, request), name="Retry failed cases"
            )
        else:
            background_tasks.create(
                _release_finished_run(started.run_id), name="Release finished run"
            )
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
        is_my_browser = runs_one_shown_case(self.browser_mode)
        self.cancel_button.set_enabled(enabled)
        self.environment_select.props.set_bool("disabled", not enabled)
        self.browser_select.props.set_bool("disabled", not enabled)
        self.limit_input.props.set_bool("disabled", not enabled or is_my_browser)
        self.show_browser_box.set_enabled(enabled and not is_my_browser)
        self.retry_box.set_enabled(enabled and not is_my_browser)
        if enabled:
            self._sync_sign_in_controls()
        else:
            self.sign_in_button.disable()
            self.start_button.disable()
