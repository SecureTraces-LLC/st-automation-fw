"""Starting a recorded run as an owned pytest process tree, and ending it: wait, Stop, finalise."""

from __future__ import annotations

import codecs
import contextlib
import os
import sqlite3
import sys
import threading
import time
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol

from sta_fw import __version__
from sta_fw.apps import SUPPORTED_BROWSERS
from sta_fw.backup import ensure_project_database, save_run_backup
from sta_fw.browser_modes import (
    BROWSER_MODES,
    PROFILE_STATE_FILENAME,
    mode_parallel_limit,
    mode_shows_browser,
    runs_one_shown_case,
)
from sta_fw.catalogue import (
    CatalogueError,
    OutputTail,
    collect_catalogue,
    project_boundary_args,
    read_tail,
)
from sta_fw.config import (
    READ_ONLY_TAG,
    BrowserMode,
    ConfigError,
    Project,
    ProjectSettings,
    load_project,
    production_refusals,
)
from sta_fw.database import HISTORY_ERROR, DatabaseError, database_path
from sta_fw.desktop import NO_DISPLAY_NOTE, can_show_browser
from sta_fw.files import PathOutsideBaseError, unlinked_file
from sta_fw.folders import Folders, folder_problems, resolve_folders, work_folder_message
from sta_fw.handover import clear_waiting
from sta_fw.markers import CatalogueEntry
from sta_fw.masking import (
    Masker,
    project_masker,
    run_secrets,
    secret_variant_problem,
    short_secrets_problem,
)
from sta_fw.processes import ProcessTree
from sta_fw.publish import publish_run
from sta_fw.recorder import RunMetadata, RunRecorder, close_abandoned_runs, read_git_revision
from sta_fw.run_progress import RunSnapshot, read_run_snapshot
from sta_fw.runlock import RunLock, RunLockHeldError, WorkRunLock, run_in_progress_message
from sta_fw.runs import current_machine, current_os_user, make_run_id, run_files_dir
from sta_fw.secrets import secret_values
from sta_fw.selection import (
    SelectionError,
    Suite,
    SuiteError,
    apply_selection,
    resolve_suite,
    write_selection,
)

OUTPUT_TAIL_BYTES = 65_536
SELECTION_FILENAME = "selection.json"

_POLL_INTERVAL_S = 0.1
_READER_JOIN_TIMEOUT_S = 5.0
# Not a pytest exit code: the run ended before pytest ran, so its reason is the only explanation.
_NOT_STARTED_EXIT_CODE = -1
# pytest reads these from the environment, so a "-k smoke" or "-n auto" left in the user's shell
# would change what a run runs.
_AMBIENT_PYTEST_VARIABLES = frozenset({"PYTEST_ADDOPTS", "PYTEST_PLUGINS"})
_UTF8_CONTINUATION_BYTES = bytes(range(0x80, 0xC0))

# Track runs owned by this process until finalisation.
_CLAIMS_LOCK = threading.Lock()
_CLAIMS: dict[str, str] = {}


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


def _os_detail(exc: OSError) -> str:
    return f" ({exc.strerror})" if exc.errno is not None and exc.strerror else ""


def _work_key(work: Path) -> str:
    try:
        resolved = work.resolve()
    except OSError, RuntimeError:
        resolved = work
    key = str(resolved)
    return key.casefold() if sys.platform == "win32" else key


def _claim(work: Path, run_id: str) -> str:
    key = _work_key(work)
    with _CLAIMS_LOCK:
        holder = _CLAIMS.get(key)
        if holder is not None:
            raise RunStartError(run_in_progress_message(holder), holder=holder)
        _CLAIMS[key] = run_id
    return key


def _release_claim(key: str, run_id: str) -> None:
    with _CLAIMS_LOCK:
        if _CLAIMS.get(key) == run_id:
            del _CLAIMS[key]


def _is_claimed(work: Path) -> bool:
    with _CLAIMS_LOCK:
        return _work_key(work) in _CLAIMS


