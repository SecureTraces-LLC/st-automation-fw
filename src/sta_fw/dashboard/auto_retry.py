"""Run a finished run's failed cases once more, to tell a flaky case from a real failure.

The retry is an ordinary run of only the failed cases, started right after the first one ends, so
it records steps, screenshots and traces of its own instead of overwriting the first attempt's.
"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from threading import Lock

from sta_fw.dashboard.catalogue_store import load_cases_snapshot
from sta_fw.dashboard.history_store import select_failed
from sta_fw.database import check_database_files, connect_readonly
from sta_fw.handover import person_outcome
from sta_fw.runner import RunRequest

RETRY_LABEL_PREFIX = "Automatic retry of failed cases from run "


def retry_label(run_id: str) -> str:
    return f"{RETRY_LABEL_PREFIX}{run_id}"


def is_retry_label(label: str) -> bool:
    return label.startswith(RETRY_LABEL_PREFIX)


def _run_state(db_path: Path, run_id: str) -> str | None:
    if not check_database_files(db_path):
        return None
    with closing(connect_readonly(db_path)) as conn:
        row = conn.execute("SELECT state FROM runs WHERE run_id = ?", (run_id,)).fetchone()
    return None if row is None else str(row["state"])


def plan_retry(request: RunRequest, run_id: str, db_path: Path) -> RunRequest | None:
    """The retry run for a run that ended with failed cases, or None when none is due.

    Only a run that ended as `failed` is retried: a stopped or interrupted run ended because a
    person or the computer ended it, and a retry is never retried again.
    """
    if is_retry_label(request.label) or _run_state(db_path, run_id) != "failed":
        return None
    catalogue = load_cases_snapshot(request.project_root)
    if catalogue.error is not None or catalogue.project is None:
        return None
    selection = select_failed(db_path, run_id, {case.pair for case in catalogue.cases})
    waiting = _needed_a_person(db_path, run_id)
    pairs = tuple(pair for pair in selection.pairs if pair not in waiting)
    if not pairs:
        return None
    return replace(request, selection=pairs, label=retry_label(run_id))


def _needed_a_person(db_path: Path, run_id: str) -> frozenset[tuple[str, str]]:
    # A person already dealt with these: running them again asks them again or waits again.
    with closing(connect_readonly(db_path)) as conn:
        rows = conn.execute(
            "SELECT case_id, variant_id, failure_message FROM results WHERE run_id = ?"
            " AND status IN ('failed', 'error')",
            (run_id,),
        ).fetchall()
    return frozenset(
        (row["case_id"], row["variant_id"])
        for row in rows
        if person_outcome(row["failure_message"]) is not None
    )


def flaky_cases(db_path: Path, run_id: str) -> frozenset[tuple[str, str]]:
    """The cases of `run_id` that passed when its automatic retry ran them again."""
    if not check_database_files(db_path):
        return frozenset()
    try:
        with closing(connect_readonly(db_path)) as conn:
            rows = conn.execute(
                "SELECT r.case_id, r.variant_id FROM results AS r JOIN runs USING (run_id)"
                " WHERE runs.selection = ? AND r.status = 'passed'",
                (retry_label(run_id),),
            ).fetchall()
    except sqlite3.Error:
        return frozenset()
    return frozenset((row["case_id"], row["variant_id"]) for row in rows)


class RetryLinks:
    """Which run this dashboard started as the automatic retry of which, for the Run page."""

    def __init__(self) -> None:
        self._lock = Lock()
        self._retries: dict[str, str] = {}

    def add(self, run_id: str, retry_run_id: str) -> None:
        with self._lock:
            self._retries[run_id] = retry_run_id

    def get(self, run_id: str) -> str | None:
        with self._lock:
            return self._retries.get(run_id)


RETRIES = RetryLinks()
