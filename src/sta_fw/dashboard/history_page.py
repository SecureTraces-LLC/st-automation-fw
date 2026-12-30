"""History, local artifact opening, re-running failures and cleanup."""

from __future__ import annotations

import contextlib
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, time
from functools import partial
from pathlib import Path

from nicegui import run, ui

from sta_fw.cleanup import CleanupError, CleanupPlan, CleanupScope, apply_cleanup, plan_cleanup
from sta_fw.config import Project
from sta_fw.dashboard.auto_retry import flaky_cases
from sta_fw.dashboard.catalogue_store import load_cases_snapshot, read_current_cases
from sta_fw.dashboard.display import format_case_counts, format_local_time, hide_paths
from sta_fw.dashboard.history_store import (
    HistoryFileError,
    HistoryRun,
    HistorySnapshot,
    ImportIssue,
    missing_tests,
    prepare_report_to_open,
    read_history,
    resolve_allure_report,
    resolve_trace,
    select_failed,
)
from sta_fw.dashboard.run_files import (
    FailedCase,
    is_on_this_computer,
    read_failed_cases,
    readable_run_name,
    resolve_screenshot,
    run_folder,
    share_contents,
    share_run,
)
from sta_fw.dashboard.run_summary import RunSummaryPanel
from sta_fw.dashboard.sources import (
    HISTORY_READ_MESSAGE,
    PageSourcesError,
    load_page_sources,
)
from sta_fw.dashboard.widgets import (
    ShellRenderer,
    TextTag,
    focus,
    heading,
    labelled_date,
    labelled_select,
    page_heading,
    set_project_title,
    status_line,
    text_list,
    time_tag,
)
from sta_fw.database import DatabaseError, database_path
from sta_fw.files import PathOutsideBaseError
from sta_fw.folders import Folders, downloads_folder
from sta_fw.masking import Masker
from sta_fw.publish import OTHER_PROJECT_REASON, import_published_runs
from sta_fw.runs import current_machine

_PAGE_SIZE = 20
_SHARING_STATUS = {
    "not published": "Not yet shared to the output folder",
    "published": "Shared to the output folder",
    "files removed": "Report files removed",
}
_IMPORT_STATUS = {
    "syncing": "Waiting for files",
    "damaged": "Files could not be verified",
    "conflict": "Two runs have the same ID",
}
# What a tester can do about each problem, in plain words; the stored reason follows as detail.
_IMPORT_ADVICE = {
    "syncing": (
        "The run's files are still copying into the shared folder. This usually fixes itself; "
        "select Refresh history in a few minutes."
    ),
    "damaged": (
        "Some of the run's files are missing or were changed, so it cannot be shown. Ask the "
        "person who ran it to share it again."
    ),
    "conflict": (
        "Two different runs in the shared folder have the same ID. Ask the person who maintains "
        "these tests to check the shared folder."
    ),
}
_OTHER_PROJECT = "Belongs to another project"
_OTHER_PROJECT_ADVICE = (
    "This run belongs to another project, so it is not shown here. Open that project to see it."
)
_PANEL_CLASS = "sta-panel w-full"


@dataclass(frozen=True)
class _HistoryView:
    project: Project
    folders: Folders
    snapshot: HistorySnapshot
    allure_available: set[str]
    sync_failed: bool
    masker: Masker
    failed_cases: dict[str, tuple[FailedCase, ...]]
    missing_tests: dict[str, tuple[int, int]]


def missing_tests_by_run(db_path: Path, run_ids: list[str]) -> dict[str, tuple[int, int]]:
    """Runs with tests no longer in the saved test list; none when that list cannot be read."""
    try:
        cases = read_current_cases(db_path)
        if not cases:
            return {}
        return missing_tests(db_path, run_ids, {(case.case_id, case.variant_id) for case in cases})
    except sqlite3.Error, OSError:
        return {}