def _tail_text(
    raw: bytes, masker: Masker, *, cut_at_start: bool, complete: bool, platform: str = sys.platform
) -> str:
    """The masked text of an output window: `cut_at_start` when older output was dropped,
    `complete` once nothing more will be written."""
    if cut_at_start:
        raw = raw.lstrip(_UTF8_CONTINUATION_BYTES)
    text = codecs.getincrementaldecoder("utf-8")("replace").decode(raw, final=complete)
    if platform == "win32":
        # Python writes "\n" as "\r\n" to a Windows pipe; undone, so a multi-line secret matches.
        text = text.replace("\r\n", "\n")
    return masker.mask_whole(
        masker.cut_secret_fragments(text, start=cut_at_start, end=not complete)
    )


def _refuse_secret_variant_ids(selection: Sequence[tuple[str, str]], masker: Masker) -> None:
    # The same rule the plugin applies, checked here because the selection file and the seeded
    # results would store the variant id before pytest refuses it.
    cases = [case_id for case_id, variant_id in selection if masker.contains_secret(variant_id)]
    if cases:
        raise RunStartError(masker.mask(secret_variant_problem(cases)))


def _take_run_lock(lock: RunLock, run_id: str) -> None:
    try:
        lock.acquire(run_id)
    except RunLockHeldError as exc:
        raise RunStartError(str(exc), holder=exc.holder) from None
    except PathOutsideBaseError as exc:
        raise RunStartError(f"The run lock cannot be taken: {exc}") from None
    except OSError as exc:
        raise RunStartError(f"The run lock cannot be taken{_os_detail(exc)}") from None


