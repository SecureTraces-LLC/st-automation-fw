from __future__ import annotations

import re
from contextlib import closing
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest
from playwright.sync_api import Locator, Page, expect

from sta_fw.a11y import assert_accessible
from sta_fw.database import connect_database, database_path, ensure_database, format_utc_timestamp
from tests.browser_styles import assert_readable_text
from tests.integration.test_dashboard import _running_dashboard

pytestmark = [pytest.mark.integration, pytest.mark.browser]

_TAG = "<b>regression</b>"
_CASE = "<b>Review an order</b>"


def _seed_history(
    work: Path,
    *,
    days_ago: int = 45,
    case_count: int = 1,
    tagged: bool = True,
    environment: str = "team-qa",
) -> date:
    db_path = database_path(work)
    ensure_database(db_path)
    started = datetime.now(UTC) - timedelta(days=days_ago)
    run_id = started.strftime("%Y%m%dT%H%M%SZ") + "_HOST_aaaaaa"
    cases = [
        (run_id, f"ORD-{i}", "failed" if case_count > 1 and i == case_count else "passed", _CASE)
        for i in range(1, case_count + 1)
    ]
    with closing(connect_database(db_path)) as conn:
        conn.execute(
            "INSERT INTO runs (run_id, started_at, finished_at, state, environment, source, "
            "machine, user_name, parallel_limit, browser, framework_version) "
            "VALUES (?, ?, ?, ?, ?, 'imported', "
            "'host', 'tester', 1, 'chromium', '0')",
            (
                run_id,
                format_utc_timestamp(started),
                format_utc_timestamp(started + timedelta(minutes=1)),
                "failed" if case_count > 1 else "passed",
                environment,
            ),
        )
        conn.executemany(
            "INSERT INTO results (run_id, case_id, status, area, workflow, scenario, area_title, "
            "workflow_title, scenario_title, case_title) "
            "VALUES (?, ?, ?, 'sales', 'orders', 'checkout', "
            "'Sales', 'Orders', 'Checkout', ?)",
            cases,
        )
        if tagged:
            conn.executemany(
                "INSERT INTO result_tags VALUES (?, ?, '', ?)",
                [(run_id, case_id, _TAG) for _, case_id, _, _ in cases],
            )
        if case_count > 1:
            conn.executemany(
                "INSERT INTO result_tags VALUES (?, ?, '', ?)",
                [(run_id, f"ORD-{i}", f"tag-{i:03}") for i in range(1, case_count + 1)],
            )
    return started.astimezone().date()


@pytest.fixture
def project(tmp_path: Path) -> Path:
    root = tmp_path / "project"
    (root / "environments").mkdir(parents=True)
    (root / "automation.yaml").write_text("name: Insights Demo\n", encoding="utf-8")
    (root / "environments/qa.yaml").write_text("apps: {}\n", encoding="utf-8")
    return root


def _tab_to(page: Page, target: Locator) -> None:
    for _ in range(30):
        page.keyboard.press("Tab")
        if target.evaluate("(element) => element === document.activeElement"):
            return
    raise AssertionError("Keyboard focus did not reach the target")


