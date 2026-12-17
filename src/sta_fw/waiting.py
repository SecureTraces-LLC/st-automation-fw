"""Wait for an asynchronous condition across apps without sleeps or silent retries."""

from __future__ import annotations

import math
import time
from collections.abc import Callable
from contextvars import ContextVar
from datetime import timedelta

from tenacity import RetryCallState, RetryError, Retrying

from sta_fw.config import ProjectSettings, parse_duration


def _settings_default_seconds(field_name: str) -> float:
    default = ProjectSettings.model_fields[field_name].default
    if not isinstance(default, timedelta):
        raise TypeError(f"Expected timedelta default for {field_name}")
    return default.total_seconds()


_DEFAULT_PAIR: tuple[float, float] = (
    _settings_default_seconds("eventually_within"),
    _settings_default_seconds("eventually_every"),
)
_defaults: tuple[float, float] = _DEFAULT_PAIR

_last_attempts: ContextVar[int | None] = ContextVar("sta_fw_last_attempts", default=None)


class EventuallyTimeoutError(AssertionError):
    """Raised when `eventually()` does not succeed before its deadline."""

    def __init__(self, message: str, *, attempts: int) -> None:
        super().__init__(message)
        self.attempts = attempts


def get_defaults() -> tuple[float, float]:
    return _defaults


def set_defaults(within_s: float, every_s: float) -> None:
    global _defaults
    if isinstance(within_s, bool) or not math.isfinite(within_s) or within_s <= 0:
        raise ValueError("within must be greater than zero")
    if isinstance(every_s, bool) or not math.isfinite(every_s) or every_s <= 0:
        raise ValueError("every must be greater than zero")
    if every_s > within_s:
        raise ValueError("every must not be larger than within")
    _defaults = (float(within_s), float(every_s))


def last_attempts() -> int | None:
    return _last_attempts.get()


def reset_last_attempts() -> None:
    _last_attempts.set(None)


def _parse_duration_param(value: str, param: str) -> float:
    if not isinstance(value, str):
        raise ValueError(f"{param}: duration must be a string like '60s', '15m' or '4h'")
    try:
        return parse_duration(value).total_seconds()
    except ValueError as exc:
        raise ValueError(f"{param}: {exc}") from None


def _format_seconds(seconds: float) -> str:
    if seconds.is_integer():
        return f"{int(seconds)}s"
    return f"{seconds:g}s"


def _should_retry(state: RetryCallState) -> bool:
    outcome = state.outcome
    if outcome is None:
        return False
    if outcome.failed:
        return isinstance(outcome.exception(), Exception)
    return not bool(outcome.result())


def eventually[T](
    check: Callable[[], T],
    within: str | None = None,
    every: str | None = None,
    *,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> T:
    default_within_s, default_every_s = _defaults
    if within is None:
        within_s = default_within_s
        within_label = _format_seconds(within_s)
    else:
        within_s = _parse_duration_param(within, "within")
        within_label = within

    if every is None:
        every_s = min(default_every_s, within_s)
    else:
        every_s = _parse_duration_param(every, "every")
        if every_s > within_s:
            raise ValueError("every must not be larger than within")

    start = clock()

    # Tenacity's stop_after_delay reads time.monotonic directly, so compare with the injected clock.
    def _stop(_state: RetryCallState) -> bool:
        return clock() - start >= within_s

    def _wait(_state: RetryCallState) -> float:
        remaining = within_s - (clock() - start)
        return max(0.0, min(every_s, remaining))

    attempts = 0

    def _attempt() -> T:
        nonlocal attempts
        attempts += 1
        return check()

    retrying = Retrying(
        stop=_stop,
        wait=_wait,
        retry=_should_retry,
        sleep=sleep,
        reraise=False,
    )

    try:
        return retrying(_attempt)
    except RetryError as exc:
        last_attempt = exc.last_attempt
        if last_attempt.failed:
            last_exc = last_attempt.exception()
            exc_type = type(last_exc).__name__ if last_exc is not None else "Exception"
            detail = str(last_exc) if last_exc is not None else ""
            raise EventuallyTimeoutError(
                f"condition not met within {within_label} after {attempts} attempts; "
                f"last error: {exc_type}: {detail}",
                attempts=attempts,
            ) from last_exc
        detail = repr(last_attempt.result())
        raise EventuallyTimeoutError(
            f"condition not met within {within_label} after {attempts} attempts; "
            f"last value: {detail}",
            attempts=attempts,
        ) from None
    finally:
        _last_attempts.set(attempts)
