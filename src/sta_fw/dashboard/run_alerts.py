"""Telling the tester that a run this dashboard started failed: a notice on every page and a
desktop notification, so a failure is seen without watching the Run page."""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass

from nicegui import run, ui

from sta_fw.dashboard.widgets import cases_text
from sta_fw.desktop import notify
from sta_fw.run_progress import RunSnapshot

_LOG = logging.getLogger(__name__)
_POLL_INTERVAL_S = 2.0
# A stopped or interrupted run ended because someone chose to end it, so it needs no alert.
_ALERT_WORDS = {"failed": "failed", "error": "ended with an error"}
_NOT_PASSED = frozenset({"failed", "error"})

type Notifier = Callable[[str, str], object]


@dataclass(frozen=True)
class RunAlert:
    run_id: str
    title: str
    text: str


def alert_for(snapshot: RunSnapshot) -> RunAlert | None:
    """The alert for an ended run, or None when the run needs none."""
    words = _ALERT_WORDS.get(snapshot.state)
    if words is None:
        return None
    not_passed = sum(1 for case in snapshot.cases if case.status in _NOT_PASSED)
    text = f"Run {snapshot.run_id} {words}."
    if not_passed:
        text += f" {not_passed} of {cases_text(len(snapshot.cases))} did not pass."
    return RunAlert(snapshot.run_id, f"Run {words}", text)


class RunAlerts:
    """The failed runs not yet dismissed; shared by every open page of this dashboard."""

    def __init__(self, notifier: Notifier = notify) -> None:
        self.notifier = notifier
        self._alerts: dict[str, RunAlert] = {}
        self._lock = threading.Lock()

    def raise_alert(self, alert: RunAlert) -> None:
        with self._lock:
            if alert.run_id in self._alerts:
                return
            self._alerts[alert.run_id] = alert
        try:
            self.notifier(alert.title, alert.text)
        except Exception as exc:
            # The notice on the page still tells the tester.
            _LOG.warning("Showing a desktop notification failed: %s", type(exc).__name__)

    def current(self) -> tuple[RunAlert, ...]:
        with self._lock:
            return tuple(self._alerts.values())

    def dismiss(self, run_id: str) -> None:
        with self._lock:
            self._alerts.pop(run_id, None)


ALERTS = RunAlerts()


def alert_if_failed(snapshot: RunSnapshot | None) -> None:
    if snapshot is None:
        return
    alert = alert_for(snapshot)
    if alert is not None:
        ALERTS.raise_alert(alert)


class RunAlertNotice:
    def __init__(self) -> None:
        self.shown: tuple[RunAlert, ...] = ()

    def build(self) -> None:
        self.box = ui.element("section").classes("sta-alert")
        self.box.set_visibility(False)
        ui.timer(_POLL_INTERVAL_S, self.refresh, immediate=True)

    async def refresh(self) -> None:
        alerts = await run.io_bound(ALERTS.current)
        if self.box.is_deleted or alerts == self.shown:
            return
        self.shown = alerts
        self.render()

    def render(self) -> None:
        self.box.clear()
        self.box.set_visibility(bool(self.shown))
        with self.box:
            for alert in self.shown:
                with ui.row().classes("items-center gap-3"):
                    ui.label(alert.text).props('role="alert"').classes("font-semibold")
                    ui.link("View run", f"/run/{alert.run_id}").classes("sta-link").on(
                        "click", lambda _, run_id=alert.run_id: self.dismiss(run_id)
                    )
                    button = ui.button(
                        "Dismiss", on_click=lambda _, run_id=alert.run_id: self.dismiss(run_id)
                    ).props("outline dense")
                    button.props["aria-label"] = f"Dismiss the notice about run {alert.run_id}"

    def dismiss(self, run_id: str) -> None:
        ALERTS.dismiss(run_id)
        self.shown = tuple(alert for alert in self.shown if alert.run_id != run_id)
        self.render()


def render_run_alerts() -> None:
    RunAlertNotice().build()
