"""Pytest plugin entry point for st-automation-fw."""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

from sta_fw import __version__
from sta_fw.apps import BROWSER_NOTE_KEY, add_app_options, configure_apps, prepare_browser_mode
from sta_fw.browser_modes import BROWSER_MODES, SessionFolderError, prepare_session_root
from sta_fw.case_timeout import configure_case_timeout
from sta_fw.catalogue import write_catalogue
from sta_fw.config import READ_ONLY_TAG, ConfigError, Project, load_project, production_refusals
from sta_fw.files import PathOutsideBaseError
from sta_fw.folders import Folders, folder_problems, resolve_folders, work_folder_message
from sta_fw.markers import (
    CatalogueEntry,
    collect_and_sort_items,
    group_and_sort_surviving_items,
    register_markers,
    sort_items_by_stash,
)
from sta_fw.masking import MASKER_KEY, run_secrets, secret_variant_problem, short_secrets_problem
from sta_fw.recorder_plugin import add_recorder_options, configure_recorder
from sta_fw.runs import add_run_options, configure_run, current_machine
from sta_fw.saved_sign_ins import configure_saved_sign_ins
from sta_fw.secrets import declare_run_secrets, end_run_secrets
from sta_fw.selection_plugin import (
    add_selection_options,
    apply_selection_option,
    check_selection_collection_errors,
    configure_selection,
    refuse_space_selection,
)
from sta_fw.steps_plugin import configure_steps
from sta_fw.testdata_plugin import add_testdata_options, configure_testdata
from sta_fw.waiting_plugin import configure_waiting

PROJECT_KEY: pytest.StashKey[Project] = pytest.StashKey()
ENV_NAME_KEY: pytest.StashKey[str] = pytest.StashKey()
FOLDERS_KEY: pytest.StashKey[Folders] = pytest.StashKey()
CATALOGUE_KEY: pytest.StashKey[list[CatalogueEntry]] = pytest.StashKey()
_SECRET_VALUES_KEY: pytest.StashKey[dict[str, str]] = pytest.StashKey()
_SECRET_PREV_KEY: pytest.StashKey[dict[str, str | None]] = pytest.StashKey()


@pytest.hookimpl(tryfirst=True)
def pytest_load_initial_conftests(
    early_config: pytest.Config,
    parser: pytest.Parser,
    args: list[str],
) -> None:
    del parser
    refuse_space_selection(args)
    # Nothing a run writes may land in the project, and conftest and test modules are imported
    # next: no __pycache__ beside them, also when pytest is started directly.
    previous = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    early_config.add_cleanup(lambda: setattr(sys, "dont_write_bytecode", previous))


def pytest_addoption(parser: pytest.Parser) -> None:
    group = parser.getgroup("sta-fw", "st-automation-fw options")
    group.addoption(
        "--env",
        action="store",
        default=None,
        metavar="NAME",
        help="Pick the environment file from environments/<NAME>.yaml (default: project default)",
    )
    group.addoption(
        "--browser-mode",
        action="store",
        default=None,
        choices=BROWSER_MODES,
        help="Which browser the cases use (default: browser_mode in automation.yaml)",
    )
    group.addoption(
        "--sta-fw-catalogue",
        action="store",
        default=None,
        metavar="PATH",
        help="Internal option passed by the dashboard to write the collected catalogue as JSON",
    )
    add_selection_options(parser)
    add_testdata_options(parser)
    add_app_options(parser)
    add_run_options(parser)
    add_recorder_options(parser)


def _load_project(config: pytest.Config) -> tuple[Project, str] | None:
    root = config.rootpath
    automation_path = root / "automation.yaml"
    if not automation_path.exists() and not automation_path.is_symlink():
        return None
    try:
        project = load_project(root)
    except ConfigError as exc:
        raise pytest.UsageError(str(exc)) from None

    raw_env = config.getoption("--env")
    requested_env = raw_env if isinstance(raw_env, str) else None
    env_name = project.default_environment if requested_env is None else requested_env
    if env_name not in project.environments:
        available = ", ".join(project.environments)
        raise pytest.UsageError(
            f"Unknown environment {env_name!r}; available environments: {available}"
        )
    return project, env_name