@pytest.mark.parametrize("width", [1280, 320], ids=["desktop", "320px"])
def test_insights_is_accessible_empty_filtered_and_with_cases_open(
    page: Page, project: Path, tmp_path: Path, width: int
) -> None:
    work = tmp_path / "work"

    page.set_viewport_size({"width": width, "height": 800})
    with _running_dashboard(project, tmp_path / "output", work, tmp_path / "server.log") as port:
        page.goto(f"http://127.0.0.1:{port}/")
        _tab_to(page, page.get_by_role("link", name="Insights"))
        page.keyboard.press("Enter")
        expect(page).to_have_url(re.compile(r"/insights$"))
        expect(page).to_have_title("Insights - Insights Demo")
        expect(
            page.get_by_text(
                "Compare past results. Select a number or result to see the cases behind it."
            )
        ).to_be_visible()
        expect(page.get_by_role("status")).to_have_text(
            "No runs match these filters. Try a wider time range or a different environment."
        )
        assert_accessible(page)

        _seed_history(work, days_ago=44, environment="qa", case_count=2)
        _seed_history(work)
        apply = page.get_by_role("button", name="Apply filters")
        apply.click()
        expect(page.get_by_role("option", name="team-qa")).to_have_count(1)
        expect(page.get_by_role("status")).to_have_text(
            "No runs match these filters. Try a wider time range or a different environment."
        )
        _tab_to(page, page.get_by_label("Group results by"))
        for _ in range(3):
            page.keyboard.press("ArrowDown")
        _tab_to(page, page.get_by_label("Time range"))
        page.keyboard.press("ArrowDown")
        _tab_to(page, page.get_by_label("Environment"))
        page.keyboard.press("End")
        _tab_to(page, page.get_by_role("button", name="Apply filters"))
        page.keyboard.press("Enter")

        table = page.get_by_role("table", name="Results by tag")
        expect(table.get_by_role("rowheader", name=_TAG)).to_be_visible()
        assert_readable_text(page)
        status_cell = table.get_by_role("cell", name=re.compile(r"passed.*UTC", re.I))
        expect(status_cell).to_be_visible()
        assert status_cell.get_by_role("button").evaluate(
            "(button) => parseFloat(getComputedStyle(button.parentElement).gap) > 0"
        )
        expect(table.get_by_role("button", name=re.compile(r"100%"))).to_be_visible()
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
        assert_accessible(page)

        count = table.get_by_role("button", name=f"1 case for {_TAG}")
        _tab_to(page, count)
        page.keyboard.press("Enter")
        details = page.get_by_role("heading", name=f"Cases for {_TAG}")
        expect(details).to_be_focused()
        expect(page.get_by_role("listitem").filter(has_text=f"{_CASE} (ORD-1)")).to_be_visible()
        assert_accessible(page)

        _tab_to(page, page.get_by_role("button", name="Close cases"))
        page.keyboard.press("Enter")
        expect(count).to_be_focused()
        expect(details).to_have_count(0)

        latest = table.get_by_role("button", name=f"Latest result for {_TAG}: passed")
        _tab_to(page, latest)
        page.keyboard.press("Enter")
        expect(
            page.get_by_role("heading", name=f"Cases in the latest run for {_TAG}")
        ).to_be_focused()
        expect(
            page.get_by_role("listitem").filter(has_text=f"{_CASE} (ORD-1) · Passed")
        ).to_be_visible()
        expect(page.get_by_role("listitem").filter(has_text="ORD-2")).to_have_count(0)
        assert_accessible(page)
        page.get_by_role("button", name="Close cases").click()

        rate = table.get_by_role("button", name=f"100% pass rate for {_TAG}")
        _tab_to(page, rate)
        page.keyboard.press("Enter")
        rate_details = page.get_by_role(
            "heading", name=f"Cases counted in the pass rate for {_TAG}"
        )
        expect(rate_details).to_be_focused()
        expect(page.get_by_role("listitem").filter(has_text="1 of 1 passed")).to_be_visible()
        assert_accessible(page)


