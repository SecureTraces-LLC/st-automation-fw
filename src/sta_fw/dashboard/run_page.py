"""The Run page: live progress of a run read from the local history, and Stop."""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

from nicegui import run, ui

from sta_fw.dashboard.auto_retry import RETRIES
from sta_fw.dashboard.display import format_case_counts, hide_paths
from sta_fw.dashboard.history_page import open_run_file
from sta_fw.dashboard.history_store import (
    HistoryRun,
    prepare_report_to_open,
    read_history_run,
    resolve_report,
)
from sta_fw.dashboard.run_store import (
    RUNS,
    StopOutcome,
    format_elapsed,
    newest_running_run_id,
    status_sentence,
    stop_registered_run,
)
from sta_fw.dashboard.sources import (
    HISTORY_READ_MESSAGE,
    PageSources,
    PageSourcesError,
    load_page_sources,
)
from sta_fw.dashboard.widgets import (
    ShellRenderer,
    TextTag,
    page_heading,
    page_link,
    set_project_title,
    set_time,
    status_line,
)
from sta_fw.masking import Masker
from sta_fw.recorder import run_is_live
from sta_fw.run_progress import (
    COUNT_ORDER,
    CaseProgress,
    EndNotes,
    RunSnapshot,
    end_notes,
    read_run_snapshot,
)
from sta_fw.runs import current_machine, is_run_id, run_files_dir

_LOG = logging.getLogger(__name__)
_POLL_INTERVAL_S = 1.0
# This page has no Refresh history button, so a report it cannot open points to the History link.
_OPEN_FROM_HISTORY = 'Select "See it in History" to open it there.'
# Planning a retry reads the catalogue, which can take a while on a large project.
_RETRY_WAIT_POLLS = 120
# The report is written after the cases finish, while the run is finalised.
_REPORT_WAIT_POLLS = 120
_NO_RUN = "No run is in progress. Go to Cases to start one."
_NOT_A_RUN_ID = "This run link is invalid. Go to Cases to start a run."
_PROCESS_ENDED = (
    "This run's process has ended. It will be closed as interrupted the next time a run starts."
)


def _going_run(project_root: Path) -> tuple[PageSources, str | None]:
    """The newest live run, preferring one this dashboard started."""
    sources = load_page_sources(project_root)
    run_id = RUNS.current_run_id() or newest_running_run_id(sources.folders.work, current_machine())
    return sources, run_id


def _read_snapshot_at(db_path: Path, run_id: str) -> RunSnapshot | str | None:
    try:
        return read_run_snapshot(db_path, run_id)
    except sqlite3.Error, OSError, ValueError:
        return HISTORY_READ_MESSAGE


def _finished_report(sources: PageSources, run_id: str) -> HistoryRun | None:
    """The finished run once its report exists, so the page offers it only then."""
    entry = read_history_run(sources.db_path, run_id)
    if entry is None:
        return None
    try:
        resolve_report(sources.folders, entry)
    except OSError:
        return None
    return entry


def _counts_text(snapshot: RunSnapshot) -> str:
    counts = dict(snapshot.counts)
    return (
        format_case_counts((status, counts[status]) for status in COUNT_ORDER if status in counts)
        or "No cases"
    )


