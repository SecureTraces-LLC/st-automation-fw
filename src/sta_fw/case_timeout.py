"""Per-case time limit enforcement using SIGALRM or an async thread exception."""

from __future__ import annotations

import contextlib
import ctypes
import hashlib
import os
import signal
import sys
import threading
import time
from collections.abc import Callable, Generator, Iterator
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from types import FrameType
from typing import ClassVar

import pytest
from _pytest.outcomes import Failed

from sta_fw.config import Project
from sta_fw.files import check_unlinked_path, unlinked_file, write_bytes_atomic, write_inside
from sta_fw.markers import CATALOGUE_ENTRY_KEY, timeout_marker_limit
from sta_fw.masking import MASKER_KEY
from sta_fw.records import CaseRecord, CaseStatus, FailurePhase, FailureRecord, case_record
from sta_fw.runs import RUN_KEY

DEFAULT_GRACE_SECONDS: float = 30.0
_PLUGIN_NAME = "sta_fw_case_timeout"
# How long the last resort may spend recording the case and flushing output before it exits.
LAST_RESORT_SECONDS: float = 5.0
# A client's own interval timer that came due during a case is delivered this soon after it.
_OVERDUE_TIMER_SECONDS = 1e-6
# A time-out lands at most once from the signal and once from the thread, so a disarm it cuts
# short completes by the third try.
_DISARM_ATTEMPTS = 3

type DisarmFunc = Callable[[], None]
type ArmFunc = Callable[[pytest.Item, float, str], DisarmFunc]
type ExitFunc = Callable[[int], object]
type SetAsyncExcFunc = Callable[[ctypes.c_ulong, object], int]
type ClockFunc = Callable[[], float]

_DEADLINE_KEY: pytest.StashKey[float] = pytest.StashKey()


@dataclass
class _Phase:
    item: pytest.Item
    name: FailurePhase
    message: str
    # When this phase's limit runs out, by the plugin's clock.
    deadline: float


# pytest.fail's exception is a BaseException, so broad `except Exception` handlers and eventually()
# retries in a case cannot swallow the limit. pytest also treats it as an outcome inside a
# fixture: any other BaseException leaves the fixture half set up and breaks the next case.
class CaseTimedOut(Failed):
    """Raised when a test case runs past the project's case_timeout."""

    default_message: ClassVar[str] = "Case timed out"

    def __init__(self, message: str | None = None) -> None:
        super().__init__(self.default_message if message is None else message)


def format_duration(limit: timedelta) -> str:
    total = limit.total_seconds()
    if total <= 0:
        raise ValueError("duration must be greater than zero")
    if total.is_integer():
        secs = int(total)
        if secs % 3600 == 0:
            return f"{secs // 3600}h"
        if secs % 60 == 0:
            return f"{secs // 60}m"
        return f"{secs}s"
    return f"{total:g}s"


def _timeout_marker_relative(nodeid: str) -> Path:
    digest = hashlib.sha256(nodeid.encode("utf-8")).hexdigest()[:16]
    return Path("timed-out") / digest


def timeout_marker_path(files_dir: Path, nodeid: str) -> Path:
    return files_dir / _timeout_marker_relative(nodeid)


def _write_timeout_marker(files_dir: Path, nodeid: str) -> None:
    marker = timeout_marker_path(files_dir, nodeid)
    # A linked folder or marker would let the marker land elsewhere, even inside the files folder.
    check_unlinked_path(files_dir, marker)
    write_inside(marker, files_dir, lambda path: write_bytes_atomic(path, b""))


def _has_timeout_marker(files_dir: Path, nodeid: str) -> bool:
    try:
        unlinked_file(files_dir, _timeout_marker_relative(nodeid))
    except OSError:
        return False
    return True


def _send_async_exception(
    thread_ident: int,
    exc_type: type[BaseException],
    *,
    set_async_exc: SetAsyncExcFunc | None = None,
) -> int:
    api: SetAsyncExcFunc = (
        ctypes.pythonapi.PyThreadState_SetAsyncExc if set_async_exc is None else set_async_exc
    )
    raw: object = api(ctypes.c_ulong(thread_ident), ctypes.py_object(exc_type))
    affected = raw if isinstance(raw, int) else 0
    if affected != 1:
        # CPython's C API requires undoing with NULL when more than one thread state matched.
        api(ctypes.c_ulong(thread_ident), ctypes.c_void_p(0))
    return affected


