from __future__ import annotations

import contextlib
import ctypes
import hashlib
import signal
import sys
import threading
from collections.abc import Callable, Generator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import cast

import pytest

from sta_fw import case_timeout
from sta_fw.case_timeout import (
    CaseTimedOut,
    _arm_sigalrm_timeout,
    _CaseTimeoutPlugin,
    _send_async_exception,
    arm_thread_timeout,
    case_time_paused,
    format_duration,
    timeout_marker_path,
)
from sta_fw.markers import CATALOGUE_ENTRY_KEY, CatalogueEntry
from sta_fw.records import CaseRecord, FailurePhase, FailureRecord, StepRecord, case_record
from sta_fw.runs import RUN_KEY, RunContext


class _FakeItemHook:
    def __init__(self) -> None:
        self.case_finished: list[tuple[pytest.Item, CaseRecord]] = []

    def sta_fw_case_finished(self, *, item: pytest.Item, record: CaseRecord) -> None:
        self.case_finished.append((item, record))


@dataclass
class _FakeConfig:
    stash: pytest.Stash = field(default_factory=pytest.Stash)


class _FakeItem:
    def __init__(
        self,
        *,
        nodeid: str = "workflows/sales/orders/test_orders.py::test_timeout",
        files_dir: Path | None = None,
        marks: tuple[pytest.Mark, ...] = (),
    ) -> None:
        self.nodeid = nodeid
        self._marks = marks
        self.name = nodeid.rsplit("::", 1)[-1]
        self.stash = pytest.Stash()
        self.config = _FakeConfig()
        self.ihook = _FakeItemHook()
        if files_dir is not None:
            self.config.stash[RUN_KEY] = RunContext(
                run_id="20261217T100000Z_TEST_abc123",
                files_dir=files_dir,
            )

    def get_closest_marker(self, name: str) -> pytest.Mark | None:
        return next((mark for mark in self._marks if mark.name == name), None)

    def as_item(self) -> pytest.Item:
        return cast(pytest.Item, self)


@dataclass(frozen=True)
class _FakeMark:
    name: str
    args: tuple[object, ...]
    kwargs: dict[str, object] = field(default_factory=dict)


def _timeout_mark(*args: object, **kwargs: object) -> pytest.Mark:
    # The repo's strict markers do not list `timeout`; only projects register it.
    return cast(pytest.Mark, _FakeMark("timeout", args, kwargs))


class _FakeClock:
    def __init__(self, now: float) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


class _ArmRecorder:
    def __init__(self) -> None:
        self.armed: list[tuple[float, str]] = []
        self.disarmed = 0

    def __call__(self, _item: pytest.Item, seconds: float, message: str) -> Callable[[], None]:
        self.armed.append((seconds, message))

        def _disarm() -> None:
            self.disarmed += 1

        return _disarm


def _finish(gen: Generator[None, object, object], result: object = None) -> object:
    with pytest.raises(StopIteration) as stop_info:
        gen.send(result)
    return stop_info.value.value


@pytest.mark.parametrize(
    ("limit", "expected"),
    [
        (timedelta(seconds=1), "1s"),
        (timedelta(seconds=45), "45s"),
        (timedelta(seconds=90), "90s"),
        (timedelta(minutes=1), "1m"),
        (timedelta(minutes=15), "15m"),
        (timedelta(minutes=90), "90m"),
        (timedelta(hours=1), "1h"),
        (timedelta(hours=2), "2h"),
        (timedelta(milliseconds=250), "0.25s"),
    ],
    ids=[
        "1s",
        "45s",
        "90s",
        "1m",
        "15m",
        "90m",
        "1h",
        "2h",
        "fractional-seconds",
    ],
)
def test_format_duration_seconds_minutes_and_hours(limit: timedelta, expected: str) -> None:
    assert format_duration(limit) == expected


@pytest.mark.parametrize(
    "bad_limit",
    [timedelta(0), timedelta(seconds=-5)],
    ids=["zero", "negative"],
)
def test_format_duration_rejects_non_positive(bad_limit: timedelta) -> None:
    with pytest.raises(ValueError, match="greater than zero"):
        format_duration(bad_limit)


def test_case_timed_out_escapes_except_exception_and_has_its_messages() -> None:
    assert issubclass(CaseTimedOut, pytest.fail.Exception)
    assert not issubclass(CaseTimedOut, Exception)
    explicit = CaseTimedOut("Case timed out after 90s")
    assert str(explicit) == "Case timed out after 90s"

    previous = CaseTimedOut.default_message
    try:
        CaseTimedOut.default_message = "Case timed out after 15m"
        assert str(CaseTimedOut()) == "Case timed out after 15m"
    finally:
        CaseTimedOut.default_message = previous