class RunningRun:
    """A started run: its pytest process tree, its output, and how it ends.

    A watcher thread finalises the run as soon as its process exits, whether or not anyone calls
    `wait`, so the run never stays "running". Only that thread and `stop` touch the process, both
    under one lock, so a reaped pid is never signalled.
    """

    def __init__(
        self,
        run_id: str,
        tree: ProcessTree,
        recorder: RunRecorder,
        masker: Masker,
        *,
        folders: Folders,
        project: Project,
        environment: str,
        environ: Mapping[str, str],
        on_finished: Callable[[], None],
    ) -> None:
        self.run_id = run_id
        self.backup_note: str | None = None
        # Set by the starter when the run differs from what was asked, e.g. a hidden browser.
        self.start_note: str | None = None
        self._tree = tree
        self._recorder = recorder
        self._masker = masker
        self._folders = folders
        self._project = project
        self._environment = environment
        self._environ = dict(environ)
        self._on_finished = on_finished
        self.end_note: str | None = None
        self._tail = OutputTail(OUTPUT_TAIL_BYTES)
        self._tree_lock = threading.Lock()
        self._done = threading.Event()
        self._stop_requested = False
        self._state = "error"
        self._reader = threading.Thread(
            target=self._read_output, name=f"sta-fw-output-{run_id}", daemon=True
        )
        self._watcher = threading.Thread(
            target=self._watch, name=f"sta-fw-watch-{run_id}", daemon=True
        )

    def _begin(self) -> None:
        self._reader.start()
        self._watcher.start()

    def poll(self) -> bool:
        """True until the run's process tree has exited and the run is finalised."""
        return not self._done.is_set()

    def wait(self, timeout: float | None = None) -> str:
        if not self._done.wait(timeout):
            raise TimeoutError(f"Run {self.run_id} is still going")
        return self._state

    def stop(self) -> str:
        if not self._done.is_set():
            with self._tree_lock:
                if self._tree.poll() is None:
                    self._stop_requested = True
                    self._tree.kill_tree()
        self._done.wait()
        return self._state

    def progress(self) -> RunSnapshot | None:
        return read_run_snapshot(self._recorder.db_path, self.run_id)

    @property
    def files_dir(self) -> Path:
        return self._recorder.files_dir

    def output_tail(self) -> str:
        # Checked before reading, so output that arrives in between is never taken as complete.
        complete = not self._reader.is_alive()
        raw = self._tail.value()
        return _tail_text(
            raw, self._masker, cut_at_start=len(raw) >= OUTPUT_TAIL_BYTES, complete=complete
        )

    def _read_output(self) -> None:
        stream = self._tree.stdout
        if stream is None:
            return
        try:
            read_tail(stream, OUTPUT_TAIL_BYTES, self._tail)
        except OSError, ValueError:
            pass
        finally:
            with contextlib.suppress(OSError):
                stream.close()

    def _watch(self) -> None:
        exit_code = _NOT_STARTED_EXIT_CODE
        try:
            while True:
                with self._tree_lock:
                    code = self._tree.poll()
                if code is not None:
                    exit_code = code
                    break
                time.sleep(_POLL_INTERVAL_S)
            self._state = self._finalise(exit_code)
        except Exception:
            self._state = "error"
        finally:
            self._on_finished()
            self._done.set()

    def _mask_secrets_read_now(self) -> None:
        # pytest read the secrets when it started, after this starter did: a value changed in
        # .env in between would otherwise stay visible in the kept output.
        try:
            values, _masker = run_secrets(self._project, self._environment, self._environ)
        except ConfigError, OSError:
            return
        self._masker = self._masker.with_secrets(values.values())

    def _finalise(self, exit_code: int) -> str:
        with self._tree_lock:
            stopped = self._stop_requested
            # Tries again what a Stop could not end, then ends what pytest left behind (on
            # Windows its job, on POSIX its process group), which may still hold the output pipe.
            tree_ended = leftovers_ended = False
            with contextlib.suppress(OSError):
                tree_ended = self._tree.kill_tree()
            with contextlib.suppress(OSError):
                leftovers_ended = self._tree.kill_leftovers()
            # On Windows the second call retries the same job.
            if stopped and not (leftovers_ended and (tree_ended or sys.platform == "win32")):
                self.end_note = "Some processes of this run could not be stopped"
        # A Stop ends pytest before its own cleanup: the copy of the sign-in profile's sessions
        # must not stay in the run folder.
        with contextlib.suppress(OSError):
            unlinked_file(self.files_dir, Path(PROFILE_STATE_FILENAME)).unlink(missing_ok=True)
        # Nor the screenshot of a sign-in page a case was waiting on.
        clear_waiting(self.files_dir)
        self._reader.join(_READER_JOIN_TIMEOUT_S)
        if not self._reader.is_alive():
            # A process that outlived pytest may still hold the pipe; closing it under the
            # blocked reader would wait for that process too.
            with contextlib.suppress(OSError):
                self._tree.close()

        try:
            current = self._recorder.read_run_state()
        except sqlite3.Error, OSError:
            current = None
        if current is not None and current[0] != "running":
            # pytest's plugin owns publishing and backup when it records the end.
            return current[0]
        self._mask_secrets_read_now()
        tail = self.output_tail().strip()
        # The child is in its own process group or session, so a Ctrl-C in the terminal never
        # reaches it: an exit code 2 here is no interruption by the user.
        state, reason = self._recorder.finish_run(
            exit_code, output_tail=tail or None, stopped=stopped, interrupted=False
        )
        if not self._recorder.end_recorded:
            history_note = (
                "The end of the run could not be recorded; the run history shows it as running"
                + (f": {reason}" if reason else "")
            )
            self.end_note = f"{self.end_note}. {history_note}" if self.end_note else history_note
        else:
            publish_run(
                self._project,
                self._folders,
                self.run_id,
                environ=self._environ,
                masker=self._masker,
            )
        self.backup_note = save_run_backup(
            self._recorder.db_path,
            self.run_id,
            self._folders,
            self._project.root,
            masker=self._masker,
            environ=self._environ,
        )
        return state