def _flush_streams() -> None:
    for stream in (sys.stdout, sys.stderr):
        with contextlib.suppress(Exception):
            stream.flush()


def _build_timeout_record(item: pytest.Item, message: str, phase: FailurePhase) -> CaseRecord:
    existing = case_record(item)
    masker = item.config.stash.get(MASKER_KEY, None)
    masked_message = message if masker is None else masker.mask_error(message)
    # The same statuses pytest's reports give: a setup or teardown failure is an "error".
    failed_status: CaseStatus = (
        "failed" if phase == "case" and existing.status != "error" else "error"
    )
    return CaseRecord(
        steps=list(existing.steps),
        failures=[*existing.failures, FailureRecord(phase=phase, message=masked_message)],
        status=failed_status,
        traces=list(existing.traces),
    )


def _record_last_resort(item: pytest.Item, message: str, phase: FailurePhase) -> None:
    with contextlib.suppress(Exception):
        run_ctx = item.config.stash.get(RUN_KEY, None)
        if run_ctx is not None:
            _write_timeout_marker(run_ctx.files_dir, item.nodeid)
    with contextlib.suppress(Exception):
        record = _build_timeout_record(item, message, phase)
        item.ihook.sta_fw_case_finished(item=item, record=record)


def _exit_after_last_resort(
    item: pytest.Item | None, message: str, phase: FailurePhase, exit_func: ExitFunc
) -> None:
    exiting = threading.Lock()

    def _exit_once() -> None:
        if exiting.acquire(blocking=False):
            exit_func(1)

    # A database that stays busy or an output pipe nobody reads must not keep the stuck worker
    # alive: past the bound, the exit happens from this timer's thread.
    deadline = threading.Timer(LAST_RESORT_SECONDS, _exit_once)
    deadline.daemon = True
    try:
        with contextlib.suppress(RuntimeError):
            deadline.start()
        if item is not None:
            _record_last_resort(item, message, phase)
        _flush_streams()
    finally:
        deadline.cancel()
        _exit_once()


def _arm_sigalrm_timeout(
    limit_seconds: float, message: str, *, clock: ClockFunc = time.monotonic
) -> DisarmFunc:
    if sys.platform == "win32":
        raise RuntimeError("SIGALRM is not available on Windows")
    armed = True

    def _handle_alarm(_signum: int, _frame: FrameType | None) -> None:
        if armed:
            raise CaseTimedOut(message)

    previous_handler = signal.signal(signal.SIGALRM, _handle_alarm)
    armed_at = clock()
    try:
        previous_delay, previous_interval = signal.setitimer(signal.ITIMER_REAL, limit_seconds)
    except BaseException:
        signal.signal(signal.SIGALRM, previous_handler)
        raise

    def _disarm() -> None:
        nonlocal armed
        armed = False
        try:
            signal.setitimer(signal.ITIMER_REAL, 0.0)
        finally:
            signal.signal(signal.SIGALRM, previous_handler)
            if previous_delay > 0:
                # The client's own timer kept running in the meantime; one that came due during
                # the case goes off at once.
                left = previous_delay - (clock() - armed_at)
                signal.setitimer(
                    signal.ITIMER_REAL, max(left, _OVERDUE_TIMER_SECONDS), previous_interval
                )

    return _disarm


