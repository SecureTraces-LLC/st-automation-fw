"""What a case records while it runs, and the result and run status names the history stores."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal, get_args

import pytest

type StepStatus = Literal["running", "passed", "failed", "error", "skipped"]
type FailurePhase = Literal["setup", "case", "teardown"]
# How a case that ran ended; a stored result can also be "stopped" or "not run".
type CaseStatus = Literal["passed", "failed", "error", "skipped"]
type ResultStatus = Literal["passed", "failed", "error", "skipped", "stopped", "not run"]
type RunState = Literal["running", "passed", "failed", "stopped", "interrupted", "error"]
type FinalRunState = Literal["passed", "failed", "stopped", "interrupted", "error"]

RESULT_STATUSES: tuple[ResultStatus, ...] = get_args(ResultStatus.__value__)


@dataclass
class StepRecord:
    """One `step()` of a case. Text fields are masked before the record is handed to a hook."""

    order: int
    title: str
    start: datetime
    end: datetime | None = None
    status: StepStatus = "running"
    eventually_attempts: int | None = None
    error: str | None = None
    # Relative to the run's files folder.
    screenshots: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class FailureRecord:
    """A failure outside any step, or the failure that ended a step, by pytest phase."""

    phase: FailurePhase
    message: str


@dataclass
class CaseRecord:
    """Everything the run recorder needs about one case variant once its phases have run."""

    steps: list[StepRecord] = field(default_factory=list)
    failures: list[FailureRecord] = field(default_factory=list)
    # From pytest's final phase reports (after xfail handling): a setup or teardown failure is
    # "error", a failed case body "failed", a skip or expected failure "skipped".
    status: CaseStatus = "passed"
    # One per app page the case opened and kept, relative to the run's files folder.
    traces: list[str] = field(default_factory=list)


CASE_RECORD_KEY: pytest.StashKey[CaseRecord] = pytest.StashKey()


def case_record(item: pytest.Item) -> CaseRecord:
    record = item.stash.get(CASE_RECORD_KEY, None)
    if record is None:
        record = CaseRecord()
        item.stash[CASE_RECORD_KEY] = record
    return record
