"""Historical case outcomes grouped by a recorded dimension."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta, tzinfo
from itertools import groupby, pairwise
from pathlib import Path
from typing import Literal

from sta_fw.database import connect_readonly, format_utc_timestamp, register_utc_timestamp
from sta_fw.records import ResultStatus

type SliceKind = Literal["area", "workflow", "app", "tag", "reference"]

DEFAULT_RUN_LIMIT = 10
MAX_RUN_LIMIT = 2**63 - 1

# Each fragment supplies the slice's two-part key. Values always come from the bound query.
_DIMENSION_COLUMNS: dict[SliceKind, tuple[str, str, str]] = {
    "area": ("''", "result.area", ""),
    "workflow": ("result.area", "result.workflow", ""),
    "app": ("''", "dimension.app", "result_apps"),
    "tag": ("''", "dimension.tag", "result_tags"),
    "reference": ("dimension.key", "dimension.value", "result_refs"),
}
# Best to worst; a case's outcome in a run is the worst of its variants' results.
_STATUSES: tuple[ResultStatus, ...] = ("skipped", "passed", "stopped", "failed", "error")
# The rank is the status's index in _STATUSES, so the query and the lookup cannot disagree.
_OUTCOME = (
    "CASE result.status "
    + " ".join(f"WHEN '{status}' THEN {rank}" for rank, status in enumerate(_STATUSES))
    + " END"
)
_OUTCOME_STATUSES = ", ".join(f"'{status}'" for status in _STATUSES)

_ELIGIBLE_RUNS = """eligible_runs AS (
    SELECT run_id, utc_timestamp(started_at) AS run_start
    FROM runs
    WHERE state <> 'running'
      AND (:environment IS NULL OR environment = :environment)
      AND (
           (started_at >= :date_start AND started_at < :date_end)
        OR (started_at >= :basic_start AND started_at < :basic_end)
        OR (started_at >= :week_start AND started_at < :week_end)
        OR (started_at >= :basic_week_start AND started_at < :basic_week_end)
      )
      AND utc_timestamp(started_at) >= :start
      AND utc_timestamp(started_at) < :end
)"""

_QUERY = """
WITH {eligible_runs}, variant_runs AS (
    SELECT {category} AS category, {value} AS value,
           result.run_id, result.case_id, result.case_title,
           run.run_start,
           {outcome} AS outcome
    FROM eligible_runs AS run
    JOIN results AS result USING (run_id)
    {dimension_join}
    WHERE result.status IN ({outcome_statuses})
), case_runs AS (
    SELECT category, value, run_id, run_start, case_id,
           MIN(case_title) AS case_title, MAX(outcome) AS outcome
    FROM variant_runs
    GROUP BY category, value, run_id, run_start, case_id
), ranked_runs AS (
    SELECT *,
           DENSE_RANK() OVER (
               PARTITION BY category, value ORDER BY run_start DESC, run_id DESC
           ) AS slice_run_rank,
           ROW_NUMBER() OVER (
               PARTITION BY category, value, case_id ORDER BY run_start DESC, run_id DESC
           ) AS case_run_rank
    FROM case_runs
), case_totals AS (
    SELECT *,
           SUM(slice_run_rank <= :limit AND outcome = 1) OVER per_case AS passed,
           SUM(slice_run_rank <= :limit AND outcome > 0) OVER per_case AS attempted
    FROM ranked_runs
    WINDOW per_case AS (PARTITION BY category, value, case_id)
)
SELECT category, value, case_id, case_title, outcome, run_start, slice_run_rank, passed, attempted,
       has_runs