def start_run(
    request: RunRequest,
    *,
    python: str | Path = sys.executable,
    environ: Mapping[str, str] = os.environ,
) -> RunningRun:
    try:
        project = load_project(request.project_root.resolve())
    except ConfigError as exc:
        raise RunStartError(str(exc)) from None
    except OSError as exc:
        raise RunStartError(f"The project configuration cannot be read{_os_detail(exc)}") from None
    # Folder settings and checks read the caller's own names, as every other entry point does;
    # secrets and the run's processes read the names as the child will see them.
    run_environ = caller_environment(environ)
    try:
        catalogue_masker = project_masker(project, run_environ)
    except ConfigError as exc:
        raise RunStartError(str(exc)) from None
    env_name = request.environment
    if env_name not in project.environments:
        available = ", ".join(project.environments)
        raise RunStartError(
            catalogue_masker.mask_whole(f"Unknown environment; available environments: {available}")
        )
    if not request.selection and request.suite is None:
        raise RunStartError("No cases selected to run")
    if request.browser_mode is not None and request.browser_mode not in BROWSER_MODES:
        supported = ", ".join(BROWSER_MODES)
        raise RunStartError(
            catalogue_masker.mask_whole(
                f"Unknown browser mode {request.browser_mode!r}; choose from: {supported}"
            )
        )
    limit = _checked_parallel_limit(request, project)
    if request.browser not in SUPPORTED_BROWSERS:
        supported = ", ".join(SUPPORTED_BROWSERS)
        raise RunStartError(
            catalogue_masker.mask_whole(
                f"Unknown browser {request.browser!r}; choose from: {supported}"
            )
        )
    try:
        folders = resolve_folders(project, environ=environ)
        _values, masker = run_secrets(project, env_name, run_environ)
    except ConfigError as exc:
        raise RunStartError(str(exc)) from None
    _refuse_secret_variant_ids(request.selection, catalogue_masker)
    problem = work_folder_message(folder_problems(folders, project.root, environ=environ))
    if problem:
        raise RunStartError(problem)

    machine = current_machine()
    run_id = make_run_id(datetime.now(UTC), machine)
    claim = _claim(folders.work, run_id)
    # The run's own lock marks it live to other processes from before its row exists until it is
    # finalised, including while the work folder's lock passes from this process to pytest.
    run_lock = RunLock(run_files_dir(folders.work, run_id), base=folders.work)
    work_lock = WorkRunLock(folders.work)

    def finished() -> None:
        run_lock.release()
        work_lock.release()
        _release_claim(claim, run_id)

    try:
        _take_run_lock(work_lock, run_id)
        return _start_claimed(
            request,
            project,
            folders,
            masker,
            catalogue_masker,
            run_id=run_id,
            machine=machine,
            limit=limit,
            python=python,
            environ=run_environ,
            run_lock=run_lock,
            work_lock=work_lock,
            on_finished=finished,
        )
    except BaseException:
        finished()
        raise


def _prepare_run_history(folders: Folders, masker: Masker) -> None:
    try:
        db_path = ensure_project_database(folders)
        close_abandoned_runs(db_path, folders.work, masker)
    except DatabaseError as exc:
        raise RunStartError(str(exc)) from None
    except sqlite3.Error, OSError:
        raise RunStartError(HISTORY_ERROR) from None


