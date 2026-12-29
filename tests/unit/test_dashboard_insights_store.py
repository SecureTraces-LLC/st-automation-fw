from __future__ import annotations

from contextlib import closing
from datetime import UTC, date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from sta_fw.dashboard import insights_store
from sta_fw.dashboard.auto_retry import retry_label
from sta_fw.dashboard.insights_store import InsightRange, InsightsSnapshot, SliceKind, read_insights
from sta_fw.database import connect_database, connect_readonly, database_path, ensure_database
from sta_fw.markers import CatalogueEntry
from sta_fw.masking import Masker
from sta_fw.recorder import RunRecorder
from sta_fw.records import CaseRecord


@pytest.fixture
def history(tmp_path: Path) -> Path:
    path = database_path(tmp_path)
    ensure_database(path)
    with closing(connect_database(path)) as conn:
        conn.executemany(
            "INSERT INTO runs (run_id, started_at, finished_at, state, environment, source, "
            "machine, user_name, parallel_limit, browser, framework_version) "
            "VALUES (?, ?, ?, ?, ?, ?, 'host', 'tester', 1, 'chromium', '0')",
            [
                (
                    "before",
                    "2026-12-16T04:59:59.999999Z",
                    "2026-12-16T05:10:00Z",
                    "passed",
                    "qa",
                    "own",
                ),
                ("first", "2026-12-16T05:00:00Z", "2026-12-16T05:10:00Z", "passed", "qa", "own"),
                (
                    "second",
                    "2026-12-16T09:00:00Z",
                    "2026-12-16T09:10:00Z",
                    "stopped",
                    "qa",
                    "imported",
                ),
                (
                    "third",
                    "2026-12-16T10:00:00Z",
                    "2026-12-16T10:10:00Z",
                    "interrupted",
                    "qa",
                    "imported",
                ),
                ("prod", "2026-12-16T11:00:00Z", "2026-12-16T11:10:00Z", "error", "prod", "own"),
                ("live", "2026-12-16T12:00:00Z", None, "running", "qa", "own"),
                ("end", "2026-12-17T05:00:00Z", "2026-12-17T05:10:00Z", "passed", "qa", "own"),
            ],
        )
        results = [
            ("before", "OUT-1", "", "passed", "sales", "orders", "Before range"),
            ("first", "ORD-1", "a", "passed", "sales", "orders", "Old title"),
            ("first", "ORD-1", "b", "passed", "sales", "orders", "Old title"),
            ("first", "ORD-2", "", "passed", "sales", "orders", "Own case"),
            ("second", "ORD-1", "a", "passed", "sales", "orders", "New title"),
            ("second", "ORD-1", "b", "failed", "sales", "orders", "New title"),
            ("second", "ORD-3", "", "stopped", "sales", "orders", "Stopped case"),
            ("second", "ORD-4", "", "not run", "sales", "orders", "Unstarted case"),
            ("third", "ORD-2", "", "skipped", "sales", "orders", "Own case"),
            ("third", "ORD-5", "", "passed", "sales", "orders", "Imported case"),
            ("third", "ORD-6", "", "stopped", "sales", "orders", "Interrupted case"),
            ("prod", "ORD-7", "", "error", "support", "orders", "Production case"),
            ("live", "OUT-2", "", "passed", "sales", "orders", "Live case"),
            ("end", "OUT-3", "", "passed", "sales", "orders", "End of range"),
        ]
        conn.executemany(
            "INSERT INTO results (run_id, case_id, variant_id, status, area, workflow, "
            "case_title, scenario, area_title, workflow_title, scenario_title) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, 'checkout', 'Area', 'Workflow', 'Scenario')",
            results,
        )
        conn.executemany(
            "INSERT INTO result_tags VALUES (?, ?, ?, 'smoke')", [row[:3] for row in results]
        )
        conn.executemany(
            "INSERT INTO result_apps VALUES (?, ?, ?, 'shop')", [row[:3] for row in results]
        )
        conn.executemany(
            "INSERT INTO result_refs VALUES (?, ?, ?, 'jira', 'PROJ-1')",
            [row[:3] for row in results],
        )
        conn.execute("INSERT INTO result_refs VALUES ('third', 'ORD-5', '', 'issue', 'PROJ-1')")
        conn.execute("INSERT INTO result_tags VALUES ('third', 'ORD-2', '', 'skip-only')")
    return path


_RANGE = InsightRange.from_dates(
    date(2026, 12, 16), date(2026, 12, 16), tz=timezone(timedelta(hours=-5))
)


