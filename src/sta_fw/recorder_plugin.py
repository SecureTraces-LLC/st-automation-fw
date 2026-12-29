"""Pytest wiring for local SQLite recording: --record, --run-id and live step hooks."""

from __future__ import annotations

import logging
import os
import sqlite3
import sys
from datetime import datetime
from pathlib import Path
from typing import Literal

import pytest

from sta_fw import __version__
from sta_fw.apps import APPS_USED_KEY, BROWSER_MODE_KEY, BROWSER_PROVIDER_KEY
from sta_fw.backup import ensure_project_database
from sta_fw.config import Project
from sta_fw.database import DatabaseError, database_path
from sta_fw.files import PathOutsideBaseError
from sta_fw.folders import Folders
from sta_fw.git_revision import read_git_revision
from sta_fw.markers import CATALOGUE_ENTRY_KEY, CatalogueEntry
from sta_fw.masking import MASKER_KEY
from sta_fw.recorder import RunMetadata, RunRecorder, close_abandoned_runs
from sta_fw.records import CaseRecord, StepRecord
from sta_fw.runlock import RunLock, RunLockHeldError, WorkRunLock
from sta_fw.runs import RUN_KEY, current_machine, current_os_user
from sta_fw.testdata_plugin import ITEM_SEED_KEY

type RecordMode = Literal["record", "run_id"]

RECORDER_KEY: pytest.StashKey[RunRecorder] = pytest.StashKey()

_PLUGIN_NAME = "sta_fw_recorder"
_WORKER_RECORD_MODE_KEY = "sta_fw_record_mode"
_ITEM_STARTED_AT_KEY: pytest.StashKey[datetime] = pytest.StashKey()
_LOG = logging.getLogger(__name__)


def _note_recording_failed(item: pytest.Item, what: str, exc: Exception) -> None:
    # The case's outcome never depends on recording; the gap shows in the history.
    _LOG.warning("Recording %s of %s failed (%s)", what, item.nodeid, type(exc).__name__)


def _parallel_limit(config: pytest.Config) -> int:
    raw: object = config.getoption("numprocesses", default=None)
    if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 1:
        return raw
    if raw in {"auto", "logical"}:
        return os.cpu_count() or 1
    return 1


def _browser_name(config: pytest.Config) -> str:
    raw: object = config.getoption("--browser", default="chromium")
    return raw if isinstance(raw, str) and raw else "chromium"


def _browser_visible(config: pytest.Config) -> bool | None:
    provider = config.stash.get(BROWSER_PROVIDER_KEY, None)
    return None if provider is None else provider.visible


def _browser_mode(config: pytest.Config) -> str | None:
    return config.stash.get(BROWSER_MODE_KEY, None)


def _safe_arg_label(raw: str, project_root: Path) -> str:
    candidate = Path(raw)
    if not candidate.is_absolute():
        return raw
    try:
        return candidate.resolve().relative_to(project_root.resolve()).as_posix()
    except OSError, RuntimeError, ValueError:
        return candidate.name


def _describe_selection(config: pytest.Config, project_root: Path) -> str:
    parts: list[str] = []
    raw_selection: object = config.getoption("--selection", default=None)
    if isinstance(raw_selection, str) and raw_selection:
        parts.append(f"--selection {_safe_arg_label(raw_selection, project_root)}")
    raw_keyword: object = config.getoption("keyword", default="")
    if isinstance(raw_keyword, str) and raw_keyword:
        parts.append(f"-k {raw_keyword}")
    raw_markexpr: object = config.getoption("markexpr", default="")
    if isinstance(raw_markexpr, str) and raw_markexpr:
        parts.append(f"-m {raw_markexpr}")
    for arg in config.args:
        if arg and not arg.startswith("-"):
            parts.append(_safe_arg_label(arg, project_root))
    return " ".join(parts) if parts else "all"


def _write_terminal_line(config: pytest.Config, message: str) -> None:
    reporter: object = config.pluginmanager.get_plugin("terminalreporter")
    ensure_newline = getattr(reporter, "ensure_newline", None)
    write_line = getattr(reporter, "write_line", None)
    if callable(write_line):
        if callable(ensure_newline):
            ensure_newline()
        write_line(message)
        return
    sys.stderr.write(f"{message}\n")


