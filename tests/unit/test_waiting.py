from __future__ import annotations

import contextvars
import threading
from typing import NoReturn

import pytest

from sta_fw import EventuallyTimeoutError, eventually
from sta_fw.waiting import get_defaults, last_attempts, set_defaults


class _FakeClock:
    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def clock(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


class _BigFalsy:
    def __bool__(self) -> bool:
        return False

    def __repr__(self) -> str:
        return "x" * 1000


def test_returns_value_on_third_attempt_and_records_last_attempts() -> None:
    fake_clock = _FakeClock()
    outcomes: list[object] = [False, None, "Paid"]
    index = 0

    def check() -> object:
        nonlocal index
        value = outcomes[index]
        index += 1
        return value

    result = eventually(
        check,
        within="10s",
        every="2s",
        clock=fake_clock.clock,
        sleep=fake_clock.sleep,
    )

    assert result == "Paid"
    assert last_attempts() == 3
    assert fake_clock.sleeps == [2.0, 2.0]


def test_last_attempts_is_isolated_per_context_and_thread() -> None:
    assert contextvars.Context().run(last_attempts) is None

    fake_clock = _FakeClock()
    calls = 0

    def main_check() -> bool:
        nonlocal calls
        calls += 1
        return calls == 3

    eventually(
        main_check,
        within="10s",
        every="2s",
        clock=fake_clock.clock,
        sleep=fake_clock.sleep,
    )
    assert last_attempts() == 3

    thread_results: list[int | None] = []

    def worker() -> None:
        thread_results.append(last_attempts())
        worker_clock = _FakeClock()
        eventually(
            lambda: True,
            within="2s",
            every="1s",
            clock=worker_clock.clock,
            sleep=worker_clock.sleep,
        )
        thread_results.append(last_attempts())

    thread = threading.Thread(target=worker)
    thread.start()
    thread.join()

    assert thread_results == [None, 1]
    assert last_attempts() == 3


def test_base_exception_propagates_immediately_without_sleeping() -> None:
    fake_clock = _FakeClock()

    def check() -> NoReturn:
        raise KeyboardInterrupt("stop now")

    with pytest.raises(KeyboardInterrupt, match="stop now"):
        eventually(
            check,
            within="10s",
            every="2s",
            clock=fake_clock.clock,
            sleep=fake_clock.sleep,
        )

    assert fake_clock.sleeps == []
    assert last_attempts() == 1


def test_never_true_raises_eventually_timeout_with_last_value_and_attempts() -> None:
    fake_clock = _FakeClock()

    with pytest.raises(EventuallyTimeoutError) as exc_info:
        eventually(
            lambda: "",
            within="10s",
            every="2s",
            clock=fake_clock.clock,
            sleep=fake_clock.sleep,
        )

    exc = exc_info.value
    assert isinstance(exc, AssertionError)
    assert exc.attempts == 6
    assert exc.__cause__ is None
    assert last_attempts() == 6
    message = str(exc)
    assert "condition not met within 10s after 6 attempts" in message
    assert "last value: ''" in message


def test_raising_until_true_returns_value() -> None:
    fake_clock = _FakeClock()
    calls = 0

    def check() -> str:
        nonlocal calls
        calls += 1
        if calls < 3:
            raise RuntimeError("not ready yet")
        return "ready"

    result = eventually(
        check,
        within="10s",
        every="2s",
        clock=fake_clock.clock,
        sleep=fake_clock.sleep,
    )

    assert result == "ready"
    assert last_attempts() == 3
    assert fake_clock.sleeps == [2.0, 2.0]


def test_raising_until_timeout_chains_last_error_and_names_type() -> None:
    fake_clock = _FakeClock()
    calls = 0

    def check() -> NoReturn:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("first failure")
        raise ValueError("service unavailable")

    with pytest.raises(EventuallyTimeoutError) as exc_info:
        eventually(
            check,
            within="4s",
            every="2s",
            clock=fake_clock.clock,
            sleep=fake_clock.sleep,
        )

    exc = exc_info.value
    assert exc.attempts == 3
    assert last_attempts() == 3
    assert isinstance(exc.__cause__, ValueError)
    assert str(exc.__cause__) == "service unavailable"
    message = str(exc)
    assert "condition not met within 4s after 3 attempts" in message
    assert "last error: ValueError: service unavailable" in message


def test_long_last_value_repr_is_kept_in_full() -> None:
    fake_clock = _FakeClock()

    with pytest.raises(EventuallyTimeoutError) as exc_info:
        eventually(
            _BigFalsy,
            within="1s",
            every="1s",
            clock=fake_clock.clock,
            sleep=fake_clock.sleep,
        )

    message = str(exc_info.value)
    _, detail = message.split("last value: ", maxsplit=1)
    assert detail == "x" * 1000


def test_long_last_error_message_is_kept_in_full() -> None:
    fake_clock = _FakeClock()

    def check() -> NoReturn:
        raise RuntimeError("e" * 1000)

    with pytest.raises(EventuallyTimeoutError) as exc_info:
        eventually(
            check,
            within="1s",
            every="1s",
            clock=fake_clock.clock,
            sleep=fake_clock.sleep,
        )

    message = str(exc_info.value)
    _, detail = message.split("last error: RuntimeError: ", maxsplit=1)
    assert detail == "e" * 1000


@pytest.mark.parametrize(
    ("within", "every", "expected_attempts", "expected_sleeps"),
    [
        ("10s", "2s", 6, [2.0, 2.0, 2.0, 2.0, 2.0]),
        ("2m", "5s", 25, [5.0] * 24),
        ("1s", "1s", 2, [1.0]),
        ("5s", "2s", 4, [2.0, 2.0, 1.0]),
        ("10s", "9s", 3, [9.0, 1.0]),
    ],
    ids=[
        "10s-every-2s",
        "2m-every-5s",
        "1s-every-1s",
        "5s-every-2s-clamped",
        "10s-every-9s-clamped",
    ],
)
def test_within_and_every_produce_expected_attempts_and_sleeps(
    within: str,
    every: str,
    expected_attempts: int,
    expected_sleeps: list[float],
) -> None:
    fake_clock = _FakeClock()
    attempt_times: list[float] = []

    def check() -> bool:
        attempt_times.append(fake_clock.clock())
        return False

    with pytest.raises(EventuallyTimeoutError) as exc_info:
        eventually(
            check,
            within=within,
            every=every,
            clock=fake_clock.clock,
            sleep=fake_clock.sleep,
        )

    assert exc_info.value.attempts == expected_attempts
    assert last_attempts() == expected_attempts
    assert fake_clock.sleeps == expected_sleeps
    assert len(attempt_times) == expected_attempts


def test_slow_check_never_starts_attempt_after_deadline() -> None:
    fake_clock = _FakeClock()
    attempt_times: list[float] = []

    def slow_check() -> bool:
        attempt_times.append(fake_clock.clock())
        fake_clock.now += 1.4
        return False

    with pytest.raises(EventuallyTimeoutError) as exc_info:
        eventually(
            slow_check,
            within="5s",
            every="2s",
            clock=fake_clock.clock,
            sleep=fake_clock.sleep,
        )

    assert exc_info.value.attempts == 3
    assert all(started_at <= 5.0 for started_at in attempt_times)
    assert [round(t, 6) for t in attempt_times] == [0.0, 3.4, 5.0]
    assert [round(s, 6) for s in fake_clock.sleeps] == [2.0, 0.2]


def test_short_within_uses_clamped_default_every() -> None:
    fake_clock = _FakeClock()

    result = eventually(
        lambda: True,
        within="1s",
        clock=fake_clock.clock,
        sleep=fake_clock.sleep,
    )

    assert result is True
    assert last_attempts() == 1
    assert fake_clock.sleeps == []


@pytest.mark.parametrize(
    "bad_duration",
    ["soon", "-1s", "", "0s", "1.5s"],
    ids=["word", "negative", "empty", "zero", "float"],
)
def test_bad_within_duration_raises_value_error_naming_parameter(bad_duration: str) -> None:
    fake_clock = _FakeClock()

    with pytest.raises(ValueError, match="within") as exc_info:
        eventually(
            lambda: True,
            within=bad_duration,
            every="1s",
            clock=fake_clock.clock,
            sleep=fake_clock.sleep,
        )

    if bad_duration:
        assert bad_duration not in str(exc_info.value)


@pytest.mark.parametrize(
    "bad_duration",
    ["soon", "-1s", "", "0s", "1.5s"],
    ids=["word", "negative", "empty", "zero", "float"],
)
def test_bad_every_duration_raises_value_error_naming_parameter(bad_duration: str) -> None:
    fake_clock = _FakeClock()

    with pytest.raises(ValueError, match="every") as exc_info:
        eventually(
            lambda: True,
            within="10s",
            every=bad_duration,
            clock=fake_clock.clock,
            sleep=fake_clock.sleep,
        )

    if bad_duration:
        assert bad_duration not in str(exc_info.value)


def test_every_larger_than_within_raises_value_error() -> None:
    fake_clock = _FakeClock()

    with pytest.raises(ValueError, match="every") as exc_info:
        eventually(
            lambda: True,
            within="2s",
            every="5s",
            clock=fake_clock.clock,
            sleep=fake_clock.sleep,
        )

    assert "within" in str(exc_info.value)


def test_set_defaults_changes_defaults_and_can_be_reset() -> None:
    previous = get_defaults()
    fake_clock = _FakeClock()
    try:
        set_defaults(6.0, 3.0)
        with pytest.raises(EventuallyTimeoutError) as exc_info:
            eventually(
                lambda: False,
                clock=fake_clock.clock,
                sleep=fake_clock.sleep,
            )
    finally:
        set_defaults(*previous)

    assert exc_info.value.attempts == 3
    assert fake_clock.sleeps == [3.0, 3.0]
    assert "within 6s" in str(exc_info.value)
    assert get_defaults() == previous


@pytest.mark.parametrize(
    ("within_s", "every_s", "param"),
    [
        (0.0, 1.0, "within"),
        (-2.0, 1.0, "within"),
        (5.0, 0.0, "every"),
        (5.0, -1.0, "every"),
        (2.0, 5.0, "every"),
    ],
    ids=[
        "zero-within",
        "negative-within",
        "zero-every",
        "negative-every",
        "every-gt-within",
    ],
)
def test_set_defaults_rejects_invalid_values(within_s: float, every_s: float, param: str) -> None:
    with pytest.raises(ValueError, match=param):
        set_defaults(within_s, every_s)