@pytest.mark.parametrize(
    ("kind", "category", "value"),
    [
        ("area", "", "sales"),
        ("workflow", "sales", "orders"),
        ("app", "", "shop"),
        ("tag", "", "smoke"),
        ("reference", "jira", "PROJ-1"),
    ],
    ids=["area", "workflow", "app", "tag", "reference"],
)
def test_slices_use_recorded_metadata_for_both_own_and_imported_runs(
    history: Path, kind: SliceKind, category: str, value: str
) -> None:
    result = next(
        row
        for row in read_insights(history, kind, _RANGE, environment="qa").slices
        if (row.category, row.value) == (category, value)
    )

    assert result.latest_status == "stopped"
    assert result.latest_at == datetime(2026, 12, 16, 10, tzinfo=UTC)
    assert (result.passed, result.attempted) == (3, 6)
    assert [(case.case_id, case.latest_status) for case in result.cases] == [
        ("ORD-1", "failed"),
        ("ORD-2", "skipped"),
        ("ORD-3", "stopped"),
        ("ORD-5", "passed"),
        ("ORD-6", "stopped"),
    ]
    assert result.cases[0].title == "New title"
    assert [case.case_id for case in result.cases if case.in_latest_run] == [
        "ORD-2",
        "ORD-5",
        "ORD-6",
    ]


def test_n_applies_to_runs_in_each_slice_and_keeps_the_full_case_count(history: Path) -> None:
    (smoke,) = [
        row
        for row in read_insights(history, "tag", _RANGE, environment="qa", limit=1).slices
        if row.value == "smoke"
    ]

    assert len(smoke.cases) == 5
    assert (smoke.passed, smoke.attempted) == (1, 2)
    assert [(case.case_id, case.attempted) for case in smoke.cases if case.attempted] == [
        ("ORD-5", 1),
        ("ORD-6", 1),
    ]
    issue, jira = read_insights(history, "reference", _RANGE, environment="qa", limit=2).slices
    assert (issue.category, issue.value, issue.passed, issue.attempted) == ("issue", "PROJ-1", 1, 1)
    assert (jira.category, jira.value, jira.passed, jira.attempted) == ("jira", "PROJ-1", 1, 4)


def test_skipped_only_slice_has_a_status_and_no_scored_attempts(history: Path) -> None:
    (skipped,) = [
        row for row in read_insights(history, "tag", _RANGE).slices if row.value == "skip-only"
    ]

    assert skipped.latest_status == "skipped"
    assert (skipped.passed, skipped.attempted) == (0, 0)
    assert [case.case_id for case in skipped.cases] == ["ORD-2"]


def test_environment_filter_and_workflows_with_the_same_name(history: Path) -> None:
    sales, support = read_insights(history, "workflow", _RANGE).slices
    assert (sales.category, support.category) == ("sales", "support")
    assert sales.value == support.value == "orders"
    assert support.latest_status == "error"
    assert (support.passed, support.attempted) == (0, 1)
    assert read_insights(history, "workflow", _RANGE, environment="prod").slices == (support,)
    assert read_insights(
        history, "workflow", _RANGE, environment="' OR 1=1 --"
    ) == InsightsSnapshot((), has_runs=False)


@pytest.mark.parametrize("days", [7, 30, 90])
def test_presets_include_today_and_the_preceding_calendar_days(days: int) -> None:
    today = date(2026, 12, 16)

    chosen = InsightRange.last_days(today, days, tz=timezone(timedelta(hours=-5)))

    assert chosen.start == datetime(2026, 12, 17, 5, tzinfo=UTC) - timedelta(days=days)
    assert chosen.end == datetime(2026, 12, 17, 5, tzinfo=UTC)


def test_missing_database_returns_no_slices_and_creates_no_database(tmp_path: Path) -> None:
    path = database_path(tmp_path / "work")

    assert read_insights(path, "area", _RANGE) == InsightsSnapshot((), has_runs=False)
    assert not path.parent.exists()


def test_variant_dimensions_are_matched_before_outcomes_roll_up(history: Path) -> None:
    with closing(connect_database(history)) as conn:
        conn.execute("INSERT INTO result_apps VALUES ('second', 'ORD-1', 'a', 'billing')")
        conn.execute("INSERT INTO result_tags VALUES ('second', 'ORD-1', 'a', 'card')")
        conn.execute("INSERT INTO result_refs VALUES ('second', 'ORD-1', 'b', 'issue', 'DECLINED')")
    examples: tuple[tuple[SliceKind, str, str], ...] = (
        ("app", "billing", "passed"),
        ("tag", "card", "passed"),
        ("reference", "DECLINED", "failed"),
    )
    for kind, value, expected in examples:
        slices = read_insights(history, kind, _RANGE).slices
        row = next(row for row in slices if row.value == value)
        assert [(case.case_id, case.latest_status) for case in row.cases] == [("ORD-1", expected)]


def test_range_spans_the_local_spring_forward_day() -> None:
    day = date(2026, 3, 8)
    period = InsightRange.from_dates(day, day, tz=ZoneInfo("America/New_York"))
    assert period.start == datetime(2026, 3, 8, 5, tzinfo=UTC)
    assert period.end == datetime(2026, 3, 9, 4, tzinfo=UTC)