def test_thread_timeout_raises_case_timed_out_in_looping_thread() -> None:
    caught: list[BaseException] = []
    exit_codes: list[int] = []
    stop = threading.Event()
    started = threading.Event()

    def _worker() -> None:
        disarm = arm_thread_timeout(
            0.05,
            "Case timed out after 15m",
            grace_seconds=30.0,
            exit_func=exit_codes.append,
        )
        try:
            started.set()
            while not stop.is_set():
                pass
        except BaseException as exc:
            caught.append(exc)
        finally:
            disarm()

    thread = threading.Thread(target=_worker)
    thread.start()
    try:
        assert started.wait(timeout=5.0)
        thread.join(timeout=5.0)
        assert not thread.is_alive()
    finally:
        stop.set()
        thread.join(timeout=5.0)

    assert len(caught) == 1
    assert isinstance(caught[0], CaseTimedOut)
    assert str(caught[0]) == "Case timed out after 15m"
    assert exit_codes == []


def test_thread_timeout_disarm_before_expiry_raises_nothing() -> None:
    caught: list[BaseException] = []
    exit_codes: list[int] = []
    release = threading.Event()

    def _worker() -> None:
        disarm = arm_thread_timeout(
            0.04,
            "Case timed out after 1s",
            grace_seconds=0.04,
            exit_func=exit_codes.append,
        )
        try:
            disarm()
            release.wait(timeout=0.15)
        except BaseException as exc:
            caught.append(exc)

    thread = threading.Thread(target=_worker)
    thread.start()
    thread.join(timeout=5.0)
    assert not thread.is_alive()
    assert caught == []
    assert exit_codes == []


def test_thread_timeout_last_resort_writes_marker_records_failure_and_exits(
    tmp_path: Path,
) -> None:
    nodeid = "workflows/sales/orders/test_stuck.py::test_stuck_in_c"
    fake_item = _FakeItem(nodeid=nodeid, files_dir=tmp_path)
    existing_step = StepRecord(
        order=1,
        title="Open checkout",
        start=datetime(2026, 12, 17, 10, 0, 0, tzinfo=UTC),
        end=datetime(2026, 12, 17, 10, 0, 1, tzinfo=UTC),
        status="passed",
    )
    case_record(fake_item.as_item()).steps.append(existing_step)

    exit_codes: list[int] = []
    exit_called = threading.Event()

    def _fake_exit(code: int) -> None:
        exit_codes.append(code)
        exit_called.set()

    def _worker() -> None:
        disarm = arm_thread_timeout(
            0.02,
            "Case timed out after 2s",
            item=fake_item.as_item(),
            grace_seconds=0.03,
            exit_func=_fake_exit,
        )
        try:
            while not exit_called.is_set():
                with contextlib.suppress(CaseTimedOut):
                    exit_called.wait(timeout=0.5)
        finally:
            disarm()

    thread = threading.Thread(target=_worker)
    thread.start()
    try:
        assert exit_called.wait(timeout=5.0)
    finally:
        exit_called.set()
        thread.join(timeout=5.0)
    assert not thread.is_alive()

    assert exit_codes == [1]
    expected_digest = hashlib.sha256(nodeid.encode("utf-8")).hexdigest()[:16]
    marker = tmp_path / "timed-out" / expected_digest
    assert marker == timeout_marker_path(tmp_path, nodeid)
    assert marker.is_file()

    assert len(fake_item.ihook.case_finished) == 1
    recorded_item, recorded = fake_item.ihook.case_finished[0]
    assert recorded_item is fake_item.as_item()
    assert recorded.status == "failed"
    assert recorded.failures == [
        FailureRecord(phase="case", message="Case timed out after 2s"),
    ]
    assert recorded.steps == [existing_step]


@pytest.mark.parametrize("return_count", [0, 2], ids=["zero-threads", "multiple-threads"])
def test_send_async_exception_undoes_with_null_when_count_is_not_one(return_count: int) -> None:
    calls: list[tuple[int, object]] = []

    def _fake_c_api(tid: ctypes.c_ulong, exc: object) -> int:
        calls.append((tid.value, exc))
        return return_count if len(calls) == 1 else 0

    result = _send_async_exception(12345, CaseTimedOut, set_async_exc=_fake_c_api)

    assert result == return_count
    assert len(calls) == 2
    first_tid, first_exc = calls[0]
    second_tid, second_exc = calls[1]
    assert first_tid == 12345
    assert isinstance(first_exc, ctypes.py_object)
    assert first_exc.value is CaseTimedOut
    assert second_tid == 12345
    assert isinstance(second_exc, ctypes.c_void_p)
    assert second_exc.value is None


