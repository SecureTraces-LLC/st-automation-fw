"""The Insights page and keyboard-accessible drill-downs into historical cases."""

from __future__ import annotations

import sqlite3
from collections import Counter
from collections.abc import Callable
from datetime import date, timedelta
from functools import partial
from pathlib import Path
from typing import Literal

from nicegui import run, ui

from sta_fw.dashboard.insights_store import (
    DEFAULT_RUN_LIMIT,
    FLAKY_MIN_FLIPS,
    MAX_RUN_LIMIT,
    FlakyCase,
    InsightRange,
    InsightSlice,
    SliceKind,
    read_environments,
    read_flaky_cases,
    read_insights,
)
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
    labelled_number,
    labelled_select,
    page_heading,
    set_project_title,
    set_select_options,
    status_line,
    text_list,
    time_tag,
)
from sta_fw.masking import Masker

type Metric = Literal["count", "status", "rate"]

_DIMENSIONS: dict[str, SliceKind] = {
    kind: kind for kind in ("area", "workflow", "app", "tag", "reference")
}
_RANGES = (
    ("7", "Last 7 days"),
    ("30", "Last 30 days"),
    ("90", "Last 90 days"),
    ("custom", "Custom dates"),
)
_FILTERS_EDITED = "Select Apply filters to see the updated results."
_PAGE_SIZE = 50


def _paginate(total: int, noun: str, label: str, render: Callable[[slice], None]) -> None:
    if total <= _PAGE_SIZE:
        render(slice(0, total))
        return

    start = 0

    def show() -> None:
        end = min(start + _PAGE_SIZE, total)
        render(slice(start, end))
        status.set_text(f"{noun} {start + 1:,} to {end:,} of {total:,}")
        previous.set_enabled(start > 0)
        following.set_enabled(end < total)

    def move(delta: int) -> None:
        nonlocal start
        target = start + delta
        if not 0 <= target < total:
            return
        start = target
        show()
        if start == 0:
            focus(following)
        elif start + _PAGE_SIZE >= total:
            focus(previous)

    with ui.row().classes("w-full items-center gap-2").props('role="group"') as controls:
        controls.props["aria-label"] = label
        previous = ui.button("Previous", on_click=partial(move, -_PAGE_SIZE)).props("outline")
        status = status_line("")
        following = ui.button("Next", on_click=partial(move, _PAGE_SIZE)).props("outline")
    show()


