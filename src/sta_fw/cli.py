"""Terminal commands for an automation project."""

from __future__ import annotations

import argparse
import contextlib
import errno
import signal
import sqlite3
import sys
import threading
from collections.abc import Callable, Iterator, Sequence
from contextlib import suppress
from pathlib import Path
from types import FrameType

from sta_fw.browser_modes import BROWSER_MODES
from sta_fw.catalogue import CatalogueError, collect_actions
from sta_fw.config import CONFIG_READ_ERROR, ConfigError, Project, load_project
from sta_fw.folders import Folders, resolve_folders
from sta_fw.handover import read_waiting
from sta_fw.masking import Masker, project_masker
from sta_fw.project_template import TemplateError, create_project
from sta_fw.run_progress import UNFINISHED, EndNotes, RunSnapshot, end_notes
from sta_fw.run_request import RunRequest, RunStartError, parallel_limit_bounds
from sta_fw.runner import RunningRun, start_run
from sta_fw.selection import SelectionError, load_suites, read_selection
from sta_fw.setup_checks import CheckResult
from sta_fw.setup_fixes import install_outcome, run_install_fix

_PROGRESS_INTERVAL = 0.25


def main(argv: Sequence[str] | None = None) -> int:
    common = argparse.ArgumentParser(add_help=False, allow_abbrev=False)
    common.add_argument(
        "--project",
        type=Path,
        default=argparse.SUPPRESS,
        help="Project directory (defaults to the current directory)",
    )
    parser = argparse.ArgumentParser(prog="sta-fw", parents=[common], allow_abbrev=False)
    commands = parser.add_subparsers(dest="command", required=True)
    new = commands.add_parser("new-project", parents=[common], help="Copy the project template")
    new.add_argument("folder", type=Path)
    new.add_argument(
        "--framework-path",
        type=Path,
        help="Use this framework checkout instead of the release tag (development phase)",
    )
    commands.add_parser(
        "dashboard", parents=[common], add_help=False, help="Open the local dashboard"
    )
    run = commands.add_parser("run", parents=[common], help="Run and publish selected cases")
    selection = run.add_mutually_exclusive_group(required=True)
    selection.add_argument("--suite", help="Suite filename without the .yaml extension")
    selection.add_argument("--selection", type=Path, help="Selection JSON file")
    run.add_argument("--env", required=True, help="Environment name")
    run.add_argument("--parallel", type=_parse_parallel, help="Number of workers for this run")
    shown = run.add_mutually_exclusive_group()
    shown.add_argument(
        "--show-browser",
        action="store_const",
        const=True,
        dest="show_browser",
        help="Show the browser windows; a sign-in that needs a person waits for you",
    )
    shown.add_argument(
        "--hide-browser",
        action="store_const",
        const=False,
        dest="show_browser",
        help="Hide the browser windows; a sign-in that needs a person fails",
    )
    run.add_argument(
        "--browser-mode",
        choices=BROWSER_MODES,
        default=None,
        help="Which browser the cases use (default: the suite's or project's browser_mode)",
    )
    commands.add_parser("catalogue", parents=[common], help="List the apps and their actions")
    check = commands.add_parser("check", parents=[common], help="Run the Setup checks")
    check.add_argument("--fix", action="store_true", help="Offer to install missing Setup tools")

    args, remaining = parser.parse_known_args(argv)
    given_project: Path | None = getattr(args, "project", None)
    project = Path.cwd() if given_project is None else given_project
    if args.command == "dashboard":
        from sta_fw.dashboard.__main__ import main as dashboard_main

        dashboard_main([f"--project={project}", *remaining])
        return 0
    if remaining:
        parser.error("unrecognized arguments: " + " ".join(remaining))

    try:
        if args.command == "new-project":
            destination = (project / args.folder).absolute()
            framework = args.framework_path
            if framework is not None:
                framework = project / framework
            create_project(destination, framework_path=framework)
            # The path as it was typed, so the output names no folder the user did not.
            shown = args.folder if given_project is None else given_project / args.folder
            print(f"Created {shown}")
            return 0
        if args.command == "check":
            return _check(project.resolve(), offer_fixes=args.fix)
        if args.command == "catalogue":
            return _catalogue(project.resolve())
        return _run(project.resolve(), args)
    except (ConfigError, TemplateError) as exc:
        return _error(str(exc))
    except BrokenPipeError:
        with suppress(OSError):
            sys.stdout.close()
        return 1
    except OSError as exc:
        return _error(exc.strerror or "The requested files could not be accessed")
    except KeyboardInterrupt:
        return 130