def arm_thread_timeout(
    limit_seconds: float,
    message: str,
    *,
    item: pytest.Item | None = None,
    thread_ident: int | None = None,
    grace_seconds: float = DEFAULT_GRACE_SECONDS,
    exit_func: ExitFunc = os._exit,
    set_async_exc: SetAsyncExcFunc | None = None,
    phase: FailurePhase = "case",
    raise_in_thread: bool = True,
) -> DisarmFunc:
    """Raises CaseTimedOut in the thread after `limit_seconds` (unless `raise_in_thread` is off,
    when a signal does that) and, if it is still stuck `grace_seconds` later, records the case and
    ends the process."""
    target_ident = threading.get_ident() if thread_ident is None else thread_ident
    lock = threading.Lock()
    disarmed = False
    CaseTimedOut.default_message = message

    def _on_grace_expired() -> None:
        # Held until the process exits, so a disarm that comes later cannot let this worker go
        # on to the next case while the last resort records this one.
        with lock:
            if not disarmed:
                _exit_after_last_resort(item, message, phase, exit_func)

    def _on_timeout() -> None:
        with lock:
            if not disarmed:
                CaseTimedOut.default_message = message
                _send_async_exception(target_ident, CaseTimedOut, set_async_exc=set_async_exc)

    timers = [threading.Timer(limit_seconds + grace_seconds, _on_grace_expired)]
    if raise_in_thread:
        timers.append(threading.Timer(limit_seconds, _on_timeout))
    try:
        for timer in timers:
            timer.daemon = True
            timer.start()
    except BaseException:
        for timer in timers:
            timer.cancel()
        raise

    def _disarm() -> None:
        nonlocal disarmed
        with lock:
            disarmed = True
            for timer in timers:
                timer.cancel()

    return _disarm