class _InsightsPage:
    def __init__(
        self, path: Path, environments: list[str], status: ui.label, masker: Masker
    ) -> None:
        self.path = path
        self.mask = masker.mask_whole
        self.environments = {str(index): env for index, env in enumerate(environments)}
        self.status = status
        self.reading = False
        today = date.today()
        self.filters = {
            "kind": "area",
            "period": "30",
            "from": (today - timedelta(days=29)).isoformat(),
            "to": today.isoformat(),
            "environment": "",
            "limit": str(DEFAULT_RUN_LIMIT),
        }

    def set_filter(self, key: str, value: str) -> None:
        if value == self.filters[key]:
            return
        self.filters[key] = value
        if key == "period":
            self.custom_dates.set_visibility(value == "custom")
        if not self.reading:
            self.results.clear()
            self.details.clear()
            self.flaky.clear()
            self.status.set_text(_FILTERS_EDITED)

    def build(self) -> None:
        self.inputs: dict[str, ui.element] = {}
        with (
            ui.element("fieldset")
            .classes("sta-panel w-full")
            .props('aria-label="Insights filters"') as self.filter_group,
            ui.row().classes("w-full items-end gap-3 sta-insights-fields"),
        ):
            labelled_select(
                "Group results by",
                [(kind, kind.capitalize()) for kind in _DIMENSIONS],
                value=self.filters["kind"],
                on_change=partial(self.set_filter, "kind"),
            )
            labelled_select(
                "Time range",
                _RANGES,
                value=self.filters["period"],
                on_change=partial(self.set_filter, "period"),
            )
            with ui.row().classes("items-end gap-3 sta-custom-dates") as self.custom_dates:
                self.inputs["from"] = labelled_date(
                    "From date",
                    value=self.filters["from"],
                    on_change=partial(self.set_filter, "from"),
                )
                self.inputs["to"] = labelled_date(
                    "To date",
                    value=self.filters["to"],
                    on_change=partial(self.set_filter, "to"),
                )
            self.custom_dates.set_visibility(False)
            self.environment_select = labelled_select(
                "Environment",
                self.environment_options(),
                value="",
                on_change=partial(self.set_filter, "environment"),
            )
            self.inputs["limit"] = labelled_number(
                "Number of recent runs",
                value=DEFAULT_RUN_LIMIT,
                low=1,
                high=MAX_RUN_LIMIT,
                on_change=partial(self.set_filter, "limit"),
                update_on_input=True,
            )
            ui.button("Apply filters", on_click=self.refresh)
        self.results = ui.element("div").classes("sta-section sta-empty-group")
        self.details = ui.element("div").classes("sta-empty-group")
        self.flaky = ui.element("section").classes("sta-section sta-empty-group")

    def environment_options(self) -> list[tuple[str, str]]:
        return [
            ("", "All environments"),
            *(
                (key, self.mask(value))
                for key, value in sorted(self.environments.items(), key=lambda item: item[1])
            ),
        ]

    def period(self) -> InsightRange:
        choice = self.filters["period"]
        if choice == "custom":
            return InsightRange.from_dates(
                date.fromisoformat(self.filters["from"]), date.fromisoformat(self.filters["to"])
            )
        return InsightRange.last_days(date.today(), int(choice))

    async def refresh(self) -> None:
        if self.reading:
            return
        applied = self.filters.copy()
        for name, element in self.inputs.items():
            element.props["value"] = applied[name]
        self.results.clear()
        self.details.clear()
        self.flaky.clear()
        kind = _DIMENSIONS.get(applied["kind"], "area")
        try:
            period = self.period()
        except ValueError, OverflowError, OSError:
            self.status.set_text("Enter a valid date range with From date on or before To date")
            return
        try:
            limit = int(applied["limit"])
            if not 1 <= limit <= MAX_RUN_LIMIT:
                raise ValueError
        except ValueError:
            self.status.set_text(
                f"Enter a whole number from 1 to {MAX_RUN_LIMIT} for Number of recent runs."
            )
            return
        self.reading = True
        self.filter_group.props["disabled"] = True
        self.status.set_text("Loading results…")
        try:
            recorded_environments = await run.io_bound(read_environments, self.path)
            snapshot = await run.io_bound(
                read_insights,
                self.path,
                kind,
                period,
                environment=self.environments.get(applied["environment"]),
                limit=limit,
            )
            flaky = await run.io_bound(
                read_flaky_cases,
                self.path,
                period,
                environment=self.environments.get(applied["environment"]),
                limit=limit,
            )
        except OSError, sqlite3.Error, ValueError:
            if not self.status.is_deleted:
                self.status.set_text(HISTORY_READ_MESSAGE)
            return
        finally:
            self.reading = False
            if not self.filter_group.is_deleted:
                self.filter_group.props["disabled"] = False
        if self.status.is_deleted:
            return
        if applied != self.filters:
            self.status.set_text(_FILTERS_EDITED)
            return
        added = sorted(set(recorded_environments) - set(self.environments.values()))
        if added:
            for environment in added:
                self.environments[str(len(self.environments))] = environment
            set_select_options(
                self.environment_select, self.environment_options(), applied["environment"]
            )
        if not snapshot.has_runs:
            self.status.set_text(
                "No runs match these filters. Try a wider time range or a different environment."
            )
            return
        if not snapshot.slices:
            missing = {"app": "apps", "tag": "tags", "reference": "references"}
            self.status.set_text(f"These runs have no {missing.get(kind, 'recorded cases')}.")
            return
        self.render_table(snapshot.slices, kind, limit)
        self.render_flaky(flaky, limit)
        self.status.set_text(f"Showing {len(snapshot.slices)} groups by {kind}.")

    def render_flaky(self, cases: tuple[FlakyCase, ...], limit: int) -> None:
        with self.flaky:
            title = heading("Flaky cases", 3)
            self.flaky.props["aria-labelledby"] = title.html_id
            ui.label(
                f"Cases whose result flipped between passed and failed at least {FLAKY_MIN_FLIPS} "
                f"times in their last {limit} runs. A flaky case may fail for reasons other than "
                "the app, such as timing or test data."
            ).classes("sta-detail")
            if not cases:
                ui.label("No flaky cases in these runs.")
                return
            items = [
                self.mask(
                    f"{case.title} ({case.case_id}) · {case.flips} flips · "
                    f"{case.passed} of {case.attempted} passed · "
                    f"latest {case.latest_status}"
                )
                for case in cases
            ]
            text_list(items).classes("sta-cell-wrap")

    def render_table(self, slices: tuple[InsightSlice, ...], kind: SliceKind, limit: int) -> None:
        caption = f"Results by {kind}"
        named_rows = tuple((row, self.mask(row.name)) for row in slices)
        name_counts = Counter(name for _, name in named_rows)
        with self.results:
            pager = ui.element("div").classes("sta-empty-group")
        with (
            self.results,
            ui.element("div").classes("sta-table-wrap").props('role="region" tabindex="0"') as wrap,
            ui.element("table").classes("sta-table"),
        ):
            wrap.props["aria-label"] = caption
            TextTag("caption", caption).classes("sta-table-caption")
            with ui.element("thead"), ui.element("tr"):
                for label in (
                    kind.capitalize(),
                    "Cases",
                    "Latest result",
                    f"Pass rate (last {limit} runs)",
                ):
                    TextTag("th", label).props('scope="col"')
            rows = ui.element("tbody")

        def render(visible: slice) -> None:
            self.details.clear()
            rows.clear()
            with rows:
                for row, name in named_rows[visible]:
                    if kind in {"area", "workflow"} and name_counts[name] > 1:
                        folder = f"{row.category}/{row.value}" if kind == "workflow" else row.value
                        name = f"{name} ({self.mask(folder)})"
                    count = len(row.cases)
                    noun = "case" if count == 1 else "cases"
                    with ui.element("tr"):
                        TextTag("th", name).props('scope="row"').classes("sta-cell-wrap")
                        with ui.element("td"):
                            self.metric_button(
                                row, name, "count", str(count), f"{count} {noun} for {name}"
                            )
                        with ui.element("td"), ui.row().classes("items-center gap-2"):
                            self.metric_button(
                                row,
                                name,
                                "status",
                                row.latest_status.capitalize(),
                                f"Latest result for {name}: {row.latest_status}",
                            )
                            time_tag(row.latest_at).classes("sta-detail")
                        with ui.element("td"):
                            if row.attempted:
                                rate = f"{row.passed / row.attempted:.1%}".replace(".0%", "%")
                                self.metric_button(
                                    row, name, "rate", rate, f"{rate} pass rate for {name}"
                                )
                            else:
                                ui.label("No cases counted in the pass rate")

        with pager:
            _paginate(len(slices), "Rows", "Results pages", render)

    def metric_button(
        self, row: InsightSlice, name: str, metric: Metric, visible_text: str, accessible_name: str
    ) -> None:
        button = ui.button(visible_text).props("outline").classes("sta-metric")
        button.props["aria-label"] = accessible_name
        button.on("click", partial(self.open_cases, row, name, metric, button))

    def open_cases(self, row: InsightSlice, name: str, metric: Metric, trigger: ui.element) -> None:
        titles = {
            "count": f"Cases for {name}",
            "status": f"Cases in the latest run for {name}",
            "rate": f"Cases counted in the pass rate for {name}",
        }
        cases = row.cases
        if metric == "status":
            cases = tuple(case for case in cases if case.in_latest_run)
        elif metric == "rate":
            cases = tuple(case for case in cases if case.attempted)
        self.details.clear()
        with self.details, ui.column().classes("sta-panel w-full"):
            title = heading(titles[metric], 3).classes("sta-cell-wrap")
            title.props('tabindex="-1"')
            case_list = ui.element("div")

            def render(visible: slice) -> None:
                case_list.clear()
                items = []
                for case in cases[visible]:
                    outcome = (
                        f"{case.passed} of {case.attempted} passed"
                        if metric == "rate"
                        else case.latest_status.capitalize()
                    )
                    items.append(self.mask(f"{case.title} ({case.case_id}) · {outcome}"))
                with case_list:
                    text_list(items).classes("sta-cell-wrap")

            _paginate(len(cases), "Cases", "Case pages", render)
            ui.button("Close cases", on_click=partial(self.close_cases, trigger)).props(
                "outline"
            ).classes("self-start")
        focus(title)

    def close_cases(self, trigger: ui.element) -> None:
        self.details.clear()
        focus(trigger)


def render_insights_page(project_root: Path, render_shell: ShellRenderer) -> None:
    title = render_shell(active="insights")
    with ui.element("div").classes("sta-page") as body:
        page_heading(
            "Insights",
            "Compare past results. Select a number or result to see the cases behind it.",
        )
        status = status_line("Loading results…").classes("sta-detail")

        async def load() -> None:
            try:
                sources = await run.io_bound(load_page_sources, project_root)
            except PageSourcesError as exc:
                if not status.is_deleted:
                    set_project_title(title, exc.title, "Insights")
                    status.set_text(exc.message)
                return
            except OSError, sqlite3.Error:
                if not status.is_deleted:
                    status.set_text(HISTORY_READ_MESSAGE)
                return
            if status.is_deleted:
                return
            set_project_title(title, sources.title, "Insights")
            with body:
                page = _InsightsPage(
                    sources.db_path,
                    sorted(sources.project.environments),
                    status,
                    sources.masker,
                )
                page.build()
            await page.refresh()

        ui.timer(0.05, load, once=True)