def _parse_parallel(raw: str) -> int:
    low, high = parallel_limit_bounds()
    try:
        limit = int(raw)
        if low <= limit <= high:
            return limit
    except ValueError:
        pass
    raise argparse.ArgumentTypeError(f"Parallel limit must be an integer between {low} and {high}")


def _error(message: str) -> int:
    print(f"sta-fw: {message}", file=sys.stderr)
    return 2


def _run(root: Path, args: argparse.Namespace) -> int:
    with _stop_signals_interrupt():
        return _start_and_follow(root, args)


def _start_and_follow(root: Path, args: argparse.Namespace) -> int:
    project = load_project(root)
    masker = project_masker(project)
    suite = None
    try:
        if args.suite is None:
            selection = read_selection(root / args.selection)
            label = "Selection file"
        else:
            suite = load_suites(project).get(args.suite)
            if suite is None:
                return _error(masker.mask_whole(f"Unknown suite {args.suite!r}"))
            selection = []
            label = suite.name
        run = start_run(
            RunRequest(
                root,
                args.env,
                tuple(selection),
                label,
                parallel_limit=args.parallel,
                suite=suite,
                show_browser=args.show_browser,
                browser_mode=args.browser_mode,
            )
        )
    except RunStartError as exc:
        return _error(masker.mask_whole(str(exc)))
    except (ConfigError, SelectionError) as exc:
        return _error(masker.mask_error(str(exc)))
    return _follow(run, masker)


type _Handler = Callable[[int, FrameType | None], object] | int | None