def test_marker_file_fails_setup_at_once_with_earlier_attempt_message(tmp_path: Path) -> None:
    nodeid = "workflows/sales/orders/test_orders.py::test_hung"
    fake_item = _FakeItem(nodeid=nodeid, files_dir=tmp_path)
    # The recorder records only items with a catalogue entry.
    fake_item.stash[CATALOGUE_ENTRY_KEY] = cast(CatalogueEntry, object())
    marker = timeout_marker_path(tmp_path, nodeid)
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_bytes(b"")

    plugin = _CaseTimeoutPlugin(timedelta(minutes=15))

    with pytest.raises(
        CaseTimedOut,
        match=r"^Case timed out after 15m in an earlier attempt$",
    ):
        next(plugin.pytest_runtest_setup(fake_item.as_item()))
    # The retry leaves the record the ended worker saved instead of replacing it.
    assert CATALOGUE_ENTRY_KEY not in fake_item.stash

    other_item = _FakeItem(
        nodeid="workflows/sales/orders/test_orders.py::test_other",
        files_dir=tmp_path,
    )
    gen = plugin.pytest_runtest_setup(other_item.as_item())
    next(gen)
    _finish(gen)


def _broken_arm(_item: pytest.Item, _seconds: float, _message: str) -> Callable[[], None]:
    raise RuntimeError("arm failed")


def test_a_limit_that_cannot_start_fails_the_case_before_it_runs(tmp_path: Path) -> None:
    fake_item = _FakeItem(files_dir=tmp_path)
    plugin = _CaseTimeoutPlugin(timedelta(seconds=5), arm_func=_broken_arm)

    with pytest.raises(
        pytest.fail.Exception, match=r"^The case time limit could not be started \(RuntimeError\)$"
    ):
        next(plugin.pytest_runtest_call(fake_item.as_item()))


def test_a_limit_that_cannot_start_lets_teardown_run_then_fails_it(tmp_path: Path) -> None:
    fake_item = _FakeItem(files_dir=tmp_path)
    plugin = _CaseTimeoutPlugin(timedelta(seconds=5), arm_func=_broken_arm)

    gen = plugin.pytest_runtest_teardown(fake_item.as_item())
    next(gen)
    with pytest.raises(pytest.fail.Exception, match="could not be started"):
        gen.send(None)


def test_disarm_failures_never_hide_case_outcome(tmp_path: Path) -> None:
    fake_item = _FakeItem(files_dir=tmp_path)

    def _broken_disarm() -> None:
        raise RuntimeError("disarm failed")

    disarm_plugin = _CaseTimeoutPlugin(
        timedelta(seconds=5),
        arm_func=lambda _item, _seconds, _message: _broken_disarm,
    )
    gen2 = disarm_plugin.pytest_runtest_call(fake_item.as_item())
    next(gen2)
    with pytest.raises(ValueError, match="original case failure"):
        gen2.throw(ValueError("original case failure"))


def test_setup_and_the_body_share_one_deadline_set_when_the_protocol_starts() -> None:
    clock = _FakeClock(100.0)
    arm = _ArmRecorder()
    plugin = _CaseTimeoutPlugin(timedelta(seconds=10), arm_func=arm, clock=clock)
    item = _FakeItem().as_item()

    plugin.pytest_runtest_protocol(item)
    for now, phase in (
        (103.0, plugin.pytest_runtest_setup(item)),
        (105.0, plugin.pytest_runtest_call(item)),
        (108.0, plugin.pytest_runtest_teardown(item)),
    ):
        clock.now = now
        next(phase)
        assert arm.disarmed == len(arm.armed) - 1
        _finish(phase)
        assert arm.disarmed == len(arm.armed)

    # Teardown has a budget of its own: the full limit, not what the case left over.
    assert arm.armed == [
        (7.0, "Case timed out after 10s"),
        (5.0, "Case timed out after 10s"),
        (10.0, "Case timed out after 10s"),
    ]


def test_time_spent_between_phases_counts_and_no_time_left_fails_the_phase_at_once() -> None:
    clock = _FakeClock(0.0)
    arm = _ArmRecorder()
    plugin = _CaseTimeoutPlugin(timedelta(seconds=10), arm_func=arm, clock=clock)
    item = _FakeItem().as_item()

    plugin.pytest_runtest_protocol(item)
    clock.now = 10.0
    with pytest.raises(CaseTimedOut, match=r"^Case timed out after 10s$"):
        next(plugin.pytest_runtest_setup(item))
    clock.now = 12.5
    with pytest.raises(CaseTimedOut, match=r"^Case timed out after 10s$"):
        next(plugin.pytest_runtest_call(item))
    assert arm.armed == []


