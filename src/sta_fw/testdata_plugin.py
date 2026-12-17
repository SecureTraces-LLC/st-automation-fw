"""Pytest wiring for test data: the --seed option, the data and fake fixtures, the seed report."""

from __future__ import annotations

from collections.abc import Callable, Generator
from typing import Any

import pytest
from faker import Faker

from sta_fw.config import Project
from sta_fw.testdata import generate_seed, make_data_loader, make_faker, parse_seed

_PLUGIN_NAME = "sta_fw_testdata"

SEED_KEY: pytest.StashKey[int] = pytest.StashKey()
ITEM_SEED_KEY: pytest.StashKey[int] = pytest.StashKey()


def attach_seed_section(item: pytest.Item, report: pytest.TestReport) -> None:
    if not report.failed:
        return
    seed = item.stash.get(ITEM_SEED_KEY, None)
    if seed is None:
        return
    report.sections.append(("sta-fw", f"fake seed: {seed} (replay with --seed {seed})"))


class _TestDataPlugin:
    def __init__(self, project: Project | None, env_name: str | None) -> None:
        self.project = project
        self.env_name = env_name

    @pytest.hookimpl(wrapper=True)
    def pytest_runtest_makereport(
        self, item: pytest.Item
    ) -> Generator[None, pytest.TestReport, pytest.TestReport]:
        report = yield
        attach_seed_section(item, report)
        return report

    @pytest.fixture
    def data(self) -> Callable[[str], dict[Any, Any] | list[Any]]:
        return make_data_loader(self.project, self.env_name)

    @pytest.fixture
    def fake(self, request: pytest.FixtureRequest) -> Faker:
        configured_seed = request.config.stash.get(SEED_KEY, None)
        seed = generate_seed() if configured_seed is None else configured_seed
        request.node.stash[ITEM_SEED_KEY] = seed
        request.node.user_properties.append(("seed", seed))
        return make_faker(seed)


def add_testdata_options(parser: pytest.Parser) -> None:
    group = parser.getgroup("sta-fw", "st-automation-fw options")
    group.addoption(
        "--seed",
        action="store",
        default=None,
        metavar="N",
        help="Seed for the fake fixture (integer from 0 to 4294967295)",
    )


def configure_testdata(
    config: pytest.Config, project: Project | None, env_name: str | None
) -> None:
    raw_seed = config.getoption("--seed")
    if raw_seed is not None:
        try:
            config.stash[SEED_KEY] = parse_seed(raw_seed)
        except ValueError as exc:
            raise pytest.UsageError(str(exc)) from None
    if not config.pluginmanager.has_plugin(_PLUGIN_NAME):
        config.pluginmanager.register(_TestDataPlugin(project, env_name), name=_PLUGIN_NAME)