FROM (SELECT EXISTS (SELECT 1 FROM eligible_runs) AS has_runs)
LEFT JOIN case_totals ON case_run_rank = 1
ORDER BY category, value, case_id
"""

_PASSED = _STATUSES.index("passed")
_FAILED = _STATUSES.index("failed")
# A case's outcome in a run is its worst variant's; only a pass or a failure tells it flipped.
_FLAKY_QUERY = """
WITH {eligible_runs}, case_runs AS (
    SELECT result.case_id, MIN(result.case_title) AS case_title, run.run_id, run.run_start,
           MAX({outcome}) AS outcome
    FROM eligible_runs AS run
    JOIN results AS result USING (run_id)
    WHERE result.status IN ({outcome_statuses})
    GROUP BY result.case_id, run.run_id, run.run_start
), ranked AS (
    SELECT *, ROW_NUMBER() OVER (
        PARTITION BY case_id ORDER BY run_start DESC, run_id DESC
    ) AS case_run_rank
    FROM case_runs
    WHERE outcome = :passed OR outcome >= :failed
)
SELECT case_id, case_title, outcome
FROM ranked
WHERE case_run_rank <= :limit
ORDER BY case_id, run_start, run_id
"""
# Pass, fail, pass (or the reverse) is the least that is not a plain break or a plain fix.
FLAKY_MIN_FLIPS = 2


@dataclass(frozen=True)
class InsightRange:
    start: datetime
    end: datetime

    @classmethod
    def from_dates(cls, start: date, end: date, *, tz: tzinfo | None = None) -> InsightRange:
        """Include both calendar dates, using each midnight's own UTC offset."""
        if start > end:
            raise ValueError("From date must be on or before To date")
        first = datetime.combine(start, time.min, tzinfo=tz)
        after_last = datetime.combine(end + timedelta(days=1), time.min, tzinfo=tz)
        return cls(first.astimezone(UTC), after_last.astimezone(UTC))

    @classmethod
    def last_days(cls, today: date, days: int, *, tz: tzinfo | None = None) -> InsightRange:
        return cls.from_dates(today - timedelta(days=days - 1), today, tz=tz)


@dataclass(frozen=True)
class InsightCase:
    case_id: str
    title: str
    latest_status: str
    in_latest_run: bool
    passed: int
    attempted: int


@dataclass(frozen=True)
class InsightSlice:
    category: str
    value: str
    name: str
    latest_status: str
    latest_at: datetime
    cases: tuple[InsightCase, ...]
    passed: int
    attempted: int


@dataclass(frozen=True)
class FlakyCase:
    case_id: str
    title: str
    flips: int
    passed: int
    attempted: int
    latest_status: str


@dataclass(frozen=True)
class InsightsSnapshot:
    slices: tuple[InsightSlice, ...]
    has_runs: bool


def read_environments(db_path: Path) -> list[str]:
    if not db_path.exists():
        return []
    with closing(connect_readonly(db_path)) as conn:
        return [
            str(row["environment"])
            for row in conn.execute("SELECT DISTINCT environment FROM runs ORDER BY environment")
        ]


def _date_bounds(period: InsightRange) -> dict[str, str]:
    # Indexed date prefixes narrow the candidates even when imported timestamps use
    # basic or week dates. The exact comparison handles times and fractional precision.
    first = datetime.fromisoformat(format_utc_timestamp(period.start))
    end = datetime.fromisoformat(format_utc_timestamp(period.end))
    start_day = first.date()
    end_day = end.date() + timedelta(days=end.time() != time.min)
    start_week = start_day.isocalendar()
    end_week = (end_day + timedelta(days=-end_day.weekday() % 7)).isocalendar()
    return {
        "date_start": start_day.isoformat(),
        "date_end": end_day.isoformat(),
        "basic_start": start_day.isoformat().replace("-", ""),
        "basic_end": end_day.isoformat().replace("-", ""),
        "week_start": f"{start_week.year:04d}-W{start_week.week:02d}",
        "week_end": f"{end_week.year:04d}-W{end_week.week:02d}",
        "basic_week_start": f"{start_week.year:04d}W{start_week.week:02d}",
        "basic_week_end": f"{end_week.year:04d}W{end_week.week:02d}",
    }


def _catalogue_titles(conn: sqlite3.Connection) -> dict[tuple[str, str], str]:
    titles: dict[tuple[str, str], str] = {}
    # The Cases tree takes the first current case's title in file order.
    rows = conn.execute(
        "SELECT area, workflow, area_title, workflow_title "
        "FROM cases WHERE removed = 0 ORDER BY file, line, rowid"
    )
    for area, workflow, area_title, workflow_title in rows:
        titles.setdefault(("", area), area_title or area)
        titles.setdefault((area, workflow), workflow_title or workflow)
    return titles


def _slice_name(
    kind: SliceKind, category: str, value: str, titles: dict[tuple[str, str], str]
) -> str:
    if kind == "workflow":
        return f"{titles.get(('', category), category)} / {titles.get((category, value), value)}"
    if kind == "area":
        return titles.get(("", value), value)
    if kind == "reference":
        return f"{category}: {value}"
    return value


