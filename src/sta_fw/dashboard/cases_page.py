"""The Cases page: the case tree, filters, suites, the pre-run summary and starting a run."""

from __future__ import annotations

import logging
from dataclasses import replace
from functools import partial
from pathlib import Path

from nicegui import run, ui
from nicegui.events import ValueChangeEventArguments

from sta_fw.config import BrowserMode
from sta_fw.dashboard.catalogue_store import (
    NO_RESULT,
    RESULT_STATUSES,
    CaseFilter,
    CaseRow,
    CasesSnapshot,
    Pair,
    TreeNode,
    build_tree,
    filter_cases,
    filter_options,
    load_cases_snapshot,
    ordered_selection,
    set_ticked,
    tick_state,
)
from sta_fw.dashboard.run_summary import RunSummaryPanel
from sta_fw.dashboard.widgets import (
    ShellRenderer,
    TextTag,
    cases_text,
    focus,
    heading,
    labelled_select,
    page_heading,
    set_project_title,
    status_line,
)

_LOG = logging.getLogger(__name__)
_ANY = ""


class _CasesPage:
    def __init__(self, project_root: Path, title: ui.label) -> None:
        self.project_root = project_root
        self.title = title
        self.snapshot: CasesSnapshot | None = None
        self.case_filter = CaseFilter()
        self.selected: set[Pair] = set()
        self.checkboxes: list[tuple[TreeNode, ui.checkbox]] = []
        self.syncing = False
        self.loading = False
        self.starting = False
        self.summary_open = False
        self.suite_errors: dict[str, ui.label] = {}
        self.suite_buttons: dict[str, ui.button] = {}

    @property
    def cases(self) -> tuple[CaseRow, ...]:
        return () if self.snapshot is None else self.snapshot.cases

    def build(self) -> None:
        with ui.element("div").classes("sta-page"):
            page_heading("Cases", "Choose cases or a suite, check the summary, then start the run.")
            with ui.row().classes("items-center gap-4"):
                self.refresh_button = ui.button("Refresh cases", on_click=self.refresh).props(
                    "outline"
                )
                self.status = status_line("Looking for cases…").classes("sta-detail")
            self.error = ui.label("").classes("sta-error break-words")
            self.error.set_visibility(False)

            with (
                ui.element("section")
                .classes("sta-section")
                .props('aria-labelledby="sta-suites-heading"')
            ):
                heading("Suites", 3).props('id="sta-suites-heading"')
                self.suites_box = ui.column().classes("w-full gap-2")

            with (
                ui.element("section")
                .classes("sta-section")
                .props('aria-labelledby="sta-filters-heading"')
            ):
                heading("Filters", 3).props('id="sta-filters-heading"')
                self.filters_box = ui.element("div").classes("sta-panel")

            with ui.row().classes("items-center gap-4"):
                self.select_all_button = ui.button(
                    "Select all shown", on_click=self.select_all_shown
                ).props("outline")
                self.run_selected_button = ui.button("Run selected", on_click=self.run_selected)
                self.count_label = ui.label(cases_text(0) + " selected").classes("sta-detail")

            self.summary_box = ui.element("section").classes("sta-panel w-full")
            self.summary_box.props["aria-labelledby"] = "sta-summary-heading"
            self.summary_box.set_visibility(False)

            with (
                ui.element("section")
                .classes("sta-section")
                .props('aria-labelledby="sta-tree-heading"')
            ):
                self.tree_heading = heading("Case list", 3)
                self.tree_heading.props["id"] = "sta-tree-heading"
                self.tree_box = ui.column().classes("w-full gap-0 sta-case-tree")
        # Deferred until the page renders, so collection never delays the first paint.
        ui.timer(0.05, self.refresh, once=True)

    def set_status(self, text: str) -> None:
        if not self.status.is_deleted:
            self.status.set_text(text)

    def set_starting(self, starting: bool) -> None:
        """While a start is pending, nothing may replace the summary that is being started."""
        self.starting = starting
        buttons = [
            self.refresh_button,
            self.select_all_button,
            self.run_selected_button,
            *self.suite_buttons.values(),
        ]
        for button in buttons:
            if not button.is_deleted:
                button.set_enabled(not starting)
        if not starting:
            self.update_count()

    def invalidate_summary(self, reason: str) -> None:
        """Closes an open summary whose selection no longer matches what the page shows."""
        if self.summary_open and not self.starting:
            self.close_summary(f"Run summary closed because {reason}.")

    async def refresh(self) -> None:
        if self.loading or self.starting:
            return
        self.loading = True
        self.set_status("Looking for cases…")
        try:
            try:
                snapshot = await run.io_bound(load_cases_snapshot, self.project_root)
            except Exception as exc:
                _LOG.warning("Loading cases failed: %s", type(exc).__name__)
                snapshot = CasesSnapshot(
                    title=self.title.text,
                    project=None,
                    error="Could not load cases. Select Refresh cases to try again.",
                )
            if self.status.is_deleted:
                return
            self.snapshot = snapshot
            self.invalidate_summary("the case list was refreshed")
            set_project_title(self.title, snapshot.title, "Cases")
            current = {case.pair for case in snapshot.cases}
            self.selected &= current
            self.error.set_text(snapshot.error or "")
            self.error.set_visibility(snapshot.error is not None)
            self.render_suites()
            self.render_filters()
            self.render_tree()
            loaded = f"{cases_text(len(snapshot.cases))} loaded"
            self.set_status(f"{loaded}. {snapshot.error}" if snapshot.error else loaded)
        finally:
            self.loading = False

    def render_suites(self) -> None:
        self.suites_box.clear()
        self.suite_errors = {}
        self.suite_buttons = {}
        snapshot = self.snapshot
        with self.suites_box:
            if snapshot is None or snapshot.project is None:
                ui.label("Fix the project settings in Setup to see suites.")
                return
            if snapshot.suites_error is not None:
                ui.label(snapshot.suites_error).classes("sta-error break-words")
            if not snapshot.suites and snapshot.suites_error is None:
                ui.label("This project has no saved suites. Choose individual cases below.")
            for key, suite in snapshot.suites.items():
                with ui.element("div").classes("flex flex-col gap-1") as group:
                    group.props.update({"role": "group", "aria-label": suite.name})
                    with ui.row().classes("items-center gap-4"):
                        ui.label(suite.name).classes("font-medium")
                        button = ui.button(
                            "Run suite", on_click=lambda _e, name=key: self.run_suite(name)
                        ).props("outline")
                        button.props["aria-label"] = f"Run suite {suite.name}"
                        self.suite_buttons[key] = button
                    error = ui.label("").classes("sta-error break-words")
                    error.set_visibility(False)
                    self.suite_errors[key] = error

    def run_suite(self, key: str) -> None:
        snapshot = self.snapshot
        if snapshot is None or self.starting:
            return
        self.invalidate_summary("another suite was chosen")
        suite = snapshot.suites.get(key)
        error = self.suite_errors.get(key)
        if suite is None or error is None:
            return
        pairs = snapshot.suite_selections[key]
        if isinstance(pairs, str):
            error.set_text(pairs)
            error.set_visibility(True)
            self.set_status(pairs)
            return
        error.set_visibility(False)
        self.open_summary(
            pairs,
            f"Suite: {suite.name}",
            self.suite_buttons[key],
            browser_mode=suite.browser_mode,
        )

    def render_filters(self) -> None:
        self.filters_box.clear()
        options = filter_options(self.cases)
        flt = self.case_filter
        tags = frozenset(tag for tag in flt.tags if tag in options.tags)
        ref_key = flt.ref_key if flt.ref_key in options.references else None
        ref_values = self.reference_values(ref_key)
        self.case_filter = CaseFilter(
            tags=tags,
            ref_key=ref_key,
            ref_value=flt.ref_value if flt.ref_value in ref_values else None,
            app=flt.app if flt.app in options.apps else None,
            last_result=flt.last_result,
        )
        flt = self.case_filter
        with self.filters_box:
            with ui.element("fieldset").classes("sta-fieldset"):
                TextTag("legend", "Tags (match all selected tags)").classes("sta-legend")
                if not options.tags:
                    ui.label("None of these cases has tags.")
                with ui.row().classes("gap-2"):
                    for tag in options.tags:
                        ui.checkbox(
                            tag,
                            value=tag in flt.tags,
                            on_change=lambda e, tag=tag: self.toggle_tag(tag, e),
                        )
            with ui.element("div").classes("sta-filter-fields"):
                labelled_select(
                    "Reference type",
                    [(_ANY, "Any"), *((key, key) for key in options.references)],
                    value=flt.ref_key or _ANY,
                    on_change=self.set_ref_key,
                )
                self.ref_value_box = ui.element("div")
                self.render_ref_values()
                labelled_select(
                    "App",
                    [(_ANY, "Any"), *((app, app) for app in options.apps)],
                    value=flt.app or _ANY,
                    on_change=self.set_app,
                )
                labelled_select(
                    "Last result",
                    [
                        (_ANY, "Any"),
                        *((status, status.capitalize()) for status in RESULT_STATUSES),
                        (NO_RESULT, "Never run"),
                    ],
                    value=flt.last_result or _ANY,
                    on_change=self.set_last_result,
                )

    def reference_values(self, ref_key: str | None) -> tuple[str, ...]:
        if ref_key is None:
            return ()
        return filter_options(self.cases).references.get(ref_key, ())

    def render_ref_values(self) -> None:
        # Only this select is rebuilt when the key changes, so focus stays on the key select.
        self.ref_value_box.clear()
        flt = self.case_filter
        with self.ref_value_box:
            labelled_select(
                "Reference",
                [(_ANY, "Any"), *((value, value) for value in self.reference_values(flt.ref_key))],
                value=flt.ref_value or _ANY,
                on_change=self.set_ref_value,
            )

    def apply_filter(self, case_filter: CaseFilter) -> None:
        self.case_filter = case_filter
        self.invalidate_summary("the filter changed")
        shown = filter_cases(self.cases, self.case_filter)
        # Only what the list shows can run, so a filter lets go of the cases it hides.
        visible = {case.pair for case in shown}
        hidden = len(ordered_selection(self.cases, self.selected - visible))
        self.selected &= visible
        self.render_tree()
        status = f"{cases_text(len(shown))} shown after filtering."
        if hidden:
            noun = "selected case is" if hidden == 1 else "selected cases are"
            status += f" {hidden} {noun} hidden now and no longer selected."
        self.set_status(status)

    def toggle_tag(self, tag: str, event: ValueChangeEventArguments[bool | None]) -> None:
        tags = set(self.case_filter.tags)
        if event.value:
            tags.add(tag)
        else:
            tags.discard(tag)
        self.apply_filter(replace(self.case_filter, tags=frozenset(tags)))

    def set_ref_key(self, value: str) -> None:
        self.apply_filter(replace(self.case_filter, ref_key=value or None, ref_value=None))
        self.render_ref_values()

    def set_ref_value(self, value: str) -> None:
        self.apply_filter(replace(self.case_filter, ref_value=value or None))

    def set_app(self, value: str) -> None:
        self.apply_filter(replace(self.case_filter, app=value or None))

    def set_last_result(self, value: str) -> None:
        self.apply_filter(replace(self.case_filter, last_result=value or None))

    def render_tree(self) -> None:
        self.tree_box.clear()
        self.checkboxes = []
        shown = filter_cases(self.cases, self.case_filter)
        self.tree_heading.set_text(f"Case list ({len(shown)} of {len(self.cases)})")
        with self.tree_box:
            if not shown:
                ui.label(
                    "No cases match. Change the filters to see more cases."
                    if self.cases
                    else "No cases to show. Select Refresh cases to check again."
                )
            for node in build_tree(shown):
                self.render_node(node)
        self.update_count()

    def render_node(self, node: TreeNode) -> None:
        state = tick_state(node, self.selected)
        if not node.children:
            checkbox = ui.checkbox(
                node.title, value=state, on_change=lambda e, n=node: self.on_tick(n, e)
            )
            if node.label != node.title:
                checkbox.props["aria-label"] = node.label
            self.checkboxes.append((node, checkbox))
            return
        with ui.row().classes("items-start no-wrap w-full gap-1"):
            checkbox = ui.checkbox(value=state, on_change=lambda e, n=node: self.on_tick(n, e))
            checkbox.props["aria-label"] = f"Select {node.level} {node.title}"
            self.checkboxes.append((node, checkbox))
            expansion = ui.expansion(
                f"{node.title} ({cases_text(len(node.pairs))})", value=True
            ).classes("w-full min-w-0")
            expansion.props.update(
                {
                    "dense": True,
                    "expand-icon": "M6 9.5 12 15.5 18 9.5 16.6 8.1 12 12.7 7.4 8.1Z",
                }
            )
            with expansion, ui.column().classes("w-full gap-0 sta-tree-children"):
                for child in node.children:
                    self.render_node(child)

    def on_tick(self, node: TreeNode, event: ValueChangeEventArguments[bool | None]) -> None:
        if self.syncing or event.value is None:
            return
        self.selected = set_ticked(self.selected, node, ticked=bool(event.value))
        self.sync_checkboxes()
        self.invalidate_summary("the selection changed")

    def sync_checkboxes(self) -> None:
        self.syncing = True
        try:
            for node, checkbox in self.checkboxes:
                state = tick_state(node, self.selected)
                if checkbox.value != state:
                    checkbox.set_value(state)
        finally:
            self.syncing = False
        self.update_count()

    def all_shown_selected(self) -> bool:
        shown = filter_cases(self.cases, self.case_filter)
        return bool(shown) and all(case.pair in self.selected for case in shown)

    def update_count(self) -> None:
        count = len(ordered_selection(self.cases, self.selected))
        self.count_label.set_text(f"{cases_text(count)} selected")
        if self.starting:
            return
        self.run_selected_button.set_enabled(count > 0)
        self.select_all_button.set_text(
            "Clear selection" if self.all_shown_selected() else "Select all shown"
        )
        self.select_all_button.set_enabled(bool(filter_cases(self.cases, self.case_filter)))

    def select_all_shown(self) -> None:
        if self.starting:
            return
        if self.all_shown_selected():
            self.selected = set()
            self.sync_checkboxes()
            self.invalidate_summary("the selection changed")
            self.set_status("Selection cleared.")
            return
        shown = filter_cases(self.cases, self.case_filter)
        # "Everything shown" is the run: a case ticked earlier but hidden now is let go.
        self.selected = {case.pair for case in shown}
        self.sync_checkboxes()
        self.invalidate_summary("the selection changed")
        self.set_status(f"Selected all {cases_text(len(shown))} shown.")

    def run_selected(self) -> None:
        if self.starting:
            return
        pairs = ordered_selection(self.cases, self.selected)
        if not pairs:
            self.set_status("Select at least one case, then select Run selected.")
            return
        noun = "selected case" if len(pairs) == 1 else "selected cases"
        self.open_summary(pairs, f"{len(pairs)} {noun}", self.run_selected_button)

    def open_summary(
        self,
        pairs: tuple[Pair, ...],
        label: str,
        opener: ui.button,
        *,
        browser_mode: BrowserMode | None = None,
    ) -> None:
        snapshot = self.snapshot
        if self.starting:
            return
        if snapshot is None or snapshot.project is None:
            self.set_status("Fix the project settings in Setup before starting a run.")
            return
        wanted = set(pairs)
        RunSummaryPanel(
            snapshot.project,
            [case for case in snapshot.cases if case.pair in wanted],
            label,
            set_starting=self.set_starting,
            cancel=partial(self.cancel_summary, opener),
            browser_mode=browser_mode,
        ).open(self.summary_box)
        self.summary_open = True

    def cancel_summary(self, opener: ui.button) -> None:
        if not self.starting:
            self.close_summary()
            focus(opener)

    def close_summary(self, status: str = "Run summary closed.") -> None:
        if self.starting:
            return
        self.summary_open = False
        self.summary_box.set_visibility(False)
        self.summary_box.clear()
        self.set_status(status)


def render_cases_page(project_root: Path, render_shell: ShellRenderer) -> None:
    title = render_shell(active="cases")
    _CasesPage(project_root, title).build()
