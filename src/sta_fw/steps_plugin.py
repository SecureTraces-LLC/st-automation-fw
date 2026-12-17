"""Pytest wiring for step recording, phase failures and the case-finished hook."""

from __future__ import annotations

from collections.abc import Generator

import pytest

from sta_fw.apps import opened_pages
from sta_fw.config import Project
from sta_fw.records import case_record
from sta_fw.steps import bind_item, record_phase_report, reset_item

_PLUGIN_NAME = "sta_fw_steps"


class _StepsPlugin:
    def __init__(self, project: Project) -> None:
        self._screenshots_on_failure = project.settings.screenshots_on_failure

    @pytest.hookimpl(wrapper=True, tryfirst=True)
    def pytest_runtest_protocol(self, item: pytest.Item) -> Generator[None, object, object]:
        token = bind_item(
            item,
            pages=opened_pages,
            screenshots_enabled=self._screenshots_on_failure,
        )
        try:
            result = yield
        finally:
            reset_item(token)
        item.ihook.sta_fw_case_finished(item=item, record=case_record(item))
        return result

    # Outermost wrapper so we see the final report after pytest's own xfail handling.
    @pytest.hookimpl(wrapper=True, tryfirst=True)
    def pytest_runtest_makereport(
        self, item: pytest.Item
    ) -> Generator[None, pytest.TestReport, pytest.TestReport]:
        report = yield
        record_phase_report(item, report)
        return report


def configure_steps(config: pytest.Config, project: Project) -> None:
    if not config.pluginmanager.has_plugin(_PLUGIN_NAME):
        config.pluginmanager.register(_StepsPlugin(project), name=_PLUGIN_NAME)