def _load_view(project_root: Path, page: int, *, sync: bool) -> _HistoryView:
    sources = load_page_sources(project_root)
    project, folders = sources.project, sources.folders
    sync_failed = False
    if sync:
        try:
            import_published_runs(project, folders)
        except DatabaseError, sqlite3.Error, OSError:
            sync_failed = True
    snapshot = read_history(sources.db_path, page=page, size=_PAGE_SIZE)
    available: set[str] = set()
    for entry in snapshot.runs:
        try:
            resolve_allure_report(folders, entry, project.settings.name)
        except OSError, ValueError:
            continue
        available.add(entry.run_id)
    failed: dict[str, tuple[FailedCase, ...]] = {}
    for entry in snapshot.runs:
        if entry.can_rerun:
            flaky = flaky_cases(sources.db_path, entry.run_id)
            failed[entry.run_id] = read_failed_cases(sources.db_path, entry, flaky)
    missing = missing_tests_by_run(sources.db_path, [entry.run_id for entry in snapshot.runs])
    return _HistoryView(
        project, folders, snapshot, available, sync_failed, sources.masker, failed, missing
    )


def _issue_text(masker: Masker, issue: ImportIssue) -> str:
    where = f"({issue.month}/{issue.run_id})"
    if issue.reason == OTHER_PROJECT_REASON:
        return masker.mask_whole(f"{_OTHER_PROJECT} {where}. {_OTHER_PROJECT_ADVICE}")
    status = _IMPORT_STATUS.get(issue.state, issue.state.capitalize())
    advice = _IMPORT_ADVICE.get(issue.state, "")
    return masker.mask_whole(f"{status} {where}. {advice} Details: {issue.reason}").replace(
        "  ", " "
    )


def _missing_tests_text(gone: int, total: int) -> str:
    if total == 1:
        return (
            "The test in this run is no longer in this project. You can look at the results, "
            "but it cannot be run again from here."
        )
    return (
        f"{gone} of the {total} tests in this run are no longer in this project. You can look at "
        "the results, but those tests cannot be run again from here."
    )


def _folder_count(count: int, kind: str = "run") -> str:
    return f"{count} {kind} folder" + ("" if count == 1 else "s")


def _cleanup_count(plan: CleanupPlan) -> str:
    counts = [_folder_count(plan.count)] if plan.count or not plan.months else []
    if plan.months:
        counts.append(_folder_count(len(plan.months), "empty month"))
    return " and ".join(counts)


def _apply_cleanup(plan: CleanupPlan) -> tuple[int, int]:
    removed = apply_cleanup(plan)
    return len(removed), sum(not folder.exists(follow_symlinks=False) for folder in plan.months)


def _focus_heading(element: ui.element) -> None:
    element.props["tabindex"] = "-1"
    focus(element)


_MISSING_FILE = "Could not find the file. Refresh history before trying again."
_UNVERIFIED_FILE = "Could not verify or find this run file. Refresh history for the latest details."


async def open_run_file(
    resolve: Callable[[], Path],
    opener: Callable[[Path], None],
    set_status: Callable[[str], None],
    *,
    missing: str = _MISSING_FILE,
    unverified: str = _UNVERIFIED_FILE,
) -> None:
    """Open a run's file with this computer's app, off the event loop, and say how it went.

    `missing` and `unverified` name the next step, which depends on the page that asks.
    """

    def open_from_disk() -> None:
        opener(resolve())

    try:
        await run.io_bound(open_from_disk)
    except FileNotFoundError:
        set_status(missing)
    except PathOutsideBaseError, HistoryFileError, ValueError:
        set_status(unverified)
    except OSError:
        set_status("Could not open the file. Check that this computer has an app that can open it.")
    else:
        set_status("Asked this computer to open the file.")


