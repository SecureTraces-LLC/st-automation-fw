"""Workflow-based UI and API test automation framework."""

from __future__ import annotations

from importlib.metadata import version

from sta_fw.apps import App, AppConfigError
from sta_fw.secrets import MissingSecretError, Secret, secret
from sta_fw.steps import step
from sta_fw.waiting import EventuallyTimeoutError, eventually

__version__: str = version("st-automation-fw")

__all__ = [
    "App",
    "AppConfigError",
    "EventuallyTimeoutError",
    "MissingSecretError",
    "Secret",
    "__version__",
    "eventually",
    "secret",
    "step",
]