@pytest.mark.parametrize(
    ("kind", "folder_label", "catalogue_label"),
    [
        ("area", "sales", "Sales operations"),
        ("workflow", "sales / orders", "Sales operations / Order processing"),
    ],
    ids=["area", "workflow"],
)
def test_insights_labels_historical_slices_with_current_case_titles(
    page: Page,
    project: Path,
    tmp_path: Path,
    kind: str,
    folder_label: str,
    catalogue_label: str,
) -> None:
    work = tmp_path / "work"
    _seed_history(work, days_ago=1)
    area = project / "workflows" / "sales"
    workflow = area / "orders"
    workflow.mkdir(parents=True)
    (area / "__init__.py").write_text('"""Sales operations"""\n', encoding="utf-8")
    (workflow / "__init__.py").write_text('"""Order processing"""\n', encoding="utf-8")
    (workflow / "test_checkout.py").write_text(
        'import pytest\n\n@pytest.mark.case_id("ORD-1")\ndef test_order():\n    assert True\n',
        encoding="utf-8",
    )

    with _running_dashboard(project, tmp_path / "output", work, tmp_path / "server.log") as port:
        base_url = f"http://127.0.0.1:{port}"
        table = page.get_by_role("table", name=f"Results by {kind}")

        def open_slice() -> None:
            page.goto(f"{base_url}/insights")
            expect(page.get_by_role("table", name="Results by area")).to_be_visible()
            if kind != "area":
                page.get_by_label("Group results by").select_option(kind)
                page.get_by_role("button", name="Apply filters").click()

        open_slice()
        expect(table.get_by_role("rowheader", name=folder_label, exact=True)).to_be_visible()

        page.goto(f"{base_url}/cases")
        expect(page.get_by_role("status")).to_have_text("1 case loaded", timeout=30_000)

        open_slice()
        expect(table.get_by_role("rowheader", name=catalogue_label, exact=True)).to_be_visible()
        table.get_by_role("button", name=f"1 case for {catalogue_label}", exact=True).click()
        expect(page.get_by_role("listitem").filter(has_text=f"{_CASE} (ORD-1)")).to_be_visible()


def test_insights_distinguishes_areas_and_workflows_with_the_same_title(
    page: Page, project: Path, tmp_path: Path
) -> None:
    work = tmp_path / "work"
    _seed_history(work, days_ago=1, case_count=3)
    with closing(connect_database(database_path(work))) as conn:
        conn.execute("UPDATE results SET area = 'sales_old' WHERE case_id = 'ORD-2'")
        conn.execute(
            "UPDATE results SET area = 'billing', area_title = 'Billing', "
            "workflow = 'invoices', workflow_title = 'Invoices' WHERE case_id = 'ORD-3'"
        )
        conn.execute(
            "INSERT INTO cases (case_id, node_id, area, workflow, scenario, area_title, "
            "workflow_title, scenario_title, case_title, file, line) "
            "SELECT case_id, case_id, area, workflow, scenario, area_title, "
            "workflow_title, scenario_title, case_title, 'test_case.py', 1 FROM results"
        )

    with _running_dashboard(project, tmp_path / "output", work, tmp_path / "server.log") as port:
        page.goto(f"http://127.0.0.1:{port}/insights")
        for kind, original, other, unique in (
            ("area", "Sales (sales)", "Sales (sales_old)", "Billing"),
            (
                "workflow",
                "Sales / Orders (sales/orders)",
                "Sales / Orders (sales_old/orders)",
                "Billing / Invoices",
            ),
        ):
            if kind == "workflow":
                page.get_by_label("Group results by").select_option(kind)
                page.get_by_role("button", name="Apply filters").click()
            table = page.get_by_role("table", name=f"Results by {kind}")
            for name in (original, other, unique):
                expect(table.get_by_role("rowheader", name=name, exact=True)).to_be_visible()
            table.get_by_role("button", name=f"1 case for {other}", exact=True).click()
            expect(page.get_by_role("heading", name=f"Cases for {other}")).to_be_focused()
            expect(page.get_by_role("listitem").filter(has_text="ORD-2")).to_be_visible()
            expect(page.get_by_role("listitem").filter(has_text="ORD-1")).to_have_count(0)
            assert_accessible(page)
            page.get_by_role("button", name="Close cases").click()