@pytest.mark.parametrize(
    "teardown_starts_at",
    [1.0, 9.9, 10.0, 25.0],
    ids=["early", "near-the-limit", "at-the-limit", "past-the-limit"],
)
def test_teardown_always_runs_with_the_full_case_limit(teardown_starts_at: float) -> None:
    # Skipping or shortening teardown would leave fixtures set up and test data behind in the app;
    # a case that passed just inside its limit gets the same clean-up as one that timed out.
    clock = _FakeClock(0.0)
    arm = _ArmRecorder()
    plugin = _CaseTimeoutPlugin(timedelta(seconds=10), arm_func=arm, clock=clock)
    item = _FakeItem().as_item()

    plugin.pytest_runtest_protocol(item)
    clock.now = teardown_starts_at
    teardown = plugin.pytest_runtest_teardown(item)
    next(teardown)
    _finish(teardown)

    assert arm.armed == [(10.0, "Case timed out after 10s")]
    assert arm.disarmed == 1


def test_each_protocol_start_sets_a_fresh_deadline() -> None:
    clock = _FakeClock(0.0)
    arm = _ArmRecorder()
    plugin = _CaseTimeoutPlugin(timedelta(seconds=10), arm_func=arm, clock=clock)
    item = _FakeItem().as_item()

    plugin.pytest_runtest_protocol(item)
    clock.now = 50.0
    plugin.pytest_runtest_protocol(item)
    clock.now = 51.0
    setup = plugin.pytest_runtest_setup(item)
    next(setup)
    _finish(setup)

    assert arm.armed == [(9.0, "Case timed out after 10s")]


@pytest.mark.parametrize(
    ("marks", "expected_remaining", "expected_message"),
    [
        ((_timeout_mark(2),), 1.5, "Case timed out after 2s"),
        ((_timeout_mark(0.75),), 0.25, "Case timed out after 0.75s"),
        ((_timeout_mark(120),), 119.5, "Case timed out after 2m"),
        ((), 9.5, "Case timed out after 10s"),
    ],
    ids=["shorter-int", "shorter-float", "longer", "no-marker"],
)
def test_timeout_marker_sets_the_case_limit_and_message(
    marks: tuple[pytest.Mark, ...], expected_remaining: float, expected_message: str
) -> None:
    clock = _FakeClock(0.0)
    arm = _ArmRecorder()
    plugin = _CaseTimeoutPlugin(timedelta(seconds=10), arm_func=arm, clock=clock)
    item = _FakeItem(marks=marks).as_item()

    plugin.pytest_runtest_protocol(item)
    clock.now = 0.5
    call = plugin.pytest_runtest_call(item)
    next(call)
    _finish(call)

    assert arm.armed == [(expected_remaining, expected_message)]


def test_earlier_attempt_message_uses_the_case_own_limit(tmp_path: Path) -> None:
    nodeid = "workflows/sales/orders/test_orders.py::test_hung"
    item = _FakeItem(nodeid=nodeid, files_dir=tmp_path, marks=(_timeout_mark(2),))
    marker = timeout_marker_path(tmp_path, nodeid)
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_bytes(b"")
    plugin = _CaseTimeoutPlugin(timedelta(minutes=15))

    with pytest.raises(CaseTimedOut, match=r"^Case timed out after 2s in an earlier attempt$"):
        next(plugin.pytest_runtest_setup(item.as_item()))


def _arm_with_blocking_exit(
    exit_started: threading.Event, release_exit: threading.Event, events: list[str]
) -> Callable[[], None]:
    def _blocking_exit(code: int) -> None:
        events.append(f"exit-start {code}")
        exit_started.set()
        release_exit.wait(timeout=10.0)
        events.append("exit-end")

    return arm_thread_timeout(
        0.01,
        "Case timed out after 1s",
        thread_ident=threading.get_ident(),
        grace_seconds=0.01,
        exit_func=_blocking_exit,
        set_async_exc=lambda _tid, _exc: 1,
    )


def test_disarm_after_grace_expiry_blocks_until_the_exit_finishes() -> None:
    events: list[str] = []
    exit_started = threading.Event()
    release_exit = threading.Event()
    disarm = _arm_with_blocking_exit(exit_started, release_exit, events)
    try:
        assert exit_started.wait(timeout=5.0)

        def _late_disarm() -> None:
            disarm()
            events.append("disarm-done")

        disarmer = threading.Thread(target=_late_disarm)
        disarmer.start()
        disarmer.join(timeout=0.3)
        assert disarmer.is_alive()
        assert events == ["exit-start 1"]
    finally:
        release_exit.set()
    disarmer.join(timeout=5.0)
    assert not disarmer.is_alive()
    assert events == ["exit-start 1", "exit-end", "disarm-done"]


def test_disarm_that_wins_first_prevents_the_last_resort() -> None:
    exit_codes: list[int] = []
    timeout_sent = threading.Event()

    def _fake_set_async_exc(_tid: ctypes.c_ulong, _exc: object) -> int:
        timeout_sent.set()
        return 1

    disarm = arm_thread_timeout(
        0.01,
        "Case timed out after 1s",
        thread_ident=threading.get_ident(),
        grace_seconds=0.2,
        exit_func=exit_codes.append,
        set_async_exc=_fake_set_async_exc,
    )
    assert timeout_sent.wait(timeout=5.0)
    disarm()
    threading.Event().wait(0.4)

    assert exit_codes == []


