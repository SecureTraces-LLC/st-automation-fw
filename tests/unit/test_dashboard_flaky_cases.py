from __future__ import annotations

from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

import pytest

from sta_fw.dashboard.insights_store import FlakyCase, InsightRange, read_flaky_cases
from sta_fw.database import connect_database, database_path, ensure_database

_DAY = InsightRange(datetime(2026, 12, 16, tzinfo=UTC), datetime(2026, 12, 17, tzinfo=UTC))


def _history(tmp_path: Path, outcomes: dict[str, list[str]], *, environment: str = "qa") -> Path:
    """One run per hour; `outcomes` maps a case id to its result in each run, oldest first."""
    path = database_path(tmp_path)
    ensure_database(path)
    runs = max(len(statuses) for statuses in outcomes.values())
    with closing(connect_database(path)) as conn:
        conn.executemany(
            "INSERT INTO runs (run_id, started_at, finished_at, state, environment, source, "
            "machine, user_name, parallel_limit, browser, framework_version) "
            "VALUES (?, ?, ?, 'failed', ?, 'own', 'host', 'tester', 1, 'chromium', '0')",
            [
                (f"run{hour:02d}", f"2026-12-16T{hour:02d}:00:00Z", None, environment)
                for hour in range(runs)
            ],
        )
        conn.executemany(
            "INSERT INTO results (run_id, case_id, variant_id, status, area, workflow, "
            "case_title, scenario, area_title, workflow_title, scenario_title) "
            "VALUES (?, ?, '', ?, 'sales', 'orders', ?, 'checkout', 'A', 'W', 'S')",
            [
                (f"run{hour:02d}", case_id, status, f"Title {case_id}")
                for case_id, statuses in outcomes.items()
                for hour, status in enumerate(statuses)
            ],
        )
        conn.commit()
    return path


def test_a_case_that_passes_fails_and_passes_again_is_flaky(tmp_path: Path) -> None:
    path = _history(
        tmp_path,
        {
            "FLIP-1": ["passed", "failed", "passed", "error"],
            "BROKE-1": ["passed", "passed", "failed", "failed"],
            "STEADY-1": ["passed", "passed", "passed", "passed"],
        },
    )

    assert read_flaky_cases(path, _DAY) == (
        FlakyCase("FLIP-1", "Title FLIP-1", flips=3, passed=2, attempted=4, latest_status="error"),
    )


def test_skipped_and_stopped_results_neither_count_nor_break_a_flip(tmp_path: Path) -> None:
    path = _history(tmp_path, {"FLIP-2": ["passed", "skipped", "failed", "stopped", "passed"]})

    (case,) = read_flaky_cases(path, _DAY)

    assert (case.flips, case.attempted) == (2, 3)


def test_only_the_last_runs_up_to_the_limit_count(tmp_path: Path) -> None:
    # The flips are all older than the last three runs.
    path = _history(
        tmp_path, {"OLD-1": ["passed", "failed", "passed", "failed", "failed", "failed"]}
    )

    assert read_flaky_cases(path, _DAY, limit=3) == ()
    assert len(read_flaky_cases(path, _DAY, limit=6)) == 1


def test_the_environment_filter_applies(tmp_path: Path) -> None:
    path = _history(tmp_path, {"FLIP-3": ["passed", "failed", "passed"]}, environment="prod")

    assert read_flaky_cases(path, _DAY, environment="qa") == ()
    assert len(read_flaky_cases(path, _DAY, environment="prod")) == 1


def test_most_flips_come_first_and_no_history_reads_as_none(tmp_path: Path) -> None:
    path = _history(
        tmp_path,
        {
            "A-1": ["passed", "failed", "passed"],
            "B-1": ["failed", "passed", "failed", "passed", "failed"],
        },
    )

    assert [case.case_id for case in read_flaky_cases(path, _DAY)] == ["B-1", "A-1"]
    assert read_flaky_cases(tmp_path / "missing.sqlite3", _DAY) == ()


def test_a_limit_outside_the_range_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="positive whole number"):
        read_flaky_cases(tmp_path / "missing.sqlite3", _DAY, limit=0)
