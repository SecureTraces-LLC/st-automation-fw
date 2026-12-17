"""Pytest wiring for eventually(): project defaults, restored when pytest unconfigures."""

from __future__ import annotations

import pytest

from sta_fw.config import Project
from sta_fw.waiting import get_defaults, set_defaults

_PLUGIN_NAME = "sta_fw_waiting"


class _WaitingPlugin:
    def __init__(self, previous: tuple[float, float]) -> None:
        self._previous = previous

    def pytest_unconfigure(self) -> None:
        set_defaults(*self._previous)


def configure_waiting(config: pytest.Config, project: Project) -> None:
    if config.pluginmanager.has_plugin(_PLUGIN_NAME):
        return
    previous = get_defaults()
    try:
        set_defaults(
            project.settings.eventually_within.total_seconds(),
            project.settings.eventually_every.total_seconds(),
        )
    except ValueError as exc:
        raise pytest.UsageError(f"automation.yaml: {exc}") from None
    config.pluginmanager.register(_WaitingPlugin(previous), name=_PLUGIN_NAME)