@pytest.mark.parametrize(
    ("phase", "status"),
    [("setup", "error"), ("case", "failed"), ("teardown", "error")],
    ids=["setup", "case", "teardown"],
)
def test_last_resort_records_the_phase_the_case_was_stuck_in(
    tmp_path: Path, phase: FailurePhase, status: str
) -> None:
    fake_item = _FakeItem(files_dir=tmp_path)
    exited = threading.Event()

    disarm = arm_thread_timeout(
        0.01,
        "Case timed out after 1s",
        item=fake_item.as_item(),
        thread_ident=threading.get_ident(),
        grace_seconds=0.01,
        exit_func=lambda _code: exited.set(),
        set_async_exc=lambda _tid, _exc: 1,
        phase=phase,
    )
    try:
        assert exited.wait(timeout=5.0)
    finally:
        disarm()

    ((_item, recorded),) = fake_item.ihook.case_finished
    assert recorded.status == status
    assert recorded.failures == [FailureRecord(phase=phase, message="Case timed out after 1s")]


def test_last_resort_exits_when_recording_the_case_hangs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(case_timeout, "LAST_RESORT_SECONDS", 0.05)
    fake_item = _FakeItem(files_dir=tmp_path)
    release_record = threading.Event()
    exit_codes: list[int] = []
    exited = threading.Event()

    def _hanging_record(*, item: pytest.Item, record: CaseRecord) -> None:
        release_record.wait(timeout=30.0)

    def _exit(code: int) -> None:
        exit_codes.append(code)
        exited.set()

    fake_item.ihook.sta_fw_case_finished = _hanging_record  # type: ignore[method-assign]
    disarm = arm_thread_timeout(
        0.01,
        "Case timed out after 1s",
        item=fake_item.as_item(),
        thread_ident=threading.get_ident(),
        grace_seconds=0.01,
        exit_func=_exit,
        set_async_exc=lambda _tid, _exc: 1,
    )
    try:
        assert exited.wait(timeout=5.0)
        assert not release_record.is_set()
    finally:
        release_record.set()
    disarm()
    assert exit_codes == [1]


def _requires_main_thread_signals() -> None:
    if sys.platform == "win32" or threading.current_thread() is not threading.main_thread():
        pytest.skip("SIGALRM is delivered only to the main thread on Linux and macOS")


def test_signal_path_also_ends_a_case_whose_timeout_signal_has_no_effect(tmp_path: Path) -> None:
    _requires_main_thread_signals()
    fake_item = _FakeItem(files_dir=tmp_path)
    exited = threading.Event()
    plugin = _CaseTimeoutPlugin(
        timedelta(milliseconds=20), grace_seconds=0.02, exit_func=lambda _code: exited.set()
    )

    gen = plugin.pytest_runtest_call(fake_item.as_item())
    next(gen)
    try:
        # Stands in for native code that never returns to Python, where the signal's
        # exception never arrives.
        deadline = threading.Event()
        timer = threading.Timer(5.0, deadline.set)
        timer.start()
        while not exited.is_set() and not deadline.is_set():
            with contextlib.suppress(CaseTimedOut):
                exited.wait(timeout=0.01)
        timer.cancel()
    finally:
        with contextlib.suppress(CaseTimedOut, StopIteration):
            gen.send(None)
    assert exited.is_set()
    ((_item, recorded),) = fake_item.ihook.case_finished
    assert recorded.failures[-1].phase == "case"


def test_signal_arm_failure_falls_back_to_the_thread_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _requires_main_thread_signals()
    armed: list[bool] = []

    def _broken_signal(_seconds: float, _message: str) -> Callable[[], None]:
        raise OSError("setitimer failed")

    def _thread_limit(
        _seconds: float, _message: str, *, raise_in_thread: bool, **_kwargs: object
    ) -> Callable[[], None]:
        armed.append(raise_in_thread)
        return lambda: None

    monkeypatch.setattr(case_timeout, "_arm_sigalrm_timeout", _broken_signal)
    monkeypatch.setattr(case_timeout, "arm_thread_timeout", _thread_limit)
    plugin = _CaseTimeoutPlugin(timedelta(seconds=5))

    gen = plugin.pytest_runtest_call(_FakeItem(files_dir=tmp_path).as_item())
    next(gen)
    assert _finish(gen, "case-result") == "case-result"
    assert armed == [True]