class _HistoryPage:
    def __init__(
        self,
        project_root: Path,
        title: ui.label,
        file_opener: Callable[[Path], None],
        folder_opener: Callable[[Path], None],
    ) -> None:
        self.project_root = project_root
        self.title = title
        self.file_opener = file_opener
        self.folder_opener = folder_opener
        self.view: _HistoryView | None = None
        self.busy = False
        self.rerun_buttons: list[ui.button] = []
        self.summary_opener: ui.button | None = None

    def build(self) -> None:
        with ui.element("div").classes("sta-page"):
            page_heading("History", "Review past runs, open reports, or run failed cases again.")
            self.project_line = ui.label("").classes("font-semibold")
            self.project_line.set_visibility(False)
            with ui.row().classes("items-center gap-3"):
                self.refresh_button = ui.button("Refresh history", on_click=self.sync_history)
                self.cleanup_button = ui.button("Clean up", on_click=self.open_cleanup).props(
                    "outline"
                )
                self.status = status_line("Loading run history…").classes("sta-detail")
            self.cleanup_box = ui.element("section").classes(_PANEL_CLASS)
            self.cleanup_box.props["aria-label"] = "Clean up run files"
            self.cleanup_box.set_visibility(False)
            self.summary_box = ui.element("section").classes(_PANEL_CLASS)
            self.summary_box.props["aria-labelledby"] = "sta-summary-heading"
            self.summary_box.set_visibility(False)
            self.issues_box = ui.column().classes("sta-section sta-empty-group")
            with (
                ui.element("section")
                .classes("sta-section")
                .props('aria-labelledby="sta-history-runs"')
            ):
                heading("Past runs", 3).props('id="sta-history-runs"')
                self.runs_box = ui.column().classes("w-full min-w-0 gap-3")
            with ui.row().classes("items-center gap-3") as self.paging:
                self.previous = ui.button("Previous page", on_click=self.previous_page).props(
                    "outline"
                )
                self.page_text = ui.label("")
                self.next = ui.button("Next page", on_click=self.next_page).props("outline")
        self.set_busy(False)
        ui.timer(0.05, self.refresh, once=True)

    def set_status(self, message: str) -> None:
        if not self.status.is_deleted:
            self.status.set_text(message)

    def set_busy(self, busy: bool) -> None:
        self.busy = busy
        if self.status.is_deleted:
            return
        self.refresh_button.set_enabled(not busy)
        self.cleanup_button.set_enabled(not busy and self.view is not None)
        for button in self.rerun_buttons:
            button.set_enabled(not busy)
        snapshot = HistorySnapshot() if self.view is None else self.view.snapshot
        self.paging.set_visibility(snapshot.total > _PAGE_SIZE)
        self.previous.set_enabled(not busy and snapshot.page > 0)
        self.next.set_enabled(not busy and (snapshot.page + 1) * _PAGE_SIZE < snapshot.total)

    async def sync_history(self) -> None:
        await self.refresh(sync=True)

    async def previous_page(self) -> None:
        if self.view is not None:
            await self.refresh(self.view.snapshot.page - 1)

    async def next_page(self) -> None:
        if self.view is not None:
            await self.refresh(self.view.snapshot.page + 1)

    async def refresh(
        self, page: int = 0, *, sync: bool = False, announcement: str | None = None
    ) -> None:
        if self.busy:
            return
        if self.summary_box.visible:
            self.close_summary()
        if sync and self.cleanup_box.visible:
            self.close_cleanup()
        self.set_busy(True)
        self.set_status(announcement or "Loading run history…")
        try:
            view = await run.io_bound(_load_view, self.project_root, page, sync=sync)
            if self.status.is_deleted:
                return
            self.view = view
            project_name = view.masker.mask_whole(view.project.settings.name)
            set_project_title(self.title, project_name, "History")
            self.project_line.set_text(f"Results for {project_name}")
            self.project_line.set_visibility(True)
            self.render_runs(view)
            snapshot = view.snapshot
            offset = snapshot.page * _PAGE_SIZE
            shown = (
                f"Showing runs {offset + 1} to {offset + len(snapshot.runs)} of {snapshot.total}."
            )
            message = announcement or (
                shown if snapshot.runs else "No past runs yet. Go to Cases to start one."
            )
            if view.sync_failed:
                message += " Could not load shared runs. Select Refresh history to try again."
            self.set_status(message)
        except (PageSourcesError, DatabaseError, sqlite3.Error, OSError, ValueError) as exc:
            detail = exc.message if isinstance(exc, PageSourcesError) else HISTORY_READ_MESSAGE
            if isinstance(exc, PageSourcesError) and not self.title.is_deleted:
                set_project_title(self.title, exc.title, "History")
            self.set_status(f"{announcement} {detail}" if announcement else detail)
        finally:
            self.set_busy(False)

    def render_runs(self, view: _HistoryView) -> None:
        snapshot = view.snapshot
        self.runs_box.clear()
        self.issues_box.clear()
        self.rerun_buttons.clear()
        if snapshot.issues:
            with self.issues_box:
                heading("Problems opening shared runs", 3)
                text_list([_issue_text(view.masker, issue) for issue in snapshot.issues]).classes(
                    "break-words w-full"
                )
        with self.runs_box:
            for entry in snapshot.runs:
                self.render_run(view, entry)
        page_count = (snapshot.total + _PAGE_SIZE - 1) // _PAGE_SIZE
        self.page_text.set_text(f"Page {snapshot.page + 1} of {page_count}")

    def render_run(self, view: _HistoryView, entry: HistoryRun) -> None:
        mask = view.masker.mask_whole
        with ui.element("article").classes(_PANEL_CLASS):
            with (
                ui.row()
                .classes("gap-x-4 gap-y-1 w-full items-baseline")
                .props('role="heading" aria-level="4"')
            ):
                time_tag(entry.started_at).classes("sta-detail")
                ui.label(
                    mask(entry.selection) if entry.selection else "Case selection not recorded"
                )
                ui.label(entry.state.capitalize())
            with ui.row().classes("gap-x-4 gap-y-1 w-full sta-detail"):
                ui.label(f"Environment: {mask(entry.environment)}").classes("min-w-0")
                computer = mask(entry.machine)
                if entry.source != "own":
                    location = f"Imported from {computer}"
                elif entry.machine == current_machine():
                    location = "Ran on this computer"
                else:
                    location = f"Ran on {computer}"
                ui.label(location).classes("min-w-0")
            ui.label(f"Cases: {format_case_counts(entry.counts)}")
            ui.label(_SHARING_STATUS.get(entry.publish_state, entry.publish_state))
            ui.label(f"Run ID: {entry.run_id}").classes("sta-mono sta-detail")
            if entry.run_id in view.missing_tests:
                ui.label(_missing_tests_text(*view.missing_tests[entry.run_id])).classes(
                    "break-words"
                )
            with ui.row().classes("items-center gap-2"):
                if entry.publish_state == "published" and entry.publication_issue:
                    ui.label("See Problems opening shared runs for details about this report.")
                elif entry.publish_state != "files removed":
                    self.file_button(
                        "Open run report",
                        entry,
                        partial(
                            prepare_report_to_open, view.folders, entry, view.project.settings.name
                        ),
                        primary=True,
                    )
                    if entry.run_id in view.allure_available:
                        self.file_button(
                            "Open Allure report",
                            entry,
                            partial(
                                prepare_report_to_open,
                                view.folders,
                                entry,
                                view.project.settings.name,
                                allure=True,
                            ),
                        )
                if entry.can_rerun:
                    button = ui.button("Run failed cases again").props("outline")
                    button.on("click", partial(self.rerun_failed, entry, button))
                    button.props["aria-label"] = f"Run failed cases again ({entry.run_id})"
                    self.rerun_buttons.append(button)
            self.render_folder_actions(view, entry)
            if entry.run_id not in view.allure_available:
                reason = mask(entry.allure_reason or "No report file found.")
                ui.label(f"Allure report unavailable. {reason}").classes("sta-detail")
            failed = view.failed_cases.get(entry.run_id, ())
            if failed:
                self.render_failed_cases(view, entry, failed)
            if entry.traces:
                with ui.element("details").classes("w-full"):
                    TextTag("summary", "Saved browser recordings").classes("cursor-pointer py-1")
                    with ui.column().classes("gap-2 w-full min-w-0"):
                        for trace in entry.traces:
                            self.file_button(
                                f"Open browser recording {Path(trace).name}",
                                entry,
                                partial(resolve_trace, view.folders, entry, trace),
                            ).classes("max-w-full sta-mono")

    def render_folder_actions(self, view: _HistoryView, entry: HistoryRun) -> None:
        shared = entry.publish_state == "published" and not entry.publication_issue
        if not shared and not is_on_this_computer(entry):
            return
        shareable = entry.publish_state != "files removed" and not (
            entry.publish_state == "published" and entry.publication_issue
        )
        with ui.row().classes("items-center gap-2"):
            button = ui.button(
                "Open run folder", on_click=partial(self.open_run_folder, view.folders, entry)
            )
            button.props("outline")
            button.props["aria-label"] = f"Open run folder ({entry.run_id})"
            if shareable:
                share_button = ui.button("Share this run").props("outline")
                share_button.props["aria-label"] = f"Share this run as a zip file ({entry.run_id})"
        if shareable:
            panel = ui.element("section").classes(_PANEL_CLASS)
            panel.set_visibility(False)
            share_button.on("click", partial(self.open_share, view, entry, panel, share_button))

    def render_failed_cases(
        self, view: _HistoryView, entry: HistoryRun, cases: tuple[FailedCase, ...]
    ) -> None:
        with ui.element("details").classes("w-full").props("open"):
            TextTag("summary", f"Why cases failed ({len(cases)})").classes("cursor-pointer py-1")
            with ui.column().classes("gap-3 w-full min-w-0"):
                if not is_on_this_computer(entry):
                    ui.label(
                        "Screenshots and browser recordings stay on the computer that ran the "
                        "tests. Open the run report to see the shared screenshots."
                    ).classes("sta-detail")
                for case in cases:
                    self.render_failed_case(view, entry, case)

    def render_failed_case(self, view: _HistoryView, entry: HistoryRun, case: FailedCase) -> None:
        mask = view.masker.mask_whole
        with ui.element("article").classes("sta-case-card"):
            TextTag("h5", mask(case.title)).classes("font-semibold break-words")
            ui.label(mask(case.reason)).classes("break-words")
            if case.failed_step:
                ui.label(f"Failed at: {mask(case.failed_step)}").classes("break-words")
            if case.passed_on_retry:
                ui.label(
                    "This test failed, then passed when it ran again. The problem may come and "
                    "go. If it keeps happening, tell the person who maintains these tests."
                ).classes("font-semibold break-words")
            if case.screenshots or case.traces:
                with ui.row().classes("items-center gap-2"):
                    several = len(case.screenshots) > 1
                    for number, shot in enumerate(case.screenshots, start=1):
                        self.file_button(
                            f"See screenshot {number}" if several else "See screenshot",
                            entry,
                            partial(resolve_screenshot, view.folders, entry, case, shot),
                            context=case.case_id,
                        )
                    for trace in case.traces:
                        self.file_button(
                            "Open browser recording",
                            entry,
                            partial(resolve_trace, view.folders, entry, trace),
                            context=case.case_id,
                        )
            with ui.element("details").classes("w-full min-w-0"):
                TextTag("summary", "Technical details").classes("cursor-pointer py-1")
                case_name = case.case_id + (f", {case.variant_id}" if case.variant_id else "")
                ui.label(f"Case ID: {mask(case_name)}").classes("sta-detail break-words")
                if case.message:
                    TextTag("pre", hide_paths(view.masker, case.message)).classes(
                        "sta-detail whitespace-pre-wrap break-words"
                    )

    async def open_run_folder(self, folders: Folders, entry: HistoryRun) -> None:
        try:
            folder = await run.io_bound(run_folder, folders, entry)
        except FileNotFoundError:
            self.set_status("Could not find this run's folder. Refresh history and try again.")
            return
        except PathOutsideBaseError, HistoryFileError, ValueError, OSError:
            self.set_status("This run's folder is not available on this computer.")
            return
        try:
            await run.io_bound(self.folder_opener, folder)
        except OSError:
            self.set_status(f"Could not open the folder. You can find it here: {folder}")
        else:
            self.set_status("Opened the run folder in a new window.")

    async def open_share(
        self, view: _HistoryView, entry: HistoryRun, panel: ui.element, opener: ui.button
    ) -> None:
        if self.busy:
            return
        try:
            contents = await run.io_bound(
                share_contents, view.folders, entry, view.project.settings.name
            )
        except FileNotFoundError:
            self.set_status(
                "Could not find this run's report files. Refresh history and try again."
            )
            return
        except PathOutsideBaseError, HistoryFileError, ValueError, OSError:
            self.set_status(
                "Could not verify this run's report files, so nothing can be shared. "
                "Refresh history and try again."
            )
            return
        if panel.is_deleted:
            return
        panel.clear()
        with panel:
            title = heading("Share this run", 4)
            ui.label("The report is always included.")
            screenshots = ui.checkbox("Screenshots", value=True)
            screenshots.set_visibility(contents.screenshots)
            recordings = ui.checkbox("Browser recordings", value=False)
            recordings.set_visibility(contents.recordings)
            ui.label(
                "This file may include sensitive data, such as customer details. "
                "Share it only with people who should see it."
            ).classes("break-words")
            warning = ui.label(
                "Recordings can include a live sign-in. Someone who has the file could use "
                "that account. Share them only with a developer you trust."
            ).classes("font-semibold break-words")
            warning.props('role="status" aria-live="polite"')
            warning.set_visibility(False)
            recordings.on_value_change(lambda event: warning.set_visibility(event.value is True))
            with ui.row().classes("items-center gap-2"):
                ui.button(
                    "Save zip file",
                    on_click=lambda: self.share(
                        view,
                        entry,
                        panel,
                        opener,
                        screenshots=contents.screenshots and screenshots.value is True,
                        recordings=contents.recordings and recordings.value is True,
                    ),
                )
                ui.button("Cancel", on_click=lambda: self.close_share(panel, opener)).props(
                    "outline"
                )
        panel.props["aria-labelledby"] = title.html_id
        panel.set_visibility(True)
        _focus_heading(title)

    def close_share(self, panel: ui.element, opener: ui.button) -> None:
        if panel.is_deleted:
            return
        panel.set_visibility(False)
        panel.clear()
        focus(opener)

    async def share(
        self,
        view: _HistoryView,
        entry: HistoryRun,
        panel: ui.element,
        opener: ui.button,
        *,
        screenshots: bool,
        recordings: bool,
    ) -> None:
        if self.busy:
            return
        project_name = view.project.settings.name
        stem = readable_run_name(entry, project_name, view.masker.mask_whole)
        self.set_busy(True)
        self.set_status("Making a zip file of this run…")
        try:
            target = await run.io_bound(downloads_folder)
            zip_path = await run.io_bound(
                partial(
                    share_run,
                    view.folders,
                    entry,
                    project_name,
                    target,
                    stem,
                    screenshots=screenshots,
                    recordings=recordings,
                )
            )
        except FileNotFoundError:
            self.set_status("Could not find this run's files. Refresh history and try again.")
            return
        except PathOutsideBaseError, HistoryFileError, ValueError:
            self.set_status(
                "Could not verify this run's files, so nothing was shared. "
                "Refresh history and try again."
            )
            return
        except OSError:
            self.set_status(
                "Could not save the zip file. Check that your Downloads folder has free space."
            )
            return
        finally:
            self.set_busy(False)
        self.close_share(panel, opener)
        self.set_status(
            f"Saved {zip_path.name} in your Downloads folder. "
            "You can attach it to an email or a chat."
        )
        with contextlib.suppress(OSError):
            await run.io_bound(self.folder_opener, zip_path.parent)

    def file_button(
        self,
        label: str,
        entry: HistoryRun,
        resolve: Callable[[], Path],
        *,
        primary: bool = False,
        context: str | None = None,
    ) -> ui.button:
        button = ui.button(label, on_click=partial(self.open_file, resolve))
        if not primary:
            button.props("outline")
        about = entry.run_id if context is None else f"{context}, {entry.run_id}"
        button.props["aria-label"] = f"{label} ({about})"
        return button

    async def open_file(self, resolve: Callable[[], Path]) -> None:
        await open_run_file(resolve, self.file_opener, self.set_status)

    async def rerun_failed(self, entry: HistoryRun, opener: ui.button) -> None:
        if self.busy or self.view is None:
            return
        self.close_cleanup()
        self.close_summary()
        db_path = database_path(self.view.folders.work)
        self.set_busy(True)
        self.set_status("Checking which failed cases are still available…")
        try:
            catalogue = await run.io_bound(load_cases_snapshot, self.project_root)
            if self.status.is_deleted:
                return
            if catalogue.error is not None or catalogue.project is None:
                self.set_status(
                    catalogue.error or "Fix the project settings in Setup, then try again."
                )
                return
            cases = {case.pair: case for case in catalogue.cases}
            selection = await run.io_bound(select_failed, db_path, entry.run_id, cases.keys())
            if self.status.is_deleted:
                return
            RunSummaryPanel(
                catalogue.project,
                [cases[pair] for pair in selection.pairs],
                f"Failed cases from run {entry.run_id}",
                set_starting=self.set_busy,
                cancel=self.close_summary,
                environment=entry.environment,
                missing=selection.missing,
            ).open(self.summary_box)
            self.summary_opener = opener
        except DatabaseError, sqlite3.Error, OSError:
            self.set_status("Could not load the failed cases. Refresh history and try again.")
        finally:
            self.set_busy(False)

    def close_summary(self) -> None:
        if self.busy:
            return
        self.summary_box.set_visibility(False)
        self.summary_box.clear()
        if self.summary_opener is not None:
            focus(self.summary_opener)
            self.summary_opener = None
        self.set_status("Run summary closed.")

    def open_cleanup(self) -> None:
        if self.busy or self.view is None:
            return
        self.close_summary()
        self.cleanup_box.clear()
        with self.cleanup_box:
            _CleanupPanel(self, self.view.project, self.view.folders).build()
        self.cleanup_box.set_visibility(True)
        self.set_status("Choose which run folders to check, then preview what would be deleted.")

    def close_cleanup(self) -> None:
        if self.cleanup_box.visible:
            self.cleanup_box.set_visibility(False)
            self.cleanup_box.clear()
            focus(self.cleanup_button)


