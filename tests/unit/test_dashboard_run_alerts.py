from __future__ import annotations

from datetime import UTC, datetime

import pytest

from sta_fw.dashboard.run_alerts import RunAlert, RunAlerts, alert_for
from sta_fw.run_progress import CaseProgress, RunSnapshot


def _snapshot(state: str, *statuses: str) -> RunSnapshot:
    return RunSnapshot(
        run_id="20261228T100000Z_HOST_abc123",
        state=state,
        reason=None,
        publish_state="done",
        publish_reason=None,
        backup_note=None,
        environment="qa",
        selection="cases",
        started_at=datetime(2026, 12, 28, 10, tzinfo=UTC),
        finished_at=datetime(2026, 12, 28, 10, 5, tzinfo=UTC),
        counts=(),
        cases=tuple(
            CaseProgress(f"C-{n}", "", f"Case {n}", status, None)
            for n, status in enumerate(statuses)
        ),
        serial_keys=(),
    )


def test_a_failed_run_names_how_many_cases_did_not_pass() -> None:
    alert = alert_for(_snapshot("failed", "passed", "failed", "error", "skipped"))

    assert alert == RunAlert(
        "20261228T100000Z_HOST_abc123",
        "Run failed",
        "Run 20261228T100000Z_HOST_abc123 failed. 2 of 4 cases did not pass.",
    )


def test_a_run_ended_with_an_error_and_no_failed_case_says_only_that() -> None:
    alert = alert_for(_snapshot("error", "passed"))

    assert alert is not None
    assert alert.text == "Run 20261228T100000Z_HOST_abc123 ended with an error."


@pytest.mark.parametrize("state", ["passed", "stopped", "interrupted", "running"])
def test_runs_that_did_not_fail_raise_no_alert(state: str) -> None:
    assert alert_for(_snapshot(state, "failed")) is None


def test_an_alert_notifies_once_and_stays_until_dismissed() -> None:
    shown: list[tuple[str, str]] = []
    alerts = RunAlerts(notifier=lambda title, text: shown.append((title, text)))
    alert = RunAlert("run-1", "Run failed", "Run run-1 failed.")

    alerts.raise_alert(alert)
    alerts.raise_alert(alert)

    assert shown == [("Run failed", "Run run-1 failed.")]
    assert alerts.current() == (alert,)
    alerts.dismiss("run-1")
    assert alerts.current() == ()


def test_a_notifier_that_breaks_still_leaves_the_notice() -> None:
    def broken(_title: str, _text: str) -> None:
        raise RuntimeError("no notifier")

    alerts = RunAlerts(notifier=broken)
    alert = RunAlert("run-2", "Run failed", "Run run-2 failed.")

    alerts.raise_alert(alert)

    assert alerts.current() == (alert,)