def add_recorder_options(parser: pytest.Parser) -> None:
    group = parser.getgroup("sta-fw", "st-automation-fw options")
    group.addoption(
        "--record",
        action="store_true",
        default=False,
        help="Record this run's results and steps in the local SQLite database",
    )


class _RecorderPlugin:
    def __init__(
        self,
        recorder: RunRecorder,
        project: Project,
        env_name: str,
        *,
        mode: RecordMode,
        is_worker: bool,
        worker_id: str,
        catalogue_key: pytest.StashKey[list[CatalogueEntry]],
    ) -> None:
        self._recorder = recorder
        self._project = project
        self._env_name = env_name
        self._mode = mode
        self._is_worker = is_worker
        self._worker_id = worker_id
        self._catalogue_key = catalogue_key
        self._run_started = False
        self._keyboard_interrupted = False
        self._collection_failed = False
        self._exit_message: str | None = None
        self._internal_error: str | None = None

    @pytest.hookimpl(optionalhook=True)
    def pytest_configure_node(self, node: object) -> None:
        workerinput: dict[str, object] = getattr(node, "workerinput")  # noqa: B009
        workerinput[_WORKER_RECORD_MODE_KEY] = self._mode

    def pytest_sessionstart(self, session: pytest.Session) -> None:
        if self._is_worker:
            return
        if self._mode == "record":
            git_commit, git_dirty = read_git_revision(self._project.root)
            metadata = RunMetadata(
                run_id=self._recorder.run_id,
                machine=current_machine(),
                user_name=current_os_user(),
                environment=self._env_name,
                selection=_describe_selection(session.config, self._project.root),
                parallel_limit=_parallel_limit(session.config),
                git_commit=git_commit,
                git_dirty=git_dirty,
                browser=_browser_name(session.config),
                framework_version=__version__,
                browser_visible=_browser_visible(session.config),
                browser_mode=_browser_mode(session.config),
            )
            self._recorder.create_run(metadata)
        self._run_started = True

    def pytest_runtestloop(self, session: pytest.Session) -> None:
        if session.config.getoption("collectonly", default=False):
            return
        if session.testsfailed:
            return
        if self._is_worker and self._worker_id != "gw0":
            return
        catalogue = session.config.stash.get(self._catalogue_key, None)
        if catalogue is None:
            return
        selected_entries = [
            entry
            for item in session.items
            if (entry := item.stash.get(CATALOGUE_ENTRY_KEY, None)) is not None
        ]
        if self._mode == "record":
            # A run may collect part of the project (paths, --lf, testpaths), so it never marks
            # cases removed; the dashboard's catalogue refresh does.
            self._recorder.upsert_catalogue(catalogue)
        if selected_entries:
            self._recorder.seed_not_run_results(selected_entries)

    @pytest.hookimpl(tryfirst=True)
    def pytest_runtest_setup(self, item: pytest.Item) -> None:
        entry = item.stash.get(CATALOGUE_ENTRY_KEY, None)
        if entry is None:
            return
        started_at = self._recorder.now()
        item.stash[_ITEM_STARTED_AT_KEY] = started_at
        try:
            self._recorder.record_case_started(
                entry.case_id, entry.variant_id, started_at, entry=entry
            )
        except Exception as exc:
            _note_recording_failed(item, "the start", exc)

    # PytestPluginManager.parse_hookimpl_opts skips methods not prefixed with "pytest_".
    @pytest.hookimpl(specname="sta_fw_step_started")
    def pytest_sta_fw_step_started(self, item: pytest.Item, step: StepRecord) -> None:
        entry = item.stash.get(CATALOGUE_ENTRY_KEY, None)
        if entry is None:
            return
        try:
            self._recorder.record_step_started(entry.case_id, entry.variant_id, step)
        except Exception as exc:
            _note_recording_failed(item, f"step {step.order}", exc)

    @pytest.hookimpl(specname="sta_fw_step_finished")
    def pytest_sta_fw_step_finished(self, item: pytest.Item, step: StepRecord) -> None:
        entry = item.stash.get(CATALOGUE_ENTRY_KEY, None)
        if entry is None:
            return
        try:
            self._recorder.record_step_finished(entry.case_id, entry.variant_id, step)
        except Exception as exc:
            if step.status != "passed":
                # step() adds this to the case's own exception as a note.
                raise
            _note_recording_failed(item, f"step {step.order}", exc)

    @pytest.hookimpl(specname="sta_fw_case_finished")
    def pytest_sta_fw_case_finished(self, item: pytest.Item, record: CaseRecord) -> None:
        entry = item.stash.get(CATALOGUE_ENTRY_KEY, None)
        if entry is None:
            return
        started_at = item.stash.get(_ITEM_STARTED_AT_KEY, None)
        used_apps = list(item.stash.get(APPS_USED_KEY, ()))
        seed = item.stash.get(ITEM_SEED_KEY, None)
        try:
            self._recorder.record_case_finished(
                entry,
                record,
                used_apps=used_apps,
                started_at=started_at,
                seed=seed,
            )
        except Exception as exc:
            _note_recording_failed(item, "the result", exc)

    def pytest_collectreport(self, report: pytest.CollectReport) -> None:
        if report.failed:
            self._collection_failed = True

    def pytest_keyboard_interrupt(self, excinfo: pytest.ExceptionInfo[BaseException]) -> None:
        exc = excinfo.value
        # pytest's collection-error stop and xdist's -x stop subclass KeyboardInterrupt; only Ctrl-C
        # raises KeyboardInterrupt itself.
        if type(exc) is KeyboardInterrupt:
            self._keyboard_interrupted = True
            return
        if isinstance(exc, KeyboardInterrupt):
            return
        msg = str(exc).strip()
        if msg:
            self._exit_message = msg

    def pytest_internalerror(self, excrepr: object, excinfo: object) -> None:
        del excinfo
        self._internal_error = str(excrepr)

    def pytest_sessionfinish(
        self, session: pytest.Session, exitstatus: int | pytest.ExitCode
    ) -> None:
        if self._is_worker or not self._run_started:
            return
        code = int(exitstatus)
        output_tail = self._internal_error
        if output_tail is None and self._exit_message is not None:
            output_tail = f"pytest exited with code {code}: {self._exit_message}"
        # pytest calls this hook while it handles the UsageError, which says why the run ended.
        usage_error = sys.exception()
        if output_tail is None and isinstance(usage_error, pytest.UsageError):
            output_tail = str(usage_error)
        self._recorder.finish_run(
            code,
            output_tail=output_tail,
            interrupted=self._keyboard_interrupted,
            collection_failed=self._collection_failed,
        )
        if not self._recorder.end_recorded:
            _write_terminal_line(
                session.config,
                f"sta-fw: could not record the end of run {self._recorder.run_id}",
            )
        from sta_fw.backup import save_run_backup
        from sta_fw.plugin import FOLDERS_KEY
        from sta_fw.publish import publish_run

        folders = session.config.stash.get(FOLDERS_KEY, None)
        if folders is None:
            return
        masker = session.config.stash.get(MASKER_KEY, None)
        if self._recorder.end_recorded:
            publication = publish_run(self._project, folders, self._recorder.run_id, masker=masker)
            if publication.reason is not None:
                _write_terminal_line(session.config, f"sta-fw: {publication.reason}")
        note = save_run_backup(
            self._recorder.db_path,
            self._recorder.run_id,
            folders,
            self._project.root,
            masker=masker,
        )
        # A failed backup is reported in one line and never changes the run's outcome.
        if note is not None:
            _write_terminal_line(session.config, f"sta-fw: {note}")