class _RunPage:
    def __init__(
        self,
        project_root: Path,
        run_id: str,
        title: ui.label,
        run_heading: ui.label,
        sources: PageSources | None = None,
        file_opener: Callable[[Path], None] | None = None,
    ) -> None:
        self.project_root = project_root
        self.file_opener = file_opener
        self.sources = sources
        self.report_entry: HistoryRun | None = None
        self.run_id = run_id
        self.title = title
        self.run_heading = run_heading
        self.stop_revision = 0
        self.reading = False
        self.stopping = False
        self.last_status = ""
        self.db_path: Path | None = None if sources is None else sources.db_path
        self.stop_problem: str | None = None
        self.masker = Masker(()) if sources is None else sources.masker
        self.rows: dict[tuple[str, str], tuple[ui.label, ui.label, ui.label, ui.label]] = {}

    def build(self) -> None:
        with ui.element("div").classes("sta-panel"):
            self.status = status_line("Loading run details…").classes("font-semibold")
            with ui.row().classes("items-center gap-x-4 gap-y-2"):
                self.environment = ui.label("")
                with ui.row().classes("items-center gap-1"):
                    ui.label("Started:")
                    self.started = TextTag("time", "")
                self.elapsed = ui.label("")
            self.counts = ui.label("")
            self.serial = ui.label("")
            self.serial.set_visibility(False)
            self.run_id_label = ui.label("").classes("sta-mono sta-detail")
            if self.db_path is not None:
                self.show_identity(self.title.text)
            self.stop_button = ui.button("Stop", on_click=self.stop).classes("self-start")
            self.stop_button.set_visibility(RUNS.get(self.run_id) is not None)
            with ui.row().classes("items-center gap-3") as self.finished_actions:
                self.report_button = ui.button("Open run report", on_click=self.open_report)
                self.report_button.set_visibility(False)
                page_link("See it in History", "/history")
                self.retry_link = ui.link("", "#")
                self.retry_link.set_visibility(False)
            self.finished_actions.set_visibility(False)
            self.retry_polls = 0
            self.retry_timer = ui.timer(_POLL_INTERVAL_S, self.show_retry, active=False)
            self.report_polls = 0
            self.report_timer = ui.timer(_POLL_INTERVAL_S, self.show_report, active=False)
        with (
            ui.element("div")
            .classes("sta-table-wrap w-full")
            .props('role="region" aria-label="Cases in this run" tabindex="0"'),
            ui.element("table").classes("sta-table"),
        ):
            with ui.element("caption").classes("sta-table-caption"):
                ui.label("Cases in this run")
            with ui.element("thead"), ui.element("tr"):
                for header_text in ("Case", "Variant", "Status", "Current step"):
                    with ui.element("th").props('scope="col"'):
                        ui.label(header_text)
            self.tbody = ui.element("tbody")
        self.timer = ui.timer(_POLL_INTERVAL_S, self.refresh)

    def set_status(self, text: str) -> None:
        if text != self.last_status and not self.status.is_deleted:
            self.last_status = text
            self.status.set_text(text)

    def show_identity(self, project: str) -> None:
        masked_id = self.masker.mask_whole(self.run_id)
        self.run_id_label.set_text(f"Run ID: {masked_id}")
        set_project_title(self.title, project, f"Run {masked_id}")

    async def refresh(self) -> None:
        if self.reading or self.stopping:
            return
        self.reading = True
        revision = self.stop_revision
        was_going = RUNS.get(self.run_id) is not None
        process_ended = False
        try:
            db_path = self.db_path
            if db_path is None:
                sources = await run.io_bound(load_page_sources, self.project_root)
                self.sources = sources
                db_path = self.db_path = sources.db_path
                self.masker = sources.masker
                if not self.title.is_deleted:
                    self.show_identity(sources.title)
            result = await run.io_bound(_read_snapshot_at, db_path, self.run_id)
            if (
                isinstance(result, RunSnapshot)
                and not result.finished
                and not was_going
                and RUNS.end_notes(self.run_id) is None
            ):
                work = db_path.parent
                process_ended = not await run.io_bound(
                    run_is_live, work, run_files_dir(work, self.run_id)
                )
                if process_ended:
                    # The process may have recorded its result before releasing the lock.
                    result = await run.io_bound(_read_snapshot_at, db_path, self.run_id)
        except PageSourcesError as exc:
            if not self.title.is_deleted:
                set_project_title(self.title, exc.title, "Run")
            result = exc.message
        except Exception as exc:
            _LOG.warning("Reading run progress failed: %s", type(exc).__name__)
            result = HISTORY_READ_MESSAGE
        finally:
            self.reading = False
        if self.status.is_deleted or revision != self.stop_revision:
            return
        if (
            isinstance(result, RunSnapshot)
            and not result.finished
            and was_going
            and RUNS.get(self.run_id) is None
        ):
            return
        if result is None:
            self.set_status(
                "Could not find this run on this computer. Check the run ID in History."
            )
            return
        if isinstance(result, str):
            self.set_status(result)
            return
        self.render(result, abandoned=process_ended and not result.finished)

    def render(self, snapshot: RunSnapshot, *, abandoned: bool) -> None:
        going = RUNS.get(self.run_id) is not None
        self.environment.set_text(f"Environment: {self.masker.mask_whole(snapshot.environment)}")
        set_time(self.started, snapshot.started_at)
        self.elapsed.set_text(f"Run time: {format_elapsed(snapshot.elapsed(datetime.now(UTC)))}")
        self.counts.set_text(f"Cases: {_counts_text(snapshot)}")
        keys = self.masker.mask_whole(", ".join(snapshot.serial_keys))
        self.serial.set_text(f"Running one case at a time in these groups: {keys}")
        self.serial.set_visibility(bool(snapshot.serial_keys) and not abandoned)
        if not going and self.stop_button.visible:
            self.stop_button.client.run_javascript(
                f"if (document.activeElement?.id === '{self.stop_button.html_id}') "
                f"document.getElementById('{self.run_heading.html_id}')?.focus()"
            )
        self.stop_button.set_visibility(going)
        self.render_rows(snapshot.cases)
        notes = None if going else self.shown_end_notes(snapshot)
        snapshot = replace(snapshot, reason=self.masker.mask_whole(snapshot.reason or ""))
        if self.stop_problem is not None and going:
            # Kept in the status line until the run ends, so the failure is not lost on a poll.
            self.set_status(f"{self.stop_problem} {status_sentence(snapshot)}")
        elif abandoned:
            self.set_status(_PROCESS_ENDED)
        else:
            self.set_status(status_sentence(snapshot, notes))
        unrecorded_end = notes is not None and notes.end_note is not None
        if (snapshot.finished or unrecorded_end or abandoned) and not going:
            self.timer.deactivate()
            self.finished_actions.set_visibility(snapshot.finished)
            if snapshot.finished and self.file_opener is not None:
                self.report_timer.activate()
            if snapshot.finished and snapshot.state == "failed":
                self.retry_timer.activate()

    def shown_end_notes(self, snapshot: RunSnapshot) -> EndNotes:
        notes = end_notes(snapshot, RUNS.end_notes(self.run_id))
        end_note, backup_note = (
            None if note is None else hide_paths(self.masker, note)
            for note in (notes.end_note, notes.backup_note)
        )
        return EndNotes(end_note, backup_note)

    def render_rows(self, cases: tuple[CaseProgress, ...]) -> None:
        pairs = tuple((case.case_id, case.variant_id) for case in cases)
        if pairs != tuple(self.rows):
            self.tbody.clear()
            self.rows.clear()
            with self.tbody:
                for pair in pairs:
                    with ui.element("tr"):
                        with ui.element("td"):
                            title = ui.label("").classes("sta-cell-wrap")
                        with ui.element("td"):
                            variant = ui.label("").classes("sta-cell-wrap")
                        with ui.element("td"):
                            status = ui.label("")
                        with ui.element("td"):
                            step = ui.label("").classes("sta-cell-wrap")
                    self.rows[pair] = (title, variant, status, step)
        for case, labels in zip(cases, self.rows.values(), strict=True):
            texts = (
                f"{case.title} ({case.case_id})",
                case.variant_id or "-",
                case.status.capitalize(),
                case.current_step or "-",
            )
            for label, text in zip(labels, texts, strict=True):
                masked = self.masker.mask_whole(text)
                if label.text != masked:
                    label.set_text(masked)

    def show_retry(self) -> None:
        self.retry_polls += 1
        retry_id = RETRIES.get(self.run_id)
        if retry_id is None:
            if self.retry_polls >= _RETRY_WAIT_POLLS:
                self.retry_timer.deactivate()
            return
        self.retry_timer.deactivate()
        self.retry_link.set_text("Follow the automatic retry of the failed cases")
        self.retry_link.props["href"] = f"/run/{retry_id}"
        self.retry_link.set_visibility(True)
        finished = self.last_status.rstrip()
        if finished and not finished.endswith((".", "!", "?")):
            finished += "."
        self.set_status(
            f"{finished} The failed cases are running once more to check whether they fail again."
        )

    async def show_report(self) -> None:
        sources = self.sources
        if sources is None or self.report_entry is not None:
            return
        self.report_polls += 1
        if self.report_polls >= _REPORT_WAIT_POLLS:
            self.report_timer.deactivate()
        try:
            entry = await run.io_bound(_finished_report, sources, self.run_id)
        except sqlite3.Error, OSError, ValueError:
            return
        if entry is None or self.report_button.is_deleted:
            return
        self.report_timer.deactivate()
        self.report_entry = entry
        self.report_button.set_visibility(True)

    async def open_report(self) -> None:
        sources, entry, opener = self.sources, self.report_entry, self.file_opener
        if sources is None or entry is None or opener is None:
            return
        await open_run_file(
            lambda: prepare_report_to_open(sources.folders, entry, sources.project.settings.name),
            opener,
            self.set_status,
            missing=f"Could not find this run's report. {_OPEN_FROM_HISTORY}",
            unverified=f"Could not check this run's report. {_OPEN_FROM_HISTORY}",
        )

    async def stop(self) -> None:
        if self.stopping or self.stop_button.props.get("aria-disabled") == "true":
            return
        self.stop_revision += 1
        self.stopping = True
        self.stop_problem = None
        self.stop_button.props["aria-disabled"] = "true"
        self.set_status("Stopping the run…")
        try:
            outcome = await run.io_bound(stop_registered_run, RUNS, self.run_id)
        except Exception as exc:
            _LOG.warning("Stopping a run failed: %s", type(exc).__name__)
            outcome = StopOutcome(
                still_going=True, problem="Could not stop the run. Select Stop to try again."
            )
        finally:
            self.stopping = False
        if self.status.is_deleted:
            return
        self.stop_problem = outcome.problem
        if outcome.still_going:
            self.stop_button.props["aria-disabled"] = "false"
        if outcome.problem is not None:
            self.set_status(outcome.problem)
        self.timer.activate()
        await self.refresh()