class _CaseTimeoutPlugin:
    def __init__(
        self,
        limit: timedelta,
        *,
        grace_seconds: float = DEFAULT_GRACE_SECONDS,
        exit_func: ExitFunc = os._exit,
        arm_func: ArmFunc | None = None,
        clock: ClockFunc = time.monotonic,
    ) -> None:
        self._limit = limit
        self._grace_seconds = grace_seconds
        self._exit_func = exit_func
        self._arm_func = arm_func
        self._clock = clock
        # The current phase's disarm until it has completed.
        self._armed: DisarmFunc | None = None
        self._phase: _Phase | None = None

    def _item_limit(self, item: pytest.Item) -> timedelta:
        own = timeout_marker_limit(item)
        return self._limit if own is None else own

    def _arm(
        self, item: pytest.Item, seconds: float, message: str, phase: FailurePhase
    ) -> DisarmFunc:
        if self._arm_func is not None:
            return self._arm_func(item, seconds, message)

        def _arm_thread(*, raise_in_thread: bool) -> DisarmFunc:
            return arm_thread_timeout(
                seconds,
                message,
                item=item,
                grace_seconds=self._grace_seconds,
                exit_func=self._exit_func,
                phase=phase,
                raise_in_thread=raise_in_thread,
            )

        if (
            sys.platform != "win32"
            and threading.current_thread() is threading.main_thread()
            and hasattr(signal, "SIGALRM")
            and hasattr(signal, "ITIMER_REAL")
            and hasattr(signal, "setitimer")
        ):
            # A signal handler runs only between bytecodes, so code stuck in native code needs
            # the thread's last resort as well.
            try:
                disarm_signal = _arm_sigalrm_timeout(seconds, message)
            except Exception:
                return _arm_thread(raise_in_thread=True)
            try:
                disarm_last_resort = _arm_thread(raise_in_thread=False)
            except BaseException:
                disarm_signal()
                raise

            def _disarm_both() -> None:
                try:
                    disarm_last_resort()
                finally:
                    disarm_signal()

            return _disarm_both
        return _arm_thread(raise_in_thread=True)

    def _disarm_current(self) -> None:
        # The time-out can land inside the disarm, just before it takes effect; the phase has
        # ended by then, so its own outcome stands and the disarm is tried again. A last resort
        # left armed would end this worker during a later case.
        for _ in range(_DISARM_ATTEMPTS):
            disarm = self._armed
            if disarm is None:
                return
            try:
                # CaseTimedOut is a BaseException, so only it gets past the suppress.
                with contextlib.suppress(Exception):
                    disarm()
            except CaseTimedOut:
                continue
            self._armed = None
            return

    def _run_phase(self, item: pytest.Item, phase: FailurePhase) -> Generator[None, object, object]:
        self._disarm_current()
        limit = self._item_limit(item)
        message = f"Case timed out after {format_duration(limit)}"
        if phase == "teardown":
            # Teardown always runs, with a budget of its own: what the case left over could be a
            # fraction of a second, and a clean-up cut short leaves fixtures set up and test data
            # behind in the app. The full limit, as for a case that timed out, so a hung clean-up
            # still cannot stall the run.
            seconds = limit.total_seconds()
        else:
            deadline = item.stash.setdefault(_DEADLINE_KEY, self._clock() + limit.total_seconds())
            seconds = deadline - self._clock()
            if seconds <= 0:
                raise CaseTimedOut(message)
        self._phase = _Phase(item, phase, message, self._clock() + seconds)
        arm_failure: str | None = None
        try:
            self._armed = self._arm(item, seconds, message, phase)
        except Exception as exc:
            arm_failure = f"The case time limit could not be started ({type(exc).__name__})"
            # Without a limit the phase could stall the run; teardown still runs first.
            if phase != "teardown":
                pytest.fail(arm_failure, pytrace=False)
        try:
            result = yield
        finally:
            self._phase = None
            self._disarm_current()
        if arm_failure is not None:
            pytest.fail(arm_failure, pytrace=False)
        return result

    @contextlib.contextmanager
    def paused(self, item: pytest.Item) -> Iterator[None]:
        """Stops the clock of `item`'s current phase while a person finishes a step for it."""
        current = self._phase
        if current is None or current.item is not item or self._armed is None:
            yield
            return
        self._disarm_current()
        started = self._clock()
        try:
            yield
        finally:
            waited = self._clock() - started
            current.deadline += waited
            if current.name != "teardown" and _DEADLINE_KEY in item.stash:
                item.stash[_DEADLINE_KEY] += waited
            if self._phase is current:
                seconds = max(current.deadline - self._clock(), _OVERDUE_TIMER_SECONDS)
                try:
                    self._armed = self._arm(item, seconds, current.message, current.name)
                except Exception as exc:
                    detail = type(exc).__name__
                    pytest.fail(
                        f"The case time limit could not be started again ({detail})",
                        pytrace=False,
                    )

    # The timer runs only inside the setup, call and teardown phases, where pytest reports an
    # exception as the case's outcome; outside them it would end the session.
    @pytest.hookimpl(tryfirst=True)
    def pytest_runtest_protocol(self, item: pytest.Item) -> None:
        item.stash[_DEADLINE_KEY] = self._clock() + self._item_limit(item).total_seconds()

    @pytest.hookimpl(wrapper=True, tryfirst=True)
    def pytest_runtest_setup(self, item: pytest.Item) -> Generator[None, object, object]:
        run_ctx = item.config.stash.get(RUN_KEY, None)
        if run_ctx is not None and _has_timeout_marker(run_ctx.files_dir, item.nodeid):
            # The worker that ended recorded this case; without its catalogue entry the run
            # recorder leaves that record as it is instead of replacing it with this retry's.
            with contextlib.suppress(KeyError):
                del item.stash[CATALOGUE_ENTRY_KEY]
            limit_text = format_duration(self._item_limit(item))
            raise CaseTimedOut(f"Case timed out after {limit_text} in an earlier attempt")
        return (yield from self._run_phase(item, "setup"))

    @pytest.hookimpl(wrapper=True, tryfirst=True)
    def pytest_runtest_call(self, item: pytest.Item) -> Generator[None, object, object]:
        return (yield from self._run_phase(item, "case"))

    @pytest.hookimpl(wrapper=True, tryfirst=True)
    def pytest_runtest_teardown(self, item: pytest.Item) -> Generator[None, object, object]:
        return (yield from self._run_phase(item, "teardown"))

    def pytest_runtest_logfinish(self, nodeid: str, location: tuple[str, int | None, str]) -> None:
        self._disarm_current()


def case_time_paused(item: pytest.Item | None) -> contextlib.AbstractContextManager[None]:
    """Stops the case time limit of `item` while a person finishes a step for it; has no effect
    outside a phase the limit watches."""
    plugin = None if item is None else item.config.pluginmanager.get_plugin(_PLUGIN_NAME)
    if item is None or not isinstance(plugin, _CaseTimeoutPlugin):
        return contextlib.nullcontext()
    return plugin.paused(item)


def configure_case_timeout(config: pytest.Config, project: Project) -> None:
    if not config.pluginmanager.has_plugin(_PLUGIN_NAME):
        config.pluginmanager.register(
            _CaseTimeoutPlugin(project.settings.case_timeout),
            name=_PLUGIN_NAME,
        )