def test_applied_date_and_run_limit_values_persist(
    page: Page, project: Path, tmp_path: Path
) -> None:
    work = tmp_path / "work"
    day = _seed_history(work)
    start = (day - timedelta(days=1)).isoformat()
    end = (day + timedelta(days=1)).isoformat()
    with _running_dashboard(project, tmp_path / "output", work, tmp_path / "server.log") as port:
        page.goto(f"http://127.0.0.1:{port}/insights")
        expect(page.get_by_role("status")).to_have_text(
            "No runs match these filters. Try a wider time range or a different environment.",
            timeout=30_000,
        )
        page.get_by_label("Time range").select_option("custom")
        fields = {"Number of recent runs": "2", "From date": start, "To date": end}
        for label, value in fields.items():
            page.get_by_label(label).fill(value)
        page.get_by_role("button", name="Apply filters").click()
        expect(page.get_by_role("columnheader", name="Pass rate (last 2 runs)")).to_be_visible()
        for label, value in fields.items():
            field = page.get_by_label(label)
            expect(field).to_have_value(value)


def test_filters_are_disabled_while_the_applied_query_is_running(
    page: Page, project: Path, tmp_path: Path
) -> None:
    work = tmp_path / "work"
    day = _seed_history(work, days_ago=1).isoformat()
    db_path = database_path(work)
    with _running_dashboard(project, tmp_path / "output", work, tmp_path / "server.log") as port:
        page.goto(f"http://127.0.0.1:{port}/insights")
        expect(page.get_by_role("table", name="Results by area")).to_be_visible(timeout=30_000)
        page.get_by_label("Time range").select_option("custom")
        page.get_by_label("From date").fill(day)
        page.get_by_label("To date").fill(day)
        page.get_by_label("Group results by").select_option("tag")
        apply = page.get_by_role("button", name="Apply filters")
        fields = [
            page.get_by_label(label)
            for label in (
                "Group results by",
                "Time range",
                "From date",
                "To date",
                "Environment",
                "Number of recent runs",
            )
        ]
        with closing(connect_database(db_path)) as writer:
            assert writer.execute("PRAGMA journal_mode = DELETE").fetchone()[0] == "delete"
            writer.execute("BEGIN EXCLUSIVE")
            apply.click()
            expect(page.get_by_role("status")).to_have_text("Loading results…")
            expect(apply).to_be_disabled(timeout=2_000)
            for field in fields:
                expect(field).to_be_disabled(timeout=1_000)
            expect(page.get_by_role("table")).to_have_count(0)
            writer.execute("ROLLBACK")
        expect(page.get_by_role("table", name="Results by tag")).to_be_visible()
        expect(apply).to_be_enabled()
        for field in fields:
            expect(field).to_be_enabled()
        page.get_by_label("Group results by").select_option("area")
        expect(page.get_by_role("status")).to_have_text(
            "Select Apply filters to see the updated results."
        )
        expect(page.get_by_role("table")).to_have_count(0)


def test_insights_distinguishes_runs_without_dimension_values_from_no_runs(
    page: Page, project: Path, tmp_path: Path
) -> None:
    work = tmp_path / "work"
    _seed_history(work, days_ago=1, tagged=False)
    with _running_dashboard(project, tmp_path / "output", work, tmp_path / "server.log") as port:
        page.goto(f"http://127.0.0.1:{port}/insights")
        expect(page.get_by_role("table", name="Results by area")).to_be_visible(timeout=30_000)
        status = page.get_by_role("status")
        apply = page.get_by_role("button", name="Apply filters")
        for kind in ("tag", "reference", "app"):
            page.get_by_label("Group results by").select_option(kind)
            apply.click()
            expect(status).to_have_text(f"These runs have no {kind}s.")
            expect(page.get_by_role("table")).to_have_count(0)

        page.get_by_label("Environment").select_option(label="qa")
        apply.click()
        expect(status).to_have_text(
            "No runs match these filters. Try a wider time range or a different environment."
        )