def _check_limit(limit: int) -> None:
    if not 1 <= limit <= MAX_RUN_LIMIT:
        raise ValueError("Run limit must be a positive whole number")


def _period_filters(
    period: InsightRange, environment: str | None, limit: int
) -> dict[str, str | int | None]:
    return {
        **_date_bounds(period),
        "start": format_utc_timestamp(period.start),
        "end": format_utc_timestamp(period.end),
        "environment": environment,
        "limit": limit,
    }


def read_flaky_cases(
    db_path: Path,
    period: InsightRange,
    *,
    environment: str | None = None,
    limit: int = DEFAULT_RUN_LIMIT,
) -> tuple[FlakyCase, ...]:
    """Cases whose result flipped between passed and failed at least `FLAKY_MIN_FLIPS` times in
    their last `limit` runs that passed or failed, most flips first."""
    _check_limit(limit)
    if not db_path.exists():
        return ()
    sql = _FLAKY_QUERY.format(
        eligible_runs=_ELIGIBLE_RUNS, outcome=_OUTCOME, outcome_statuses=_OUTCOME_STATUSES
    )
    params = {**_period_filters(period, environment, limit), "passed": _PASSED, "failed": _FAILED}
    found: list[FlakyCase] = []
    with closing(connect_readonly(db_path)) as conn:
        register_utc_timestamp(conn)
        for case_id, group in groupby(conn.execute(sql, params), key=lambda row: row[0]):
            rows = list(group)
            passes = [row["outcome"] == _PASSED for row in rows]
            flips = sum(1 for before, after in pairwise(passes) if before != after)
            if flips >= FLAKY_MIN_FLIPS:
                found.append(
                    FlakyCase(
                        case_id,
                        rows[-1]["case_title"],
                        flips,
                        sum(passes),
                        len(passes),
                        _STATUSES[rows[-1]["outcome"]],
                    )
                )
    return tuple(sorted(found, key=lambda case: (-case.flips, case.case_id)))


def read_insights(
    db_path: Path,
    kind: SliceKind,
    period: InsightRange,
    *,
    environment: str | None = None,
    limit: int = DEFAULT_RUN_LIMIT,
) -> InsightsSnapshot:
    """Read the slices and their drill-down cases from a single snapshot."""
    _check_limit(limit)
    if not db_path.exists():
        return InsightsSnapshot((), has_runs=False)
    category, value, table = _DIMENSION_COLUMNS[kind]
    dimension_join = (
        f"JOIN {table} AS dimension USING (run_id, case_id, variant_id)" if table else ""
    )
    sql = _QUERY.format(
        eligible_runs=_ELIGIBLE_RUNS,
        category=category,
        value=value,
        dimension_join=dimension_join,
        outcome=_OUTCOME,
        outcome_statuses=_OUTCOME_STATUSES,
    )
    filters = _period_filters(period, environment, limit)
    slices: list[InsightSlice] = []
    with closing(connect_readonly(db_path)) as conn:
        register_utc_timestamp(conn)
        rows = conn.execute(sql, filters)
        titles = _catalogue_titles(conn) if kind in {"area", "workflow"} else {}
        for (category, value), group in groupby(rows, key=lambda row: (row[0], row[1])):
            if category is None:
                return InsightsSnapshot((), has_runs=bool(next(group)["has_runs"]))
            group_rows = list(group)
            latest_rows = [row for row in group_rows if row["slice_run_rank"] == 1]
            cases = tuple(
                InsightCase(
                    row["case_id"],
                    row["case_title"],
                    _STATUSES[row["outcome"]],
                    row["slice_run_rank"] == 1,
                    row["passed"],
                    row["attempted"],
                )
                for row in group_rows
            )
            slices.append(
                InsightSlice(
                    category,
                    value,
                    _slice_name(kind, category, value, titles),
                    _STATUSES[max(row["outcome"] for row in latest_rows)],
                    datetime.fromisoformat(latest_rows[0]["run_start"]),
                    cases,
                    sum(case.passed for case in cases),
                    sum(case.attempted for case in cases),
                )
            )
    return InsightsSnapshot(tuple(slices), has_runs=bool(slices))