@pytest.mark.parametrize(
    ("client_delay", "client_interval"),
    [(100.0, 0.0), (100.0, 250.0)],
    ids=["one-shot", "repeating"],
)
def test_a_client_interval_timer_keeps_its_remaining_time_after_the_case(
    client_delay: float, client_interval: float
) -> None:
    _requires_main_thread_signals()
    if sys.platform == "win32":
        return
    clock = _FakeClock(1000.0)
    original_handler = signal.signal(signal.SIGALRM, lambda _signum, _frame: None)
    try:
        client_handler = signal.getsignal(signal.SIGALRM)
        signal.setitimer(signal.ITIMER_REAL, client_delay, client_interval)

        disarm = _arm_sigalrm_timeout(600.0, "Case timed out after 10m", clock=clock)
        clock.now += 30.0
        disarm()

        delay, interval = signal.getitimer(signal.ITIMER_REAL)
        assert signal.getsignal(signal.SIGALRM) is client_handler
        assert 69.9 < delay <= 70.0
        assert interval == client_interval
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0.0)
        signal.signal(signal.SIGALRM, original_handler)


def test_a_client_interval_timer_that_came_due_during_the_case_goes_off_after_it() -> None:
    _requires_main_thread_signals()
    if sys.platform == "win32":
        return
    fired = threading.Event()
    clock = _FakeClock(1000.0)
    original_handler = signal.signal(signal.SIGALRM, lambda _signum, _frame: fired.set())
    try:
        signal.setitimer(signal.ITIMER_REAL, 5.0)

        disarm = _arm_sigalrm_timeout(600.0, "Case timed out after 10m", clock=clock)
        clock.now += 30.0
        disarm()

        assert fired.wait(timeout=5.0)
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0.0)
        signal.signal(signal.SIGALRM, original_handler)


def _symlink_or_skip(link: Path, target: Path, *, directory: bool = False) -> None:
    try:
        link.symlink_to(target, target_is_directory=directory)
    except OSError:
        pytest.skip("creating a symbolic link needs a privilege this account lacks")


_LINK_TARGETS = pytest.mark.parametrize(
    "inside", [True, False], ids=["link-inside-files-folder", "link-outside-files-folder"]
)


def _linked_marker_folder(tmp_path: Path, *, inside: bool) -> tuple[Path, Path]:
    files_dir = tmp_path / "files"
    files_dir.mkdir()
    target = (files_dir if inside else tmp_path) / "elsewhere"
    target.mkdir()
    _symlink_or_skip(files_dir / "timed-out", target, directory=True)
    return files_dir, target


@_LINK_TARGETS
def test_last_resort_refuses_a_linked_marker_folder(tmp_path: Path, inside: bool) -> None:
    nodeid = "workflows/sales/orders/test_orders.py::test_hung"
    files_dir, target = _linked_marker_folder(tmp_path, inside=inside)
    fake_item = _FakeItem(nodeid=nodeid, files_dir=files_dir)

    case_timeout._record_last_resort(fake_item.as_item(), "Case timed out after 2s", "case")

    assert list(target.iterdir()) == []
    # The case is still recorded, so the run shows why the worker ended.
    assert len(fake_item.ihook.case_finished) == 1


def test_last_resort_refuses_a_linked_marker_file(tmp_path: Path) -> None:
    nodeid = "workflows/sales/orders/test_orders.py::test_hung"
    files_dir = tmp_path / "files"
    marker = timeout_marker_path(files_dir, nodeid)
    marker.parent.mkdir(parents=True)
    elsewhere = files_dir / "elsewhere"
    elsewhere.write_bytes(b"kept")
    _symlink_or_skip(marker, elsewhere)
    fake_item = _FakeItem(nodeid=nodeid, files_dir=files_dir)

    case_timeout._record_last_resort(fake_item.as_item(), "Case timed out after 2s", "case")

    assert marker.is_symlink()
    assert elsewhere.read_bytes() == b"kept"


@_LINK_TARGETS
def test_retry_ignores_a_marker_behind_a_linked_folder(tmp_path: Path, inside: bool) -> None:
    nodeid = "workflows/sales/orders/test_orders.py::test_hung"
    files_dir, target = _linked_marker_folder(tmp_path, inside=inside)
    (target / timeout_marker_path(files_dir, nodeid).name).write_bytes(b"")
    fake_item = _FakeItem(nodeid=nodeid, files_dir=files_dir)
    plugin = _CaseTimeoutPlugin(timedelta(minutes=15))

    gen = plugin.pytest_runtest_setup(fake_item.as_item())
    next(gen)
    _finish(gen)


def test_retry_ignores_a_linked_marker_file(tmp_path: Path) -> None:
    nodeid = "workflows/sales/orders/test_orders.py::test_hung"
    files_dir = tmp_path / "files"
    marker = timeout_marker_path(files_dir, nodeid)
    marker.parent.mkdir(parents=True)
    elsewhere = files_dir / "elsewhere"
    elsewhere.write_bytes(b"")
    _symlink_or_skip(marker, elsewhere)
    fake_item = _FakeItem(nodeid=nodeid, files_dir=files_dir)
    plugin = _CaseTimeoutPlugin(timedelta(minutes=15))

    gen = plugin.pytest_runtest_setup(fake_item.as_item())
    next(gen)
    _finish(gen)