def test_latest_run_compares_subsecond_time_before_run_id(history: Path) -> None:
    with closing(connect_database(history)) as conn:
        conn.execute("UPDATE runs SET started_at = '2026-12-16T10:00:00Z' WHERE run_id = 'third'")
        conn.execute(
            "UPDATE runs SET started_at = '2026-12-16T10:00:00.01Z' WHERE run_id = 'second'"
        )
    (row,) = read_insights(history, "area", _RANGE, environment="qa", limit=1).slices
    assert row.latest_at == datetime(2026, 12, 16, 10, microsecond=10000, tzinfo=UTC)
    assert row.latest_status == "failed"
    assert (row.passed, row.attempted) == (0, 2)


def test_indexed_filter_keeps_imported_basic_and_week_dates(history: Path) -> None:
    with closing(connect_database(history)) as conn:
        conn.execute("UPDATE runs SET started_at = '20261216T090000Z' WHERE run_id = 'second'")
        conn.execute("UPDATE runs SET started_at = '2026-W51-3T10:00Z' WHERE run_id = 'third'")
    (row,) = read_insights(history, "area", _RANGE, environment="qa").slices
    assert row.latest_at == datetime(2026, 12, 16, 10, tzinfo=UTC)
    assert (row.passed, row.attempted) == (3, 6)


def test_insights_uses_the_started_at_index(history: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    statements: list[str] = []

    class InspectingConnection:
        def __init__(self) -> None:
            self.connection = connect_readonly(history)

        def __getattr__(self, name: str) -> object:
            return getattr(self.connection, name)

        def execute(self, sql: str, params: dict[str, object] | tuple[()] = ()) -> object:
            if sql.lstrip().startswith("WITH"):
                for row in self.connection.execute("EXPLAIN QUERY PLAN " + sql, params):
                    statements.append(row["detail"])
            return self.connection.execute(sql, params)

    monkeypatch.setattr(insights_store, "connect_readonly", lambda _: InspectingConnection())
    assert read_insights(history, "area", _RANGE).has_runs
    assert any(
        "idx_runs_started_at" in detail and "started_at>?" in detail for detail in statements
    )


def test_app_pass_rate_includes_a_started_case_that_was_stopped(history: Path) -> None:
    with closing(connect_database(history)) as conn:
        conn.execute("DELETE FROM results WHERE run_id = 'live'")
    recorder = RunRecorder(history, "live", history.parent, Masker(()))
    entry = CatalogueEntry(
        case_id="ORD-8",
        variant_id="",
        node_id="node",
        area="sales",
        workflow="orders",
        area_title="Sales",
        workflow_title="Orders",
        scenario_title="Orders",
        case_title="Pay",
        tags=[],
        refs=[],
        serial_key=None,
        serial_order=None,
        apps=["shop"],
        file="workflows/sales/orders/test_orders.py",
        line=1,
    )
    recorder.record_case_started("ORD-8", "", entry=entry)
    completed = entry.model_copy(update={"case_id": "ORD-9"})
    recorder.record_case_started("ORD-9", "", entry=completed)
    recorder.record_case_finished(
        completed,
        CaseRecord(),
        used_apps=["billing"],
    )
    recorder.finish_run(1, stopped=True)
    shop = next(row for row in read_insights(history, "app", _RANGE).slices if row.value == "shop")
    assert (shop.passed, shop.attempted) == (3, 8)
    assert any(case.case_id == "ORD-8" and case.latest_status == "stopped" for case in shop.cases)
    assert all(case.case_id != "ORD-9" for case in shop.cases)


def test_a_retry_run_does_not_change_insights(history: Path) -> None:
    kinds: tuple[SliceKind, ...] = ("area", "workflow", "tag")
    before = {kind: read_insights(history, kind, _RANGE) for kind in kinds}
    with closing(connect_database(history)) as conn:
        conn.execute(
            "INSERT INTO runs (run_id, started_at, finished_at, state, environment, source,"
            " machine, user_name, parallel_limit, browser, framework_version, selection)"
            " VALUES ('retry', '2026-12-16T09:30:00Z', '2026-12-16T09:40:00Z', 'passed', 'qa',"
            " 'own', 'host', 'tester', 1, 'chromium', '0', ?)",
            (retry_label("second"),),
        )
        conn.execute(
            "INSERT INTO results (run_id, case_id, variant_id, status, area, workflow,"
            " case_title, scenario, area_title, workflow_title, scenario_title)"
            " VALUES ('retry', 'ORD-1', 'b', 'passed', 'sales', 'orders', 'New title',"
            " 'checkout', 'Area', 'Workflow', 'Scenario')"
        )
        conn.execute("INSERT INTO result_tags VALUES ('retry', 'ORD-1', 'b', 'smoke')")
    for kind, snapshot in before.items():
        assert read_insights(history, kind, _RANGE) == snapshot
