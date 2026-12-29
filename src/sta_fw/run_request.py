"""A run request and what is built from it before pytest starts: checks, environment, command."""

from __future__ import annotations

import os
import sys
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from sta_fw.browser_modes import mode_parallel_limit, mode_shows_browser, runs_one_shown_case
from sta_fw.config import (
    READ_ONLY_TAG,
    BrowserMode,
    ConfigError,
    Project,
    ProjectSettings,
    production_refusals,
)
from sta_fw.desktop import NO_DISPLAY_NOTE, can_show_browser
from sta_fw.markers import CatalogueEntry
from sta_fw.masking import short_secrets_problem
from sta_fw.secrets import secret_values
from sta_fw.selection import SelectionError, Suite, apply_selection

# pytest reads these from the environment, so a "-k smoke" or "-n auto" left in the user's shell
# would change what a run runs.
_AMBIENT_PYTEST_VARIABLES = frozenset({"PYTEST_ADDOPTS", "PYTEST_PLUGINS"})


@dataclass(frozen=True)
class RunRequest:
    project_root: Path
    environment: str
    selection: tuple[tuple[str, str], ...]
    label: str
    parallel_limit: int | None = None
    browser: str = "chromium"
    suite: Suite | None = None
    # None follows the project's show_browser setting.
    show_browser: bool | None = None
    # None follows the suite's browser_mode, else the project's.
    browser_mode: BrowserMode | None = None


class RunStartError(Exception):
    """A run could not start; the message is safe to show and names no absolute path or secret.

    `holder` is the id the run lock names when another run is in progress, as read, unchecked.
    """

    def __init__(self, message: str, *, holder: str | None = None) -> None:
        super().__init__(message)
        self.holder = holder


class CaseFacts(Protocol):
    @property
    def case_id(self) -> str: ...

    @property
    def tags(self) -> Collection[str]: ...

    @property
    def apps(self) -> Collection[str]: ...


def blocking_problems(
    project: Project,
    env_name: str,
    cases: Sequence[CaseFacts],
    environ: Mapping[str, str] = os.environ,
) -> list[str]:
    """What blocks a run of `cases` on `env_name`: missing secret names of the environment or
    values too short to mask, a used app with no address, and on production every case not tagged
    read_only."""
    environment = project.environments[env_name]
    problems: list[str] = []
    declared = environment.declared_secrets
    if declared:
        try:
            values = secret_values(declared, project.root, environ=environ)
        except ConfigError as exc:
            problems.append(str(exc))
        else:
            if missing := [name for name in declared if name not in values]:
                problems.append(f"Missing secrets for {env_name}: {', '.join(missing)}")
            if (short := short_secrets_problem(env_name, values)) is not None:
                problems.append(short)
    no_address = sorted(
        {
            app
            for case in cases
            for app in case.apps
            if (config := environment.apps.get(app)) is None
            or (config.ui_url is None and config.api_url is None)
        }
    )
    if no_address:
        problems.append(
            f"Apps with neither ui_url nor api_url in {env_name}: {', '.join(no_address)}"
        )
    refused = production_refusals(
        environment, ((case.case_id, READ_ONLY_TAG in case.tags) for case in cases)
    )
    if refused:
        problems.append(
            f"{env_name} is a production environment; cases not tagged read_only: "
            + ", ".join(refused)
        )
    return problems


def child_run_environment(
    project: Project,
    env_name: str,
    environ: Mapping[str, str] = os.environ,
    *,
    platform: str = sys.platform,
) -> dict[str, str]:
    """`environ` for a run on `env_name`, without the secret names only other environments use."""
    own = set(project.environments[env_name].declared_secrets)
    foreign = {
        name
        for other_name, other in project.environments.items()
        if other_name != env_name
        for name in other.declared_secrets
    } - own
    dropped = foreign | _AMBIENT_PYTEST_VARIABLES
    # Windows environment variable names ignore case; declared names are upper case.
    fold_case = platform == "win32"
    env = {
        key: value
        for key, value in environ.items()
        if (key.upper() if fold_case else key) not in dropped
    }
    env["PYTHONUTF8"] = "1"
    # Nothing a run writes may land in the project: no __pycache__ beside its modules, also from
    # xdist workers, which do not inherit the -B flag.
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def caller_environment(
    environ: Mapping[str, str], *, platform: str = sys.platform
) -> dict[str, str]:
    """`environ` as the run reads it: on Windows, where variable names ignore case, with names in
    upper case, the case declared secret names use, so a value the child would see is masked."""
    if platform != "win32":
        return dict(environ)
    return {key.upper(): value for key, value in environ.items()}


def effective_browser_mode(request: RunRequest, project: Project) -> BrowserMode:
    if request.browser_mode is not None:
        return request.browser_mode
    if request.suite is not None and request.suite.browser_mode is not None:
        return request.suite.browser_mode
    return project.settings.browser_mode


def pytest_command(
    python: str | Path,
    *,
    environment: str,
    run_id: str,
    selection_file: Path,
    browser: str,
    parallel_limit: int,
    boundary: Sequence[str],
    show_browser: bool = False,
    browser_mode: BrowserMode = "clean",
) -> list[str]:
    """The run's pytest command; `boundary` comes from `project_boundary_args`."""
    headed = mode_shows_browser(browser_mode, show_browser)
    cmd = [
        str(python),
        "-m",
        "pytest",
        "--env",
        environment,
        "--run-id",
        run_id,
        f"--selection={selection_file}",
        "--browser",
        browser,
        "--browser-mode",
        browser_mode,
        *(["--headed"] if headed else []),
        "-p",
        "no:cacheprovider",
        *boundary,
        # Also at a limit of 1: a case that ends its worker (the time limit's last resort) then
        # costs that worker only, and xdist's replacement carries on with the run.
        "-n",
        str(mode_parallel_limit(browser_mode, parallel_limit)),
        "--dist",
        "loadgroup",
    ]
    return cmd


def match_selection(
    catalogue: Sequence[CatalogueEntry], selection: Sequence[tuple[str, str]]
) -> list[CatalogueEntry]:
    """The catalogue entries the selection names, matched by the same rule the plugin applies."""
    entries = list(catalogue)
    try:
        apply_selection(entries, catalogue, selection)
    except SelectionError as exc:
        raise RunStartError(f"The selection does not match the cases on disk: {exc}") from None
    return entries


def parallel_limit_bounds() -> tuple[int, int]:
    low, high = 1, sys.maxsize
    for constraint in ProjectSettings.model_fields["parallel_limit"].metadata:
        low = int(getattr(constraint, "ge", low))
        high = int(getattr(constraint, "le", high))
    return low, high


def _checked_parallel_limit(request: RunRequest, project: Project) -> int:
    limit = request.parallel_limit
    if limit is None:
        limit = project.settings.parallel_limit
    else:
        low, high = parallel_limit_bounds()
        if isinstance(limit, bool) or not isinstance(limit, int) or not low <= limit <= high:
            raise RunStartError(f"Parallel limit must be between {low} and {high}")
    return mode_parallel_limit(effective_browser_mode(request, project), limit)


def shown_browser(
    request: RunRequest,
    project: Project,
    environ: Mapping[str, str] = os.environ,
    *,
    platform: str = sys.platform,
) -> tuple[bool, str | None]:
    """Whether the run shows its browser, and why not when it was asked to but cannot."""
    if runs_one_shown_case(effective_browser_mode(request, project)):
        return True, None
    wanted = project.settings.show_browser if request.show_browser is None else request.show_browser
    if wanted and not can_show_browser(environ, platform=platform):
        return False, NO_DISPLAY_NOTE
    return wanted, None