class _CleanupPanel:
    def __init__(self, page: _HistoryPage, project: Project, folders: Folders) -> None:
        self.page = page
        self.project = project
        self.folders = folders
        self.scope: CleanupScope = "local"
        self.before = date.today().isoformat()
        self.plan: CleanupPlan | None = None

    def build(self) -> None:
        title = heading("Clean up", 3)
        with ui.row().classes("items-end gap-3"):
            self.scope_control = labelled_select(
                "Folders to check",
                [("local", "Run files on this computer"), ("published", "Shared run folders")],
                value=self.scope,
                on_change=self.set_scope,
            )
            self.date_control = labelled_date(
                "Runs before (local date)", value=self.before, on_change=self.set_before
            )
        with ui.row().classes("items-center gap-3"):
            self.preview_button = ui.button("Preview folders", on_click=self.preview)
            self.cancel_button = ui.button("Cancel clean up", on_click=self.cancel).props("outline")
        self.details = ui.column().classes("w-full min-w-0 gap-2")
        _focus_heading(title)

    def set_scope(self, value: str) -> None:
        match value:
            case "local" | "published" as scope:
                self.scope = scope
                self.invalidate()

    def set_before(self, value: str) -> None:
        self.before = value
        self.date_control.props["value"] = value
        self.invalidate()

    def invalidate(self) -> None:
        if self.plan is not None:
            self.page.set_status(
                "Your choices changed. Select Preview folders again before deleting."
            )
        self.plan = None
        self.details.clear()

    def lock(self, busy: bool) -> None:
        self.page.set_busy(busy)
        self.preview_button.set_enabled(not busy)
        self.cancel_button.set_enabled(not busy)
        for control in (self.scope_control, self.date_control):
            control.props.set_bool("disabled", busy)

    def cancel(self) -> None:
        if not self.page.busy:
            self.page.close_cleanup()
            self.page.set_status("Clean up closed.")

    async def preview(self) -> None:
        if self.page.busy or self.details.is_deleted:
            return
        self.invalidate()
        scope, raw_date = self.scope, self.before
        try:
            before = datetime.combine(date.fromisoformat(raw_date), time.min).astimezone()
        except ValueError:
            self.page.set_status("Enter a valid local date, then select Preview folders.")
            return
        self.lock(True)
        self.page.set_status("Checking which folders can be deleted…")
        try:
            plan = await run.io_bound(
                plan_cleanup, self.project, self.folders, before=before.astimezone(UTC), scope=scope
            )
            if self.details.is_deleted:
                return
            if (scope, raw_date) != (self.scope, self.before):
                self.page.set_status(
                    "Your choices changed. Select Preview folders again before deleting."
                )
                return
            self.plan = plan
            self.render_preview(plan, before)
            self.page.set_status(f"Preview ready. Folders you can delete: {_cleanup_count(plan)}.")
        except CleanupError, OSError:
            self.page.set_status("Could not preview the run folders. Check Setup and try again.")
        finally:
            if not self.details.is_deleted:
                self.lock(False)

    def render_preview(self, plan: CleanupPlan, local_cutoff: datetime) -> None:
        with self.details:
            heading("Folders to delete", 4)
            if plan.count or not plan.months:
                ui.label(
                    f"Run folders to delete: {plan.count}. Total size: {plan.total_bytes:,} bytes."
                )
            if plan.months:
                ui.label(f"Month folders to remove if empty: {len(plan.months)}.")
            if plan.skipped:
                heading("Folders that will be kept", 5).classes("font-semibold")
                text_list(
                    [
                        f"{item.folder.parent.name}/{item.folder.name}: {item.reason}"
                        for item in plan.skipped
                    ]
                ).classes("break-words w-full")
            if not plan.runs and not plan.months:
                return
            effect = (
                "for everyone who syncs the shared output folder"
                if plan.scope == "published"
                else "on this computer"
            )
            cutoff = format_local_time(local_cutoff)
            label = f"Delete {_cleanup_count(plan)} from before {cutoff} {effect}"
            confirm = ui.checkbox(label)
            delete = ui.button("Delete", on_click=lambda: self.delete(plan, confirm))
            delete.disable()
            confirm.on_value_change(lambda event: delete.set_enabled(event.value is True))

    async def delete(self, plan: CleanupPlan, confirm: ui.checkbox) -> None:
        if self.page.busy or self.plan is not plan or confirm.value is not True:
            return
        self.lock(True)
        self.invalidate()
        self.page.set_status("Deleting the folders shown in the preview…")
        try:
            runs_removed, months_absent = await run.io_bound(_apply_cleanup, plan)
        except CleanupError, OSError:
            outcome = (
                "Could not finish deleting folders. Preview again to see which folders remain."
            )
        else:
            outcome = "Clean up complete."
            if plan.runs:
                outcome += f" Deleted {_folder_count(runs_removed)}."
                if runs_removed != plan.count:
                    outcome += (
                        f" {_folder_count(plan.count - runs_removed)} could no longer be deleted."
                    )
            if plan.months:
                outcome += (
                    f" Removed {months_absent} of {len(plan.months)} month folders in the preview."
                )
        if self.details.is_deleted:
            return
        self.lock(False)
        self.page.close_cleanup()
        await self.page.refresh(announcement=outcome)
        focus(self.page.cleanup_button)


def render_history_page(
    project_root: Path,
    render_shell: ShellRenderer,
    file_opener: Callable[[Path], None],
    folder_opener: Callable[[Path], None],
) -> None:
    title = render_shell(active="history")
    _HistoryPage(project_root, title, file_opener, folder_opener).build()