def _start_claimed(
    request: RunRequest,
    project: Project,
    folders: Folders,
    masker: Masker,
    catalogue_masker: Masker,
    *,
    run_id: str,
    machine: str,
    limit: int,
    python: str | Path,
    environ: Mapping[str, str],
    run_lock: RunLock,
    work_lock: WorkRunLock,
    on_finished: Callable[[], None],
) -> RunningRun:
    db_path = database_path(folders.work)
    files_dir = run_files_dir(folders.work, run_id)
    selection_file = files_dir / SELECTION_FILENAME
    recorder = RunRecorder(db_path, run_id, files_dir, masker)

    had_database = db_path.is_file()
    if had_database:
        _prepare_run_history(folders, catalogue_masker)
    try:
        catalogue = collect_catalogue(project.root, python=python, environ=environ)
    except CatalogueError as exc:
        heading, sep, detail = str(exc).partition("\n")
        raise RunStartError(
            catalogue_masker.mask_whole(heading) + sep + catalogue_masker.mask_error(detail)
        ) from None
    _refuse_secret_variant_ids(
        [(item.case_id, item.variant_id) for item in catalogue], catalogue_masker
    )
    selection = request.selection
    if request.suite is not None:
        try:
            selection = tuple(resolve_suite(request.suite, catalogue))
        except SuiteError as exc:
            raise RunStartError(catalogue_masker.mask_error(str(exc))) from None
    try:
        entries = match_selection(catalogue, selection)
    except RunStartError as exc:
        raise RunStartError(catalogue_masker.mask_error(str(exc))) from None
    problems = blocking_problems(project, request.environment, entries, environ)
    if problems:
        raise RunStartError(masker.mask("; ".join(problems)))

    if not had_database:
        _prepare_run_history(folders, catalogue_masker)
    _take_run_lock(run_lock, run_id)
    try:
        write_selection(selection_file, selection)
    except SelectionError as exc:
        raise RunStartError(str(exc)) from None
    except OSError as exc:
        raise RunStartError(f"The selection file cannot be written{_os_detail(exc)}") from None
    try:
        boundary = project_boundary_args(project.root, files_dir)
    except OSError as exc:
        raise RunStartError(
            f"The run's pytest settings cannot be written{_os_detail(exc)}"
        ) from None
    git_commit, git_dirty = read_git_revision(project.root)
    mode = effective_browser_mode(request, project)
    visible, visible_note = shown_browser(request, project, environ)
    created = False
    try:
        recorder.create_run(
            RunMetadata(
                run_id=run_id,
                machine=machine,
                user_name=current_os_user(),
                environment=request.environment,
                selection=request.label,
                parallel_limit=limit,
                git_commit=git_commit,
                git_dirty=git_dirty,
                browser=request.browser,
                framework_version=__version__,
                browser_visible=visible,
                browser_mode=mode,
            )
        )
        created = True
        recorder.seed_not_run_results(entries)
    except BaseException as exc:
        known = isinstance(exc, sqlite3.Error | OSError)
        if created:
            reason = HISTORY_ERROR if known else "The run could not be prepared"
            _end_unstarted(recorder, reason, folders, project, masker, environ)
        if known:
            raise RunStartError(HISTORY_ERROR) from None
        raise

    # From here the run row exists: every failure path ends it before raising.
    cmd = pytest_command(
        python,
        environment=request.environment,
        run_id=run_id,
        selection_file=selection_file,
        browser=request.browser,
        parallel_limit=limit,
        boundary=boundary,
        show_browser=visible,
        browser_mode=mode,
    )
    try:
        work_lock.hand_off()
        tree = ProcessTree.start(
            cmd,
            cwd=project.root,
            env=child_run_environment(project, request.environment, environ),
        )
    except BaseException as exc:
        detail = _os_detail(exc) if isinstance(exc, OSError) else ""
        reason = f"pytest could not be started{detail}"
        _end_unstarted(recorder, reason, folders, project, masker, environ)
        if isinstance(exc, OSError):
            raise RunStartError(reason) from None
        raise

    try:
        run = RunningRun(
            run_id,
            tree,
            recorder,
            masker,
            folders=folders,
            project=project,
            environment=request.environment,
            environ=environ,
            on_finished=on_finished,
        )
        run.start_note = visible_note
        run._begin()
    except BaseException:
        with contextlib.suppress(OSError):
            tree.kill_tree()
        with contextlib.suppress(OSError):
            tree.close()
        _end_unstarted(recorder, "The run could not be watched", folders, project, masker, environ)
        raise
    return run


def _end_unstarted(
    recorder: RunRecorder,
    reason: str,
    folders: Folders,
    project: Project,
    masker: Masker,
    environ: Mapping[str, str],
) -> None:
    recorder.finish_run(_NOT_STARTED_EXIT_CODE, output_tail=reason)
    if recorder.end_recorded:
        publish_run(project, folders, recorder.run_id, environ=environ, masker=masker)
    save_run_backup(
        recorder.db_path, recorder.run_id, folders, project.root, masker=masker, environ=environ
    )


def recover_abandoned_runs(project_root: Path) -> list[str]:
    """Finalises runs left "running" as "interrupted" when no run holds the lock; returns their ids.

    Raises ConfigError, DatabaseError, sqlite3.Error or OSError when the project or its run
    history cannot be read.
    """
    project = load_project(project_root)
    folders = resolve_folders(project)
    if any(problem.blocks_work for problem in folder_problems(folders, project.root)):
        return []
    db_path = database_path(folders.work)
    if not db_path.exists() or _is_claimed(folders.work):
        return []
    lock = WorkRunLock(folders.work)
    try:
        # The lock file names its holder; this id is never a run, only the name of the check.
        lock.acquire(make_run_id(datetime.now(UTC), current_machine()))
    except RunLockHeldError:
        return []
    try:
        ensure_project_database(folders)
        # Abandoned runs may be from any environment, so every declared secret is masked.
        return close_abandoned_runs(db_path, folders.work, project_masker(project))
    finally:
        lock.release()