def configure_recorder(
    config: pytest.Config,
    project: Project | None,
    env_name: str | None,
    folders: Folders | None,
    *,
    catalogue_key: pytest.StashKey[list[CatalogueEntry]],
) -> RunRecorder | None:
    workerinput: dict[str, object] | None = getattr(config, "workerinput", None)
    is_worker = workerinput is not None
    mode: RecordMode | None = None
    if workerinput is not None:
        raw_mode = workerinput.get(_WORKER_RECORD_MODE_KEY)
        if raw_mode == "record":
            mode = "record"
        elif raw_mode == "run_id":
            mode = "run_id"
    elif config.getoption("--run-id", default=None) is not None:
        mode = "run_id"
    elif bool(config.getoption("--record", default=False)):
        mode = "record"

    if mode is None:
        return None
    if project is None or env_name is None or folders is None:
        option = "--run-id" if mode == "run_id" else "--record"
        raise pytest.UsageError(f"{option} needs a project folder with automation.yaml")

    run_ctx = config.stash[RUN_KEY]
    masker = config.stash[MASKER_KEY]
    db_path = database_path(folders.work)
    raw_worker_id = None if workerinput is None else workerinput.get("workerid")
    worker_id = raw_worker_id if isinstance(raw_worker_id, str) and raw_worker_id else "main"
    recorder = RunRecorder(db_path, run_ctx.run_id, run_ctx.files_dir, masker, worker_id=worker_id)

    run_lock: RunLock | None = None
    run_files_lock: RunLock | None = None
    if not is_worker:
        run_lock = WorkRunLock(folders.work)
        try:
            if mode == "run_id":
                run_lock.attach(run_ctx.run_id)
            else:
                run_lock.acquire(run_ctx.run_id)
        except RunLockHeldError as exc:
            raise pytest.UsageError(str(exc)) from None
        except PathOutsideBaseError as exc:
            raise pytest.UsageError(f"The run lock cannot be taken: {exc}") from None
        run_files_lock = _take_run_files_lock(run_ctx.files_dir, run_ctx.run_id, folders.work)
        # Released even when another plugin's pytest_unconfigure raises first.
        config.add_cleanup(lambda: _release_locks(run_files_lock, run_lock))
    try:
        if not is_worker:
            if mode == "run_id":
                # Before ensure_database, so a refused attach never upgrades the database.
                _check_attachable_run(recorder, run_ctx.run_id)
            try:
                ensure_project_database(folders)
            except DatabaseError as exc:
                raise pytest.UsageError(str(exc)) from None
            close_abandoned_runs(db_path, folders.work, masker, keep=run_ctx.run_id)

        config.stash[RECORDER_KEY] = recorder
        if not config.pluginmanager.has_plugin(_PLUGIN_NAME):
            plugin = _RecorderPlugin(
                recorder,
                project,
                env_name,
                mode=mode,
                is_worker=is_worker,
                worker_id=worker_id,
                catalogue_key=catalogue_key,
            )
            config.pluginmanager.register(plugin, name=_PLUGIN_NAME)
        else:
            _release_locks(run_files_lock, run_lock)
    except BaseException:
        _release_locks(run_files_lock, run_lock)
        raise
    return recorder


def _check_attachable_run(recorder: RunRecorder, run_id: str) -> None:
    try:
        run_state = recorder.read_run_state()
    except DatabaseError as exc:
        raise pytest.UsageError(str(exc)) from None
    except sqlite3.Error:
        raise pytest.UsageError(f"Could not read run '{run_id}' from the local database") from None
    if run_state is None:
        raise pytest.UsageError(f"Run '{run_id}' does not exist in the local database")
    state, finished_at = run_state
    if state != "running" or finished_at is not None:
        raise pytest.UsageError(
            f"Run '{run_id}' is not running (state: {state}); cannot attach with --run-id"
        )


def _take_run_files_lock(files_dir: Path, run_id: str, work: Path) -> RunLock | None:
    # The run's own lock tells close_abandoned_runs in another process that this run is live. A
    # dashboard-started run (--run-id) already has it from its starter, which holds it until the
    # run is finalised, so not getting it is no reason to refuse the run.
    lock = RunLock(files_dir, base=work)
    try:
        lock.acquire(run_id)
    except RunLockHeldError, OSError:
        return None
    return lock


def _release_locks(*locks: RunLock | None) -> None:
    for lock in locks:
        if lock is not None:
            lock.release()