def test_slice_and_case_pages_bound_the_render_with_full_totals(
    page: Page, project: Path, tmp_path: Path
) -> None:
    work = tmp_path / "work"
    _seed_history(work, days_ago=1, case_count=56)
    with _running_dashboard(project, tmp_path / "output", work, tmp_path / "server.log") as port:
        page.goto(f"http://127.0.0.1:{port}/insights")
        expect(page.get_by_role("table", name="Results by area")).to_be_visible(timeout=30_000)
        page.get_by_label("Group results by").select_option("tag")
        page.get_by_role("button", name="Apply filters").click()
        table = page.get_by_role("table", name="Results by tag")
        expect(table.get_by_role("rowheader")).to_have_count(50)

        slices = page.get_by_role("group", name="Results pages")
        expect(slices.get_by_role("status")).to_have_text("Rows 1 to 50 of 57")
        expect(slices.get_by_role("button", name="Previous")).to_be_disabled()
        next_slice = slices.get_by_role("button", name="Next")
        _tab_to(page, next_slice)
        page.keyboard.press("Enter")
        expect(slices.get_by_role("status")).to_have_text("Rows 51 to 57 of 57")
        expect(table.get_by_role("rowheader")).to_have_count(7)
        expect(table.get_by_role("rowheader", name="tag-056")).to_be_visible()
        expect(next_slice).to_be_disabled()
        slices.get_by_role("button", name="Previous").click()
        expect(slices.get_by_role("status")).to_have_text("Rows 1 to 50 of 57")

        expect(table.get_by_role("button", name=f"98.2% pass rate for {_TAG}")).to_be_visible()
        table.get_by_role("button", name=f"56 cases for {_TAG}").click()
        expect(page.get_by_role("listitem")).to_have_count(50)
        cases = page.get_by_role("group", name="Case pages")
        expect(cases.get_by_role("status")).to_have_text("Cases 1 to 50 of 56")
        cases.get_by_role("button", name="Next").click()
        expect(cases.get_by_role("status")).to_have_text("Cases 51 to 56 of 56")
        expect(page.get_by_role("listitem")).to_have_count(6)
        expect(cases.get_by_role("button", name="Next")).to_be_disabled()
        assert_accessible(page)
        cases.get_by_role("button", name="Previous").click()
        expect(page.get_by_role("listitem")).to_have_count(50)


def _seed_flaky_case(work: Path, statuses: list[str]) -> None:
    db_path = database_path(work)
    ensure_database(db_path)
    with closing(connect_database(db_path)) as conn:
        for days_ago, status in zip(range(len(statuses), 0, -1), statuses, strict=True):
            started = datetime.now(UTC) - timedelta(days=days_ago)
            run_id = started.strftime("%Y%m%dT%H%M%SZ") + "_HOST_flaky1"
            conn.execute(
                "INSERT INTO runs (run_id, started_at, finished_at, state, environment, source, "
                "machine, user_name, parallel_limit, browser, framework_version) "
                "VALUES (?, ?, ?, ?, 'qa', 'imported', 'host', 'tester', 1, 'chromium', '0')",
                (
                    run_id,
                    format_utc_timestamp(started),
                    format_utc_timestamp(started + timedelta(minutes=1)),
                    status,
                ),
            )
            conn.execute(
                "INSERT INTO results (run_id, case_id, status, area, workflow, scenario, "
                "area_title, workflow_title, scenario_title, case_title) "
                "VALUES (?, 'ORD-9', ?, 'sales', 'orders', 'checkout', "
                "'Sales', 'Orders', 'Checkout', 'Pay by card')",
                (run_id, status),
            )


def test_insights_lists_a_case_that_keeps_flipping_as_flaky(
    page: Page, project: Path, tmp_path: Path
) -> None:
    work = tmp_path / "work"
    _seed_flaky_case(work, ["passed", "failed", "passed", "failed"])

    with _running_dashboard(project, tmp_path / "output", work, tmp_path / "server.log") as port:
        page.goto(f"http://127.0.0.1:{port}/insights")
        flaky = page.get_by_role("region", name="Flaky cases")

        expect(flaky.get_by_role("listitem")).to_have_text(
            ["Pay by card (ORD-9) · 3 flips · 2 of 4 passed · latest failed"],
            timeout=15_000,
        )
        assert_accessible(page)