def _validate_catalogue_destination(config: pytest.Config, project_root: Path) -> None:
    raw_path: object = config.getoption("--sta-fw-catalogue", default=None)
    if raw_path is None:
        return
    if not isinstance(raw_path, str) or not raw_path:
        raise pytest.UsageError("--sta-fw-catalogue requires a file path")
    target = Path(raw_path)
    try:
        resolved_root = project_root.resolve()
        resolved_target = target.resolve()
        resolved_parent = target.parent.resolve()
    except OSError, RuntimeError:
        raise pytest.UsageError("--sta-fw-catalogue path cannot be resolved") from None
    if resolved_target.is_relative_to(resolved_root) or resolved_parent.is_relative_to(
        resolved_root
    ):
        raise pytest.UsageError("--sta-fw-catalogue path must not be inside the project folder")


def pytest_addhooks(pluginmanager: pytest.PytestPluginManager) -> None:
    from sta_fw import hookspecs

    pluginmanager.add_hookspecs(hookspecs)


def _configure_xdist_dist(config: pytest.Config) -> None:
    if getattr(config, "workerinput", None) is not None:
        # Workers parse the raw controller args, which omit --dist when -n defaulted to load.
        config.option.loadgroup = True
        return
    dist: object = config.getoption("dist", default="no")
    tx: object = config.getoption("tx", default=None)
    if dist == "no" or not tx:
        return
    if dist == "load":
        config.option.dist = "loadgroup"
        return
    if dist == "loadgroup":
        return
    raise pytest.UsageError(
        "sta-fw runs need --dist loadgroup, so the cases of a serial key stay on one worker"
    )


def pytest_configure(config: pytest.Config) -> None:
    loaded = _load_project(config)
    if loaded is None:
        configure_selection(config, None)
        configure_recorder(config, None, None, None, catalogue_key=CATALOGUE_KEY)
        # --seed and the data and fake fixtures also work outside a project.
        configure_testdata(config, None, None)
        return
    project, env_name = loaded
    declare_run_secrets(
        project.environments[env_name].declared_secrets, f"environments/{env_name}.yaml"
    )
    _validate_catalogue_destination(config, project.root)
    config.stash[PROJECT_KEY] = project
    config.stash[ENV_NAME_KEY] = env_name
    register_markers(config, project)
    if not config.pluginmanager.has_plugin("sta_fw_sort"):
        config.pluginmanager.register(_PostSortPlugin(), name="sta_fw_sort")
    configure_selection(config, project)
    configure_testdata(config, project, env_name)
    configure_waiting(config, project)
    configure_apps(config, project, env_name)
    if config.getoption("collectonly", default=False):
        # The catalogue collects with a minimal environment and no secrets or folders.
        return
    _configure_xdist_dist(config)
    try:
        folders = resolve_folders(project)
        values, masker = run_secrets(project, env_name)
    except ConfigError as exc:
        raise pytest.UsageError(str(exc)) from None
    if (short := short_secrets_problem(env_name, values)) is not None:
        raise pytest.UsageError(short)
    # Before anything writes there: traces and the history database hold sensitive run data.
    # A plain run never opens the database; a recorded one has its owner checked here.
    records = bool(config.getoption("--record", default=False)) or (
        config.getoption("--run-id", default=None) is not None
    )
    problem = work_folder_message(
        folder_problems(folders, project.root, check_database_owner=records)
    )
    if problem:
        raise pytest.UsageError(problem)
    config.stash[FOLDERS_KEY] = folders
    config.stash[_SECRET_VALUES_KEY] = values
    config.stash[MASKER_KEY] = masker
    run = configure_run(config, folders.work, current_machine())
    try:
        sessions = prepare_session_root(project.root, folders, project.settings.session_folder)
    except OSError as exc:
        # The framework's own messages name no path or secret.
        detail = str(exc) if isinstance(exc, SessionFolderError | PathOutsideBaseError) else ""
        raise pytest.UsageError(
            f"The session folder could not be prepared: {detail or type(exc).__name__}"
        ) from None
    configure_saved_sign_ins(config, sessions, env_name)
    configure_steps(config, project)
    configure_case_timeout(config, project)
    configure_recorder(config, project, env_name, folders, catalogue_key=CATALOGUE_KEY)
    # After the recorder has claimed the run, so a second process given the same run id is
    # refused before it writes into that run's files folder.
    prepare_browser_mode(config, project, env_name, sessions, run.files_dir)


class _PostSortPlugin:
    # Runs after pytest's fixture manager reorders items for higher-scoped parametrized fixtures.
    @pytest.hookimpl(trylast=True)
    def pytest_collection_modifyitems(
        self,
        session: pytest.Session,
        config: pytest.Config,
        items: list[pytest.Item],
    ) -> None:
        if PROJECT_KEY not in config.stash:
            return
        if session.testsfailed and not _continues_after_collection_errors(config):
            return
        sort_items_by_stash(items)