class _DisarmCutShort:
    """A disarm that a time-out landing inside it cuts short `late` times before it completes."""

    def __init__(self, late: int) -> None:
        self.late = late
        self.calls = 0
        self.done = False

    def __call__(self) -> None:
        self.calls += 1
        if self.calls <= self.late:
            raise CaseTimedOut("Case timed out after 10s")
        self.done = True


@pytest.mark.parametrize("phase", ["setup", "case", "teardown"])
def test_a_time_out_landing_inside_the_disarm_is_retried_and_the_phase_result_stands(
    phase: str,
) -> None:
    disarm = _DisarmCutShort(late=1)
    plugin = _CaseTimeoutPlugin(timedelta(seconds=10), arm_func=lambda _i, _s, _m: disarm)
    item = _FakeItem().as_item()
    plugin.pytest_runtest_protocol(item)
    hooks = {
        "setup": plugin.pytest_runtest_setup,
        "case": plugin.pytest_runtest_call,
        "teardown": plugin.pytest_runtest_teardown,
    }

    gen = hooks[phase](item)
    next(gen)

    assert _finish(gen, "phase result") == "phase result"
    assert disarm.done
    assert disarm.calls == 2


def test_a_disarm_cut_short_every_time_is_finished_when_the_case_ends() -> None:
    # Otherwise the last resort, still armed, would end the worker during a later case.
    disarm = _DisarmCutShort(late=case_timeout._DISARM_ATTEMPTS)
    plugin = _CaseTimeoutPlugin(timedelta(seconds=10), arm_func=lambda _i, _s, _m: disarm)
    item = _FakeItem().as_item()
    plugin.pytest_runtest_protocol(item)

    gen = plugin.pytest_runtest_call(item)
    next(gen)
    _finish(gen)
    assert not disarm.done

    plugin.pytest_runtest_logfinish(item.nodeid, ("test_orders.py", 1, "test_timeout"))
    assert disarm.done


def test_a_disarm_cut_short_is_finished_before_the_next_phase_arms() -> None:
    first = _DisarmCutShort(late=case_timeout._DISARM_ATTEMPTS)
    second = _ArmRecorder()
    arms: list[Callable[[pytest.Item, float, str], Callable[[], None]]] = [
        lambda _i, _s, _m: first,
        second,
    ]
    plugin = _CaseTimeoutPlugin(
        timedelta(seconds=10), arm_func=lambda i, s, m: arms.pop(0)(i, s, m)
    )
    item = _FakeItem().as_item()
    plugin.pytest_runtest_protocol(item)

    call = plugin.pytest_runtest_call(item)
    next(call)
    _finish(call)
    teardown = plugin.pytest_runtest_teardown(item)
    next(teardown)

    assert first.done
    assert len(second.armed) == 1
    _finish(teardown)


class _FakePluginManager:
    def __init__(self, plugin: object | None) -> None:
        self.plugin = plugin

    def get_plugin(self, _name: str) -> object | None:
        return self.plugin


def _item_with_plugin(plugin: object | None) -> pytest.Item:
    item = _FakeItem()
    item.config.pluginmanager = _FakePluginManager(plugin)  # type: ignore[attr-defined]
    return item.as_item()


def test_pausing_stops_the_phase_clock_and_re_arms_with_what_was_left() -> None:
    clock = _FakeClock(0.0)
    arm = _ArmRecorder()
    plugin = _CaseTimeoutPlugin(timedelta(seconds=60), arm_func=arm, clock=clock)
    item = _FakeItem().as_item()
    plugin.pytest_runtest_protocol(item)
    call = plugin.pytest_runtest_call(item)
    clock.now = 10.0
    next(call)

    with plugin.paused(item):
        assert arm.disarmed == 1
        assert len(arm.armed) == 1
        clock.now = 400.0

    assert arm.armed == [(50.0, "Case timed out after 1m"), (50.0, "Case timed out after 1m")]
    assert arm.disarmed == 1
    _finish(call)
    assert arm.disarmed == 2


def test_time_spent_paused_is_added_to_the_deadline_of_the_setup_and_call_phases() -> None:
    clock = _FakeClock(0.0)
    arm = _ArmRecorder()
    plugin = _CaseTimeoutPlugin(timedelta(seconds=60), arm_func=arm, clock=clock)
    item = _FakeItem().as_item()
    plugin.pytest_runtest_protocol(item)
    setup = plugin.pytest_runtest_setup(item)
    next(setup)
    with plugin.paused(item):
        clock.now = 300.0
    _finish(setup)

    call = plugin.pytest_runtest_call(item)
    next(call)

    assert item.stash[case_timeout._DEADLINE_KEY] == 360.0
    assert arm.armed[-1] == (60.0, "Case timed out after 1m")
    _finish(call)