def _stop_signals(*hangup_handlers: _Handler) -> tuple[signal.Signals, ...]:
    if sys.platform == "win32":
        # Closing the console ends the run's job with this process; there is no SIGHUP to catch.
        return (signal.SIGINT,)
    hangup = signal.getsignal(signal.SIGHUP)
    if any(hangup is handler for handler in hangup_handlers):
        return (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
    return (signal.SIGINT, signal.SIGTERM)


def _raise_interrupt(_signum: int, _frame: FrameType | None) -> None:
    # From the first signal on, more of them wait: one landing before the stop has begun would
    # leave pytest running with nobody to stop it.
    for sig in _stop_signals(_raise_interrupt):
        signal.signal(sig, _wait_for_the_stop)
    raise KeyboardInterrupt


def _wait_for_the_stop(_signum: int, _frame: FrameType | None) -> None:
    pass


@contextlib.contextmanager
def _signal_handlers(signals: Sequence[signal.Signals], handler: _Handler) -> Iterator[None]:
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    previous = {sig: signal.signal(sig, handler) for sig in signals}
    try:
        yield
    finally:
        for sig, earlier in previous.items():
            # None stands for a handler not set from Python, which the default replaces.
            signal.signal(sig, signal.SIG_DFL if earlier is None else earlier)


def _stop_signals_interrupt() -> contextlib.AbstractContextManager[None]:
    """A closed terminal (SIGHUP) or a SIGTERM stops the run as Ctrl+C does, so the run never
    outlives this command: pytest runs in a session of its own and gets none of them."""
    return _signal_handlers(_stop_signals(signal.SIG_DFL), _raise_interrupt)


def _stopping() -> contextlib.AbstractContextManager[None]:
    """While a stop ends, finalises, publishes and backs up the run, another Ctrl+C or stop
    signal waits for it instead of cutting it short."""
    return _signal_handlers(_stop_signals(signal.SIG_DFL, _raise_interrupt), _wait_for_the_stop)


def _say(text: str) -> None:
    try:
        print(text, flush=True)
    except OSError as exc:
        # Windows reports a write to a closed pipe as EINVAL rather than EPIPE.
        if sys.platform == "win32" and exc.errno == errno.EINVAL:
            raise BrokenPipeError(errno.EPIPE, "The output was closed") from exc
        raise


def _follow(run: RunningRun, masker: Masker) -> int:
    seen: set[tuple[str, str, str]] = set()
    waiting: set[str] = set()
    interrupted = False
    try:
        _say(f"Run {run.run_id} started")
        if run.start_note:
            _say(masker.mask_whole(run.start_note))
        while run.poll():
            _print_progress(_read_progress(run), seen, masker)
            _print_waiting(run, waiting, masker)
            try:
                run.wait(timeout=_PROGRESS_INTERVAL)
            except TimeoutError:
                continue
        state = run.wait()
    except KeyboardInterrupt:
        interrupted = True
        with _stopping():
            state = run.stop()
    except BrokenPipeError:
        with _stopping():
            try:
                run.stop()
            finally:
                run.wait()
        raise

    exit_code = {"passed": 0, "stopped": 130}.get(state, 1)
    try:
        progress = _read_progress(run)
        summary = _print_progress(progress, seen, masker, final=True)
        _say(f"Run {run.run_id} {state}{summary}")
        for note in end_notes(progress, EndNotes(run.end_note, run.backup_note)).lines():
            _say(masker.mask_whole(note))
    except OSError:
        # A closed terminal leaves nowhere to write; the run is already finalised and published.
        if not interrupted:
            raise
    return exit_code


def _print_waiting(run: RunningRun, shown: set[str], masker: Masker) -> None:
    now = read_waiting(run.files_dir, run.run_id)
    for case in now:
        if case.key in shown:
            continue
        case_id = f"{case.case_id}[{case.variant_id}]" if case.variant_id else case.case_id
        _say(
            masker.mask_whole(
                f"{case_id} waits for you: {case.blocker}. Finish it in the browser window, "
                "or answer it on the dashboard"
            )
        )
    shown.clear()
    shown.update(case.key for case in now)


def _read_progress(run: RunningRun) -> RunSnapshot | None:
    try:
        return run.progress()
    except OSError, sqlite3.Error:
        return None


def _print_progress(
    progress: RunSnapshot | None,
    seen: set[tuple[str, str, str]],
    masker: Masker,
    *,
    final: bool = False,
) -> str:
    if progress is None:
        return ". Publication: unavailable (run history could not be read)" if final else ""
    for case in progress.cases:
        if case.status in UNFINISHED:
            continue
        key = (case.case_id, case.variant_id, case.status)
        if key in seen:
            continue
        seen.add(key)
        case_id = f"{case.case_id}[{case.variant_id}]" if case.variant_id else case.case_id
        _say(masker.mask_whole(f"{case_id} {case.status}"))
    if not final:
        return ""
    counts = ", ".join(f"{count} {status}" for status, count in progress.counts)
    reason = f". {masker.mask_whole(progress.reason)}" if progress.reason else ""
    publication = f"Publication: {progress.publish_state}"
    if progress.publish_state != "published":
        publication += f" ({progress.publish_reason or 'No publication reason was recorded'})"
    return f" ({counts}){reason}. {masker.mask_whole(publication)}"


def _catalogue(root: Path) -> int:
    masker = project_masker(load_project(root))
    try:
        listing = collect_actions(root)
    except CatalogueError as exc:
        return _error(masker.mask_error(str(exc)))
    print(masker.mask_whole(listing), end="")
    return 0


def _check(root: Path, *, offer_fixes: bool = False) -> int:
    from sta_fw.setup_checks import run_checks, summarize_checks

    if offer_fixes and not sys.stdin.isatty():
        print("--fix requires a terminal on stdin. No fixes were run.", file=sys.stderr)
        offer_fixes = False
    try:
        project = load_project(root)
        folders = resolve_folders(project)
    except ConfigError as exc:
        results = [CheckResult("Configuration", "failed", str(exc))]
    except OSError:
        results = [CheckResult("Configuration", "failed", CONFIG_READ_ERROR)]
    else:
        results = run_checks(project, folders)
        if offer_fixes:
            results = _offer_setup_fixes(project, folders, results)

    for check in results:
        print(f"[{check.status.upper()}] {check.name}: {check.detail}")
        instruction = check.install.command if check.install is not None else check.fix
        if instruction:
            print(f"  {instruction}")
    print(summarize_checks(results))
    return int(any(check.status == "failed" for check in results))


def _offer_setup_fixes(
    project: Project, folders: Folders, results: list[CheckResult]
) -> list[CheckResult]:
    from sta_fw.setup_checks import run_checks

    offered: set[str] = set()
    refreshed = False
    while fix := next(
        (check.install for check in results if check.install and check.install.tool not in offered),
        None,
    ):
        offered.add(fix.tool)
        refreshed = False
        print(f"Install {fix.tool}: {fix.command}")
        try:
            answer = input("Run this? [y/N] ")
        except EOFError:
            break
        if answer.strip() == "y":
            error = run_install_fix(fix, project.root, lambda text: print(text, end="", flush=True))
            results = run_checks(project, folders)
            print(f"\n{install_outcome(fix, error, results)}")
            refreshed = True
    return results if refreshed else run_checks(project, folders)


if __name__ == "__main__":
    raise SystemExit(main())