def _continues_after_collection_errors(config: pytest.Config) -> bool:
    return bool(config.getoption("continue_on_collection_errors", default=False))


# First, so the checks and the catalogue see every collected case before -k or -m deselect any.
@pytest.hookimpl(tryfirst=True)
def pytest_collection_modifyitems(
    session: pytest.Session,
    config: pytest.Config,
    items: list[pytest.Item],
) -> None:
    project = config.stash.get(PROJECT_KEY, None)
    if project is None:
        return
    # Before the collection-error return: --continue-on-collection-errors still runs the rest.
    _refuse_secret_variant_ids(config, items)
    if session.testsfailed:
        check_selection_collection_errors(config)
        if _continues_after_collection_errors(config):
            group_and_sort_surviving_items(project, items)
        return
    entries = collect_and_sort_items(config, project, items)
    config.stash[CATALOGUE_KEY] = entries
    apply_selection_option(config, items, entries)


def _refuse_secret_variant_ids(config: pytest.Config, items: list[pytest.Item]) -> None:
    # A variant id names screenshot and trace files and keys the history, so it is never masked.
    masker = config.stash.get(MASKER_KEY, None)
    if masker is None:
        return
    cases = list(
        dict.fromkeys(
            _item_case_id(item)
            for item in items
            if (callspec := getattr(item, "callspec", None)) is not None
            and masker.contains_secret(callspec.id)
        )
    )
    if cases:
        raise pytest.UsageError(secret_variant_problem(cases))


def pytest_collection_finish(session: pytest.Session) -> None:
    config = session.config
    if session.testsfailed or CATALOGUE_KEY not in config.stash:
        return
    if not config.getoption("collectonly", default=False):
        return
    raw_path = config.getoption("--sta-fw-catalogue", default=None)
    if not isinstance(raw_path, str) or not raw_path:
        return
    entries: list[CatalogueEntry] = config.stash[CATALOGUE_KEY]
    write_catalogue(Path(raw_path), entries)


def _item_case_id(item: pytest.Item) -> str:
    mark = item.get_closest_marker("case_id")
    if mark is not None and mark.args and isinstance(mark.args[0], str):
        return mark.args[0]
    return item.nodeid


def _check_production_guard(session: pytest.Session) -> None:
    config = session.config
    project = config.stash.get(PROJECT_KEY, None)
    env_name = config.stash.get(ENV_NAME_KEY, None)
    if project is None or env_name is None:
        return
    untagged = production_refusals(
        project.environments[env_name],
        (
            (_item_case_id(item), item.get_closest_marker(READ_ONLY_TAG) is not None)
            for item in session.items
        ),
    )
    if untagged:
        cases = ", ".join(untagged)
        raise pytest.UsageError(
            f"Refusing to run against production environment '{env_name}': "
            f"cases not tagged read_only: {cases}"
        )


@pytest.hookimpl(tryfirst=True)
def pytest_runtestloop(session: pytest.Session) -> None:
    config = session.config
    if config.getoption("collectonly", default=False):
        return
    if session.testsfailed and not _continues_after_collection_errors(config):
        return
    _check_production_guard(session)
    # Just before the first test, so no collection code or collection hook sees a secret.
    values = config.stash.get(_SECRET_VALUES_KEY, None)
    if not values:
        return
    previous: dict[str, str | None] = {}
    config.stash[_SECRET_PREV_KEY] = previous
    for name, value in values.items():
        if os.environ.get(name):
            continue
        previous[name] = os.environ.get(name)
        os.environ[name] = value


def pytest_unconfigure(config: pytest.Config) -> None:
    end_run_secrets()
    previous = config.stash.get(_SECRET_PREV_KEY, None)
    if not previous:
        return
    for name, prior in previous.items():
        if prior is None:
            os.environ.pop(name, None)
        else:
            os.environ[name] = prior


def pytest_report_header(config: pytest.Config) -> list[str]:
    lines = [f"sta-fw {__version__}"]
    env_name = config.stash.get(ENV_NAME_KEY, None)
    if env_name is not None:
        lines.append(f"environment: {env_name}")
    if (note := config.stash.get(BROWSER_NOTE_KEY, None)) is not None:
        lines.append(f"browser: {note}")
    return lines