def _cases_link() -> None:
    page_link("Go to Cases", "/cases")


def render_run_page(
    project_root: Path,
    render_shell: ShellRenderer,
    run_id: str | None,
    file_opener: Callable[[Path], None] | None = None,
) -> None:
    title = render_shell(active="run")
    with ui.element("div").classes("sta-page") as body:
        run_heading = page_heading(
            "Run", "Watch a run as it happens. Check which cases finished and how they did."
        ).props('tabindex="-1"')
        if run_id is not None:
            if is_run_id(run_id):
                _RunPage(project_root, run_id, title, run_heading, file_opener=file_opener).build()
            else:
                status_line(_NOT_A_RUN_ID)
                _cases_link()
            return
        status = status_line("Looking for a run in progress…")

        async def find() -> None:
            sources: PageSources | None = None
            chosen: str | None = None
            message, name = HISTORY_READ_MESSAGE, title.text
            try:
                sources, chosen = await run.io_bound(_going_run, project_root)
            except PageSourcesError as exc:
                message, name = exc.message, exc.title
            except Exception as exc:
                _LOG.warning("Finding the run that is going failed: %s", type(exc).__name__)
            if status.is_deleted:
                return
            if sources is None:
                set_project_title(title, name, "Run")
                status.set_text(message)
                return
            set_project_title(title, sources.title, "Run")
            if chosen is None:
                status.set_text(_NO_RUN)
                with body:
                    _cases_link()
                return
            status.delete()
            with body:
                _RunPage(project_root, chosen, title, run_heading, sources, file_opener).build()

        ui.timer(0.05, find, once=True)
