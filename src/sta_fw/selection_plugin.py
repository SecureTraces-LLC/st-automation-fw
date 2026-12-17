"""Pytest wiring for --selection: option registration and applying a selection file."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

import pytest

from sta_fw.config import Project
from sta_fw.markers import CatalogueEntry
from sta_fw.selection import SelectionError, apply_selection, read_selection


def refuse_space_selection(args: Sequence[str]) -> None:
    for arg in args:
        if arg == "--":
            break
        if arg == "--selection":
            raise pytest.UsageError("Write the selection option as --selection=FILE")


def add_selection_options(parser: pytest.Parser) -> None:
    group = parser.getgroup("sta-fw", "st-automation-fw options")
    group.addoption(
        "--selection",
        action="store",
        default=None,
        metavar="PATH",
        help="Run only the (case_id, variant_id) pairs listed in the JSON file at PATH",
    )


def configure_selection(config: pytest.Config, project: Project | None) -> None:
    raw_path: object = config.getoption("--selection", default=None)
    if raw_path is None:
        return
    if project is None:
        raise pytest.UsageError("--selection needs a project folder with automation.yaml")
    if not isinstance(raw_path, str):
        raise pytest.UsageError("Invalid --selection option")


def check_selection_collection_errors(config: pytest.Config) -> None:
    if config.getoption("--selection", default=None) is not None:
        raise pytest.UsageError("the selection cannot be applied: collection had errors")


def apply_selection_option(
    config: pytest.Config,
    items: list[pytest.Item],
    entries: Sequence[CatalogueEntry],
) -> None:
    raw_path: object = config.getoption("--selection", default=None)
    if raw_path is None:
        return
    if not isinstance(raw_path, str):
        raise pytest.UsageError("Invalid --selection option")
    try:
        pairs = read_selection(Path(raw_path))
        deselected = apply_selection(items, entries, pairs)
    except SelectionError as exc:
        raise pytest.UsageError(str(exc)) from None
    if deselected:
        config.hook.pytest_deselected(items=deselected)