def test_a_pause_in_teardown_does_not_move_the_case_deadline() -> None:
    clock = _FakeClock(0.0)
    arm = _ArmRecorder()
    plugin = _CaseTimeoutPlugin(timedelta(seconds=60), arm_func=arm, clock=clock)
    item = _FakeItem().as_item()
    plugin.pytest_runtest_protocol(item)
    call = plugin.pytest_runtest_call(item)
    next(call)
    _finish(call)
    deadline = item.stash[case_timeout._DEADLINE_KEY]
    teardown = plugin.pytest_runtest_teardown(item)
    next(teardown)

    with plugin.paused(item):
        clock.now = 120.0

    assert item.stash[case_timeout._DEADLINE_KEY] == deadline
    assert arm.armed[-1] == (60.0, "Case timed out after 1m")
    _finish(teardown)


def test_pausing_a_phase_that_ran_out_meanwhile_re_arms_to_end_it_at_once() -> None:
    clock = _FakeClock(0.0)
    arm = _ArmRecorder()
    plugin = _CaseTimeoutPlugin(timedelta(seconds=10), arm_func=arm, clock=clock)
    item = _FakeItem().as_item()
    plugin.pytest_runtest_protocol(item)
    call = plugin.pytest_runtest_call(item)
    next(call)
    clock.now = 50.0

    with plugin.paused(item):
        pass

    # No time was paused, so the 10s limit that ran out is armed to fire at once.
    assert arm.armed[-1][0] == case_timeout._OVERDUE_TIMER_SECONDS
    _finish(call)


def test_pausing_outside_a_phase_does_nothing() -> None:
    arm = _ArmRecorder()
    plugin = _CaseTimeoutPlugin(timedelta(seconds=10), arm_func=arm, clock=_FakeClock(0.0))
    item = _FakeItem().as_item()
    plugin.pytest_runtest_protocol(item)

    with plugin.paused(item):
        pass

    assert arm.armed == []
    assert arm.disarmed == 0


def test_pausing_another_case_does_nothing() -> None:
    arm = _ArmRecorder()
    plugin = _CaseTimeoutPlugin(timedelta(seconds=10), arm_func=arm, clock=_FakeClock(0.0))
    running = _FakeItem(nodeid="a.py::test_a").as_item()
    other = _FakeItem(nodeid="b.py::test_b").as_item()
    plugin.pytest_runtest_protocol(running)
    call = plugin.pytest_runtest_call(running)
    next(call)

    with plugin.paused(other):
        pass

    assert arm.disarmed == 0
    assert len(arm.armed) == 1
    _finish(call)


def test_a_phase_that_ends_inside_the_pause_is_not_armed_again() -> None:
    arm = _ArmRecorder()
    plugin = _CaseTimeoutPlugin(timedelta(seconds=10), arm_func=arm, clock=_FakeClock(0.0))
    item = _FakeItem().as_item()
    plugin.pytest_runtest_protocol(item)
    call = plugin.pytest_runtest_call(item)
    next(call)

    with plugin.paused(item):
        _finish(call)

    assert len(arm.armed) == 1


def test_a_failed_re_arm_after_a_pause_fails_the_case() -> None:
    arms = 0

    def arm(_item: pytest.Item, _seconds: float, _message: str) -> Callable[[], None]:
        nonlocal arms
        arms += 1
        if arms > 1:
            raise OSError("no timer")
        return lambda: None

    plugin = _CaseTimeoutPlugin(timedelta(seconds=10), arm_func=arm, clock=_FakeClock(0.0))
    item = _FakeItem().as_item()
    plugin.pytest_runtest_protocol(item)
    call = plugin.pytest_runtest_call(item)
    next(call)

    with (
        pytest.raises(pytest.fail.Exception, match=r"could not be started again \(OSError\)"),
        plugin.paused(item),
    ):
        pass


def test_case_time_paused_without_a_case_is_a_no_op() -> None:
    with case_time_paused(None):
        pass


def test_case_time_paused_without_the_plugin_is_a_no_op() -> None:
    with case_time_paused(_item_with_plugin(None)):
        pass


def test_case_time_paused_uses_the_registered_plugin() -> None:
    clock = _FakeClock(0.0)
    arm = _ArmRecorder()
    plugin = _CaseTimeoutPlugin(timedelta(seconds=60), arm_func=arm, clock=clock)
    item = _item_with_plugin(plugin)
    plugin.pytest_runtest_protocol(item)
    call = plugin.pytest_runtest_call(item)
    next(call)

    with case_time_paused(item):
        assert arm.disarmed == 1
        clock.now = 5.0

    assert len(arm.armed) == 2
    _finish(call)
