"""Hooks the framework's own modules call so the run recorder sees steps as they happen."""

from __future__ import annotations

import pytest

from sta_fw.records import CaseRecord, StepRecord


@pytest.hookspec
def sta_fw_step_started(item: pytest.Item, step: StepRecord) -> None:
    """A step began; the Run page shows it live."""


@pytest.hookspec
def sta_fw_step_finished(item: pytest.Item, step: StepRecord) -> None:
    """A step ended with its status, error and screenshots."""


@pytest.hookspec
def sta_fw_case_finished(item: pytest.Item, record: CaseRecord) -> None:
    """Every phase of a case variant has run; its record is complete."""
