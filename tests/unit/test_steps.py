from __future__ import annotations

import hashlib
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import cast

import pytest

from sta_fw import EventuallyTimeoutError, eventually, step
from sta_fw.masking import MASK, MASKER_KEY, Masker
from sta_fw.records import CASE_RECORD_KEY, FailureRecord, StepRecord, case_record
from sta_fw.runs import RUN_KEY, RunContext
from sta_fw.steps import (
    artifact_filename,
    bind_item,
    may_capture_screenshots,
    record_phase_report,
    reset_item,
    trace_filename,
)

_SAFE_FILENAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$")


class _FakeClock:
    def __init__(self, start: datetime | None = None) -> None:
        self.current = datetime(2026, 12, 16, 10, 0, 0, tzinfo=UTC) if start is None else start

    def __call__(self) -> datetime:
        value = self.current
        self.current = self.current + timedelta(seconds=1)
        return value


class _FakeEventuallyClock:
    def __init__(self) -> None:
        self.now = 0.0

    def clock(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


@dataclass
class _HookEvent:
    hook: str
    order: int
    title: str
    status: str
    error: str | None
    screenshots: list[str]
    eventually_attempts: int | None


class _FakeHook:
    def __init__(self, *, on_finished_error: BaseException | None = None) -> None:
        self.events: list[_HookEvent] = []
        self._on_finished_error = on_finished_error

    def sta_fw_step_started(self, *, item: pytest.Item, step: StepRecord) -> None:
        del item
        self.events.append(
            _HookEvent(
                hook="started",
                order=step.order,
                title=step.title,
                status=step.status,
                error=step.error,
                screenshots=list(step.screenshots),
                eventually_attempts=step.eventually_attempts,
            )
        )

    def sta_fw_step_finished(self, *, item: pytest.Item, step: StepRecord) -> None:
        del item
        self.events.append(
            _HookEvent(
                hook="finished",
                order=step.order,
                title=step.title,
                status=step.status,
                error=step.error,
                screenshots=list(step.screenshots),
                eventually_attempts=step.eventually_attempts,
            )
        )
        if self._on_finished_error is not None:
            raise self._on_finished_error


@dataclass
class _FakeConfig:
    stash: pytest.Stash = field(default_factory=pytest.Stash)
    hook: _FakeHook = field(default_factory=_FakeHook)


@dataclass
class _FakeCallspec:
    id: str


@dataclass
class _FakeMarker:
    args: tuple[object, ...] = ()


class _FakeItem:
    def __init__(
        self,
        *,
        name: str = "test_sample",
        case_id: str | None = "ORD-1",
        variant_id: str | None = None,
        tags: tuple[str, ...] = (),
        masker: Masker | None = None,
        run_dir: Path | None = None,
        on_finished_error: BaseException | None = None,
    ) -> None:
        self.name = name
        self.stash = pytest.Stash()
        self.config = _FakeConfig()
        self.ihook = _FakeHook(on_finished_error=on_finished_error)
        if masker is not None:
            self.config.stash[MASKER_KEY] = masker
        if run_dir is not None:
            self.config.stash[RUN_KEY] = RunContext(
                run_id="20261216T100000Z_TEST_abc123",
                files_dir=run_dir,
            )
        self._markers: dict[str, _FakeMarker] = {}
        if case_id is not None:
            self._markers["case_id"] = _FakeMarker(args=(case_id,))
        for tag in tags:
            self._markers[tag] = _FakeMarker()
        if variant_id is not None:
            self.callspec = _FakeCallspec(id=variant_id)

    def get_closest_marker(self, name: str) -> _FakeMarker | None:
        return self._markers.get(name)

    def as_item(self) -> pytest.Item:
        return cast(pytest.Item, self)


class _FakePage:
    def __init__(self, *, fail: Exception | None = None) -> None:
        self._fail = fail
        self.saved_paths: list[Path] = []

    def screenshot(self, *, path: Path) -> bytes:
        if self._fail is not None:
            raise self._fail
        path.write_bytes(b"\x89PNG\r\n\x1a\nfake")
        self.saved_paths.append(path)
        return b""


@dataclass
class _FakeReport:
    when: str
    failed: bool = False
    skipped: bool = False
    longreprtext: str = ""
    longrepr: object = None


def _enter_step(title: str) -> None:
    with step(title):
        pass


def test_step_outside_case_raises_runtime_error() -> None:
    with pytest.raises(RuntimeError, match="inside a test case"):
        _enter_step("Check status")


@pytest.mark.parametrize(
    "bad_title",
    [
        "",
        "   ",
        "\t  ",
        "x" * 201,
        "line 1\nline 2",
        "line 1\rline 2",
        "secret-line\n",
    ],
    ids=[
        "empty",
        "spaces-only",
        "tabs-and-spaces",
        "201-chars",
        "newline",
        "carriage-return",
        "trailing-newline",
    ],
)
def test_invalid_step_title_raises_value_error_without_echoing_title(bad_title: str) -> None:
    fake = _FakeItem()
    token = bind_item(fake.as_item(), clock=_FakeClock())
    try:
        with pytest.raises(ValueError, match="1 to 200") as exc_info:
            _enter_step(bad_title)
    finally:
        reset_item(token)

    if bad_title.strip():
        assert bad_title.strip() not in str(exc_info.value)
    assert CASE_RECORD_KEY not in fake.stash
    assert fake.ihook.events == []
    assert fake.config.hook.events == []


@pytest.mark.parametrize(
    ("raw_title", "expected"),
    [
        ("a", "a"),
        ("x" * 200, "x" * 200),
        ("  padded title  ", "padded title"),
        ("  " + "b" * 200 + "  ", "b" * 200),
        ("Bestellung prüfen (50 €)", "Bestellung prüfen (50 €)"),
    ],
    ids=["1-char", "200-chars", "stripped", "200-after-strip", "non-ascii"],
)
def test_valid_step_titles_are_accepted(raw_title: str, expected: str) -> None:
    fake = _FakeItem()
    token = bind_item(fake.as_item(), clock=_FakeClock())
    try:
        with step(raw_title):
            pass
    finally:
        reset_item(token)

    record = case_record(fake.as_item())
    assert len(record.steps) == 1
    assert record.steps[0].title == expected


def test_passed_failed_and_error_steps_recorded_in_order_with_hooks_and_utc_times() -> None:
    local_tz = timezone(timedelta(hours=5, minutes=30))
    clock = _FakeClock(datetime(2026, 12, 16, 15, 30, 0, tzinfo=local_tz))
    fake = _FakeItem()
    token = bind_item(fake.as_item(), clock=clock)
    try:
        with step("Place order"):
            pass

        def _fail_step() -> None:
            with step("Verify status"):
                raise AssertionError("expected Paid, got Pending")

        with pytest.raises(AssertionError, match="expected Paid"):
            _fail_step()

        def _error_step() -> None:
            with step("Call warehouse"):
                raise RuntimeError("connection dropped")

        with pytest.raises(RuntimeError, match="connection dropped"):
            _error_step()
    finally:
        reset_item(token)

    record = case_record(fake.as_item())
    assert [s.order for s in record.steps] == [1, 2, 3]
    assert [s.title for s in record.steps] == [
        "Place order",
        "Verify status",
        "Call warehouse",
    ]
    assert [s.status for s in record.steps] == ["passed", "failed", "error"]
    assert record.steps[0].error is None
    assert record.steps[1].error is not None
    assert "expected Paid, got Pending" in record.steps[1].error
    assert record.steps[2].error is not None
    assert "RuntimeError: connection dropped" in record.steps[2].error

    assert record.steps[0].start == datetime(2026, 12, 16, 10, 0, 0, tzinfo=UTC)
    assert record.steps[0].end == datetime(2026, 12, 16, 10, 0, 1, tzinfo=UTC)
    assert record.steps[0].start.tzinfo == UTC
    assert record.steps[0].end.tzinfo == UTC

    assert [(e.hook, e.order, e.status) for e in fake.ihook.events] == [
        ("started", 1, "running"),
        ("finished", 1, "passed"),
        ("started", 2, "running"),
        ("finished", 2, "failed"),
        ("started", 3, "running"),
        ("finished", 3, "error"),
    ]
    assert fake.config.hook.events == []


def test_nested_step_fails_outer_step_without_creating_inner_record() -> None:
    fake = _FakeItem()
    token = bind_item(fake.as_item(), clock=_FakeClock())
    try:

        def _nested() -> None:
            with step("Outer"), step("Inner"):
                pass

        with pytest.raises(RuntimeError, match="nested"):
            _nested()

        # State must recover so another step can still run if the caller caught the error.
        with step("After"):
            pass
    finally:
        reset_item(token)

    record = case_record(fake.as_item())
    assert [(s.order, s.title, s.status) for s in record.steps] == [
        (1, "Outer", "error"),
        (2, "After", "passed"),
    ]
    assert record.steps[0].error is not None
    assert "nested" in record.steps[0].error.lower()
    assert [(e.hook, e.order, e.title) for e in fake.ihook.events] == [
        ("started", 1, "Outer"),
        ("finished", 1, "Outer"),
        ("started", 2, "After"),
        ("finished", 2, "After"),
    ]


def test_eventually_attempts_recorded_per_step_and_reset_between_steps() -> None:
    fake = _FakeItem()
    token = bind_item(fake.as_item(), clock=_FakeClock())
    try:
        with step("Wait for paid"):
            ev_clock = _FakeEventuallyClock()
            calls = 0

            def _check_three() -> bool:
                nonlocal calls
                calls += 1
                return calls == 3

            eventually(
                _check_three,
                within="10s",
                every="2s",
                clock=ev_clock.clock,
                sleep=ev_clock.sleep,
            )

        with step("Plain check without eventually"):
            pass

        with step("Two eventually calls"):
            ev_clock_a = _FakeEventuallyClock()
            eventually(
                lambda: True,
                within="4s",
                every="1s",
                clock=ev_clock_a.clock,
                sleep=ev_clock_a.sleep,
            )
            ev_clock_b = _FakeEventuallyClock()
            calls_b = 0

            def _check_four() -> bool:
                nonlocal calls_b
                calls_b += 1
                return calls_b == 4

            eventually(
                _check_four,
                within="10s",
                every="2s",
                clock=ev_clock_b.clock,
                sleep=ev_clock_b.sleep,
            )

        def _timeout_step() -> None:
            with step("Eventually times out"):
                ev_clock_c = _FakeEventuallyClock()
                eventually(
                    lambda: False,
                    within="4s",
                    every="2s",
                    clock=ev_clock_c.clock,
                    sleep=ev_clock_c.sleep,
                )

        with pytest.raises(EventuallyTimeoutError):
            _timeout_step()
    finally:
        reset_item(token)

    record = case_record(fake.as_item())
    assert [s.eventually_attempts for s in record.steps] == [3, None, 4, 3]
    assert record.steps[3].status == "failed"


def test_secrets_in_step_title_and_eventually_error_are_masked(tmp_path: Path) -> None:
    secret_val = "SuperSecretToken99"
    masker = Masker([secret_val], project_root=tmp_path)
    fake = _FakeItem(masker=masker)
    token = bind_item(fake.as_item(), clock=_FakeClock())
    try:

        def _secret_timeout() -> None:
            with step(f"Sign in with {secret_val}"):
                ev_clock = _FakeEventuallyClock()
                eventually(
                    lambda: False,
                    within="2s",
                    every="2s",
                    clock=ev_clock.clock,
                    sleep=ev_clock.sleep,
                )

        with pytest.raises(EventuallyTimeoutError):
            _secret_timeout()

        def _secret_value_timeout() -> None:
            with step("Check response"):
                ev_clock = _FakeEventuallyClock()

                class _FalsyWithSecret:
                    def __bool__(self) -> bool:
                        return False

                    def __repr__(self) -> str:
                        return f"token={secret_val}"

                eventually(
                    _FalsyWithSecret,
                    within="2s",
                    every="2s",
                    clock=ev_clock.clock,
                    sleep=ev_clock.sleep,
                )

        with pytest.raises(EventuallyTimeoutError):
            _secret_value_timeout()

        def _secret_error_timeout() -> None:
            with step("Check API error"):
                ev_clock = _FakeEventuallyClock()

                def _boom() -> bool:
                    raise RuntimeError(f"bad key {secret_val} in {tmp_path}/apps/shop/api.py")

                eventually(
                    _boom,
                    within="2s",
                    every="2s",
                    clock=ev_clock.clock,
                    sleep=ev_clock.sleep,
                )

        with pytest.raises(EventuallyTimeoutError):
            _secret_error_timeout()
    finally:
        reset_item(token)

    record = case_record(fake.as_item())
    assert record.steps[0].title == f"Sign in with {MASK}"
    assert secret_val not in record.steps[0].title
    assert fake.ihook.events[0].title == f"Sign in with {MASK}"

    assert record.steps[1].error is not None
    assert secret_val not in record.steps[1].error
    assert MASK in record.steps[1].error

    assert record.steps[2].error is not None
    assert secret_val not in record.steps[2].error
    assert str(tmp_path) not in record.steps[2].error
    assert "apps/shop/api.py" in record.steps[2].error


def test_screenshots_captured_per_opened_page_on_step_failure(tmp_path: Path) -> None:
    admin_page = _FakePage()
    shop_page = _FakePage()
    fake = _FakeItem(case_id="ORD-7", variant_id="card", run_dir=tmp_path)
    token = bind_item(
        fake.as_item(),
        clock=_FakeClock(),
        pages=lambda _item: [("admin", admin_page), ("shop", shop_page)],
        screenshots_enabled=True,
    )
    try:
        with step("Passing step"):
            pass

        def _failing_step() -> None:
            with step("Failing step"):
                raise AssertionError("mismatch")

        with pytest.raises(AssertionError, match="mismatch"):
            _failing_step()
    finally:
        reset_item(token)

    card_hash = hashlib.sha256(b"card").hexdigest()[:8]
    record = case_record(fake.as_item())
    assert record.steps[0].screenshots == []
    assert record.steps[1].screenshots == [
        f"artifacts/ORD-7_card_{card_hash}_s2_admin.png",
        f"artifacts/ORD-7_card_{card_hash}_s2_shop.png",
    ]
    assert (tmp_path / "artifacts" / f"ORD-7_card_{card_hash}_s2_admin.png").is_file()
    assert (tmp_path / "artifacts" / f"ORD-7_card_{card_hash}_s2_shop.png").is_file()
    assert fake.ihook.events[-1].screenshots == record.steps[1].screenshots


def test_screenshot_skipped_when_disabled_or_no_screenshots_tag(tmp_path: Path) -> None:
    page = _FakePage()
    disabled_item = _FakeItem(case_id="ORD-8", run_dir=tmp_path)
    token = bind_item(
        disabled_item.as_item(),
        clock=_FakeClock(),
        pages=lambda _item: [("shop", page)],
        screenshots_enabled=False,
    )
    try:

        def _fail_disabled() -> None:
            with step("Fail while disabled"):
                raise AssertionError("nope")

        with pytest.raises(AssertionError, match="nope"):
            _fail_disabled()
    finally:
        reset_item(token)

    tagged_item = _FakeItem(case_id="ORD-9", tags=("no_screenshots",), run_dir=tmp_path)
    token2 = bind_item(
        tagged_item.as_item(),
        clock=_FakeClock(),
        pages=lambda _item: [("shop", page)],
        screenshots_enabled=True,
    )
    try:

        def _fail_tagged() -> None:
            with step("Fail while tagged"):
                raise AssertionError("nope")

        with pytest.raises(AssertionError, match="nope"):
            _fail_tagged()
    finally:
        reset_item(token2)

    assert page.saved_paths == []
    assert case_record(disabled_item.as_item()).steps[0].screenshots == []
    assert case_record(tagged_item.as_item()).steps[0].screenshots == []
    assert not (tmp_path / "artifacts").exists()


@pytest.mark.parametrize(
    ("enabled", "tags", "allowed"),
    [
        (True, (), True),
        (False, (), False),
        (True, ("no_screenshots",), False),
        (False, ("no_screenshots",), False),
    ],
)
def test_screenshots_may_be_captured_only_when_enabled_and_the_case_is_not_tagged(
    enabled: bool, tags: tuple[str, ...], allowed: bool
) -> None:
    item = _FakeItem(tags=tags).as_item()

    assert may_capture_screenshots(item, enabled=enabled) is allowed


def test_failing_screenshot_is_skipped_without_hiding_step_error(tmp_path: Path) -> None:
    broken_page = _FakePage(fail=RuntimeError("target page crashed"))
    good_page = _FakePage()
    fake = _FakeItem(case_id="ORD-10", run_dir=tmp_path)
    token = bind_item(
        fake.as_item(),
        clock=_FakeClock(),
        pages=lambda _item: [("admin", broken_page), ("shop", good_page)],
        screenshots_enabled=True,
    )
    try:

        def _fail() -> None:
            with step("Check page"):
                raise AssertionError("original step assertion")

        with pytest.raises(AssertionError, match="original step assertion") as exc_info:
            _fail()
        assert exc_info.value.__notes__ == ["Capturing a step screenshot failed (RuntimeError)"]
    finally:
        reset_item(token)

    record = case_record(fake.as_item())
    assert record.steps[0].status == "failed"
    assert record.steps[0].screenshots == ["artifacts/ORD-10_s1_shop.png"]
    assert (tmp_path / "artifacts" / "ORD-10_s1_shop.png").is_file()
    assert not (tmp_path / "artifacts" / "ORD-10_s1_admin.png").exists()


@pytest.mark.parametrize(
    ("case_id", "variant", "order", "app"),
    [
        ("ORD-001", "", 1, "shop"),
        ("ORD-001", "card", 2, "admin"),
    ],
    ids=["no-variant", "with-variant"],
)
def test_artifact_and_trace_filenames_for_standard_inputs(
    case_id: str, variant: str, order: int, app: str
) -> None:
    if variant:
        digest = hashlib.sha256(variant.encode("utf-8")).hexdigest()[:8]
        expected_shot = f"{case_id}_{variant}_{digest}_s{order}_{app}.png"
        expected_trace = f"{case_id}_{variant}_{digest}_{app}.zip"
    else:
        expected_shot = f"{case_id}_s{order}_{app}.png"
        expected_trace = f"{case_id}_{app}.zip"
    assert artifact_filename(case_id, variant, order, app) == expected_shot
    assert trace_filename(case_id, variant, app) == expected_trace


def test_variant_filenames_are_unique_case_insensitively_across_case_and_app_boundaries() -> None:
    lower_shot = artifact_filename("ORD-001", "card", 1, "shop")
    upper_shot = artifact_filename("ORD-001", "CARD", 1, "shop")
    lower_trace = trace_filename("ORD-001", "card", "shop")
    upper_trace = trace_filename("ORD-001", "CARD", "shop")
    assert lower_shot.lower() != upper_shot.lower()
    assert lower_trace.lower() != upper_trace.lower()

    boundary_a_shot = artifact_filename("ORD-001", "blue", 1, "retail_shop")
    boundary_b_shot = artifact_filename("ORD-001", "blue_retail", 1, "shop")
    boundary_a_trace = trace_filename("ORD-001", "blue", "retail_shop")
    boundary_b_trace = trace_filename("ORD-001", "blue_retail", "shop")
    assert boundary_a_shot.lower() != boundary_b_shot.lower()
    assert boundary_a_trace.lower() != boundary_b_trace.lower()


def test_artifact_filename_includes_page_index_when_provided() -> None:
    first = artifact_filename("ORD-001", "", 1, "shop", page_index=1)
    second = artifact_filename("ORD-001", "", 1, "shop", page_index=2)
    assert first == "ORD-001_s1_shop-p1.png"
    assert second == "ORD-001_s1_shop-p2.png"

    long_a = artifact_filename("ORD-001", "v" * 100, 1, "shop", page_index=1)
    long_b = artifact_filename("ORD-001", "v" * 100, 1, "shop", page_index=2)
    assert _SAFE_FILENAME_RE.fullmatch(long_a) is not None
    assert _SAFE_FILENAME_RE.fullmatch(long_b) is not None
    assert long_a.lower() != long_b.lower()


@pytest.mark.parametrize(
    "variant",
    [
        "../a b?c",
        "...",
        "a/b",
        "v" * 120,
        "héllo world",
    ],
    ids=["traversal-and-spaces", "dots-only", "slash", "over-80-chars", "non-ascii"],
)
def test_artifact_and_trace_filenames_are_always_safe_and_bounded(variant: str) -> None:
    shot = artifact_filename("ORD-001", variant, 3, "shop")
    trace = trace_filename("ORD-001", variant, "shop")

    assert _SAFE_FILENAME_RE.fullmatch(shot) is not None
    assert _SAFE_FILENAME_RE.fullmatch(trace) is not None
    assert shot.endswith(".png")
    assert trace.endswith(".zip")
    assert ".." not in shot
    assert ".." not in trace


def test_distinct_unsafe_variants_produce_distinct_filenames() -> None:
    assert artifact_filename("ORD-1", "a/b", 1, "shop") != artifact_filename(
        "ORD-1", "a?b", 1, "shop"
    )
    assert trace_filename("ORD-1", "a/b", "shop") != trace_filename("ORD-1", "a?b", "shop")


def test_pytest_fail_inside_step_marks_failed_captures_screenshot_and_propagates(
    tmp_path: Path,
) -> None:
    page = _FakePage()
    fake = _FakeItem(case_id="OUT-1", run_dir=tmp_path)
    token = bind_item(
        fake.as_item(),
        clock=_FakeClock(),
        pages=lambda _item: [("shop", page)],
        screenshots_enabled=True,
    )
    try:

        def _do_fail() -> None:
            with step("Explicit fail"):
                pytest.fail("explicit failure")

        with pytest.raises(pytest.fail.Exception, match="explicit failure"):
            _do_fail()
    finally:
        reset_item(token)

    record = case_record(fake.as_item())
    assert record.steps[0].status == "failed"
    assert record.steps[0].screenshots == ["artifacts/OUT-1_s1_shop.png"]
    assert (tmp_path / "artifacts" / "OUT-1_s1_shop.png").is_file()


@pytest.mark.parametrize(
    ("outcome_fn", "expected_exc"),
    [
        (lambda: pytest.skip("not ready"), pytest.skip.Exception),
        (lambda: pytest.xfail("known defect"), pytest.xfail.Exception),
    ],
    ids=["skip", "xfail"],
)
def test_pytest_skip_and_xfail_inside_step_mark_skipped_without_screenshots(
    tmp_path: Path,
    outcome_fn: Callable[[], None],
    expected_exc: type[BaseException],
) -> None:
    page = _FakePage()
    fake = _FakeItem(case_id="OUT-2", run_dir=tmp_path)
    token = bind_item(
        fake.as_item(),
        clock=_FakeClock(),
        pages=lambda _item: [("shop", page)],
        screenshots_enabled=True,
    )
    try:

        def _run_outcome() -> None:
            with step("Outcome step"):
                outcome_fn()

        with pytest.raises(expected_exc):
            _run_outcome()
    finally:
        reset_item(token)

    record = case_record(fake.as_item())
    assert record.steps[0].status == "skipped"
    assert record.steps[0].screenshots == []
    assert page.saved_paths == []
    assert not (tmp_path / "artifacts").exists()


@pytest.mark.parametrize(
    ("hook_error", "error_type"),
    [
        (OSError("disk full at /private/secret/path"), "OSError"),
        (pytest.skip.Exception("hook asked to skip"), "Skipped"),
    ],
    ids=["os-error", "pytest-skip"],
)
def test_hook_error_on_failed_step_adds_note_and_preserves_original_exception(
    hook_error: BaseException, error_type: str
) -> None:
    fake = _FakeItem(on_finished_error=hook_error)
    token = bind_item(fake.as_item(), clock=_FakeClock())
    try:

        def _fail_step() -> None:
            with step("Check balance"):
                raise AssertionError("expected 10, got 0")

        try:
            with pytest.raises(AssertionError, match="expected 10, got 0") as exc_info:
                _fail_step()
        except pytest.skip.Exception:
            pytest.fail("The finished hook replaced the original assertion with a skip")
    finally:
        reset_item(token)

    notes = getattr(exc_info.value, "__notes__", [])
    assert len(notes) == 1
    assert error_type in notes[0]
    assert "recording the step failed" in notes[0].lower()
    assert "/private/secret/path" not in notes[0]


def test_hook_error_on_keyboard_interrupt_preserves_keyboard_interrupt() -> None:
    fake = _FakeItem(on_finished_error=OSError("database locked"))
    token = bind_item(fake.as_item(), clock=_FakeClock())
    try:

        def _interrupt_step() -> None:
            with step("Interrupted step"):
                raise KeyboardInterrupt

        with pytest.raises(KeyboardInterrupt) as exc_info:
            _interrupt_step()
    finally:
        reset_item(token)

    notes = getattr(exc_info.value, "__notes__", [])
    assert len(notes) == 1
    assert "OSError" in notes[0]
    assert "recording the step failed" in notes[0].lower()


def test_screenshot_provider_error_adds_note_and_preserves_original_exception(
    tmp_path: Path,
) -> None:
    fake = _FakeItem(case_id="ERR-1", run_dir=tmp_path)

    def _broken_pages(_item: pytest.Item) -> list[tuple[str, _FakePage]]:
        raise RuntimeError("page list exploded")

    token = bind_item(
        fake.as_item(),
        clock=_FakeClock(),
        pages=_broken_pages,
        screenshots_enabled=True,
    )
    try:

        def _fail_step() -> None:
            with step("Broken screenshot provider"):
                raise AssertionError("original assertion")

        with pytest.raises(AssertionError, match="original assertion") as exc_info:
            _fail_step()
    finally:
        reset_item(token)

    notes = getattr(exc_info.value, "__notes__", [])
    assert len(notes) == 1
    assert "RuntimeError" in notes[0]
    assert "recording the step failed" in notes[0].lower()


def test_multiple_pages_per_app_capture_all_with_position_suffixes(tmp_path: Path) -> None:
    admin_page = _FakePage()
    shop_p1 = _FakePage()
    shop_p2 = _FakePage()
    fake = _FakeItem(case_id="POP-1", run_dir=tmp_path)
    token = bind_item(
        fake.as_item(),
        clock=_FakeClock(),
        pages=lambda _item: [("admin", admin_page), ("shop", shop_p1), ("shop", shop_p2)],
        screenshots_enabled=True,
    )
    try:

        def _fail() -> None:
            with step("Check popup"):
                raise AssertionError("popup mismatch")

        with pytest.raises(AssertionError, match="popup mismatch"):
            _fail()
    finally:
        reset_item(token)

    record = case_record(fake.as_item())
    assert record.steps[0].screenshots == [
        "artifacts/POP-1_s1_admin.png",
        "artifacts/POP-1_s1_shop-p1.png",
        "artifacts/POP-1_s1_shop-p2.png",
    ]
    for rel in record.steps[0].screenshots:
        assert (tmp_path / rel).is_file()


def test_symlinked_artifacts_folder_refuses_screenshot_without_hiding_step_error(
    tmp_path: Path,
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    try:
        (run_dir / "artifacts").symlink_to(outside, target_is_directory=True)
    except OSError, NotImplementedError:
        pytest.skip("symlinks are not supported in this environment")

    page = _FakePage()
    fake = _FakeItem(case_id="SYM-1", run_dir=run_dir)
    token = bind_item(
        fake.as_item(),
        clock=_FakeClock(),
        pages=lambda _item: [("shop", page)],
        screenshots_enabled=True,
    )
    try:

        def _fail() -> None:
            with step("Fail with symlinked artifacts"):
                raise AssertionError("real step failure")

        with pytest.raises(AssertionError, match="real step failure"):
            _fail()
    finally:
        reset_item(token)

    assert case_record(fake.as_item()).steps[0].screenshots == []
    assert page.saved_paths == []
    assert list(outside.iterdir()) == []


def test_symlinked_screenshot_file_refuses_overwrite_without_hiding_step_error(
    tmp_path: Path,
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    outside_file = outside / "target.png"
    outside_file.write_bytes(b"do-not-overwrite")
    run_dir = tmp_path / "run"
    artifacts_dir = run_dir / "artifacts"
    artifacts_dir.mkdir(parents=True)
    try:
        (artifacts_dir / "SYM-2_s1_shop.png").symlink_to(outside_file)
    except OSError, NotImplementedError:
        pytest.skip("symlinks are not supported in this environment")

    page = _FakePage()
    fake = _FakeItem(case_id="SYM-2", run_dir=run_dir)
    token = bind_item(
        fake.as_item(),
        clock=_FakeClock(),
        pages=lambda _item: [("shop", page)],
        screenshots_enabled=True,
    )
    try:

        def _fail() -> None:
            with step("Fail with symlinked file"):
                raise AssertionError("real step failure")

        with pytest.raises(AssertionError, match="real step failure"):
            _fail()
    finally:
        reset_item(token)

    assert case_record(fake.as_item()).steps[0].screenshots == []
    assert page.saved_paths == []
    assert outside_file.read_bytes() == b"do-not-overwrite"


def test_record_phase_report_records_failures_with_phase_and_masking(tmp_path: Path) -> None:
    secret_val = "TopSecretPhase99"
    fake = _FakeItem(masker=Masker([secret_val], project_root=tmp_path))
    item = fake.as_item()

    record_phase_report(
        item,
        cast(pytest.TestReport, _FakeReport(when="setup", failed=False)),
    )
    assert case_record(item).failures == []
    assert case_record(item).status == "passed"

    record_phase_report(
        item,
        cast(
            pytest.TestReport,
            _FakeReport(
                when="setup",
                failed=True,
                longreprtext=f"File {tmp_path}/conftest.py: bad {secret_val}",
            ),
        ),
    )
    assert case_record(item).status == "error"

    record_phase_report(
        item,
        cast(
            pytest.TestReport,
            _FakeReport(when="call", failed=True, longreprtext=f"assert {secret_val}"),
        ),
    )
    assert case_record(item).status == "error"
    record_phase_report(
        item,
        cast(
            pytest.TestReport,
            _FakeReport(when="teardown", failed=True, longreprtext="cleanup boom"),
        ),
    )

    failures = case_record(item).failures
    assert case_record(item).status == "error"
    assert [f.phase for f in failures] == ["setup", "case", "teardown"]
    assert failures[0] == FailureRecord(phase="setup", message=f"File conftest.py: bad {MASK}")
    assert failures[1] == FailureRecord(phase="case", message=f"assert {MASK}")
    assert failures[2] == FailureRecord(phase="teardown", message="cleanup boom")


@pytest.mark.parametrize(
    ("reports", "expected_status", "expected_phases"),
    [
        (
            [_FakeReport("setup"), _FakeReport("call"), _FakeReport("teardown")],
            "passed",
            [],
        ),
        (
            [_FakeReport("setup", skipped=True), _FakeReport("teardown")],
            "skipped",
            [],
        ),
        (
            [_FakeReport("setup"), _FakeReport("call", skipped=True), _FakeReport("teardown")],
            "skipped",
            [],
        ),
        (
            [
                _FakeReport("setup"),
                _FakeReport("call", failed=True, longreprtext="body boom"),
                _FakeReport("teardown"),
            ],
            "failed",
            ["case"],
        ),
        (
            [
                _FakeReport("setup"),
                _FakeReport("call", failed=True, longreprtext="body boom"),
                _FakeReport("teardown", skipped=True),
            ],
            "failed",
            ["case"],
        ),
        (
            [
                _FakeReport("setup"),
                _FakeReport("call", failed=True, longreprtext="body boom"),
                _FakeReport("teardown", failed=True, longreprtext="cleanup boom"),
            ],
            "error",
            ["case", "teardown"],
        ),
        (
            [
                _FakeReport("setup"),
                _FakeReport("call"),
                _FakeReport("teardown", failed=True, longreprtext="teardown boom"),
            ],
            "error",
            ["teardown"],
        ),
        (
            [
                _FakeReport("setup"),
                _FakeReport("call", skipped=True),
                _FakeReport("teardown", failed=True, longreprtext="teardown boom"),
            ],
            "error",
            ["teardown"],
        ),
        (
            [_FakeReport("setup"), _FakeReport("call"), _FakeReport("teardown", skipped=True)],
            "skipped",
            [],
        ),
    ],
    ids=[
        "all-passed",
        "setup-skipped",
        "call-skipped-or-xfail",
        "call-failed",
        "call-failed-teardown-skipped",
        "call-and-teardown-failed",
        "teardown-only-failed",
        "call-skipped-teardown-failed",
        "call-passed-teardown-skipped",
    ],
)
def test_record_phase_report_status_precedence(
    reports: list[_FakeReport],
    expected_status: str,
    expected_phases: list[str],
) -> None:
    fake = _FakeItem()
    item = fake.as_item()

    for report in reports:
        record_phase_report(item, cast(pytest.TestReport, report))

    record = case_record(item)
    assert record.status == expected_status
    assert [f.phase for f in record.failures] == expected_phases


def test_trace_names_preserve_app_underscores() -> None:
    assert trace_filename("ORD-1", "", "shop") != trace_filename("ORD-1", "", "shop_")
