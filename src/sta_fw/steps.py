"""Step recording, screenshot capture on step failure, safe artifact names and phase failures."""

from __future__ import annotations

import contextlib
import hashlib
import re
import traceback
from collections import Counter
from collections.abc import Callable, Iterator, Sequence
from contextvars import ContextVar, Token
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol

import pytest

from sta_fw.config import NO_SCREENSHOTS_TAG
from sta_fw.files import write_inside
from sta_fw.masking import MASKER_KEY, Masker
from sta_fw.records import CaseStatus, FailurePhase, FailureRecord, StepRecord, case_record
from sta_fw.runs import RUN_KEY
from sta_fw.waiting import last_attempts, reset_last_attempts

MAX_STEP_TITLE_LEN = 200
_MAX_FILENAME_LEN = 80
_SAFE_SEGMENT_RE = re.compile(r"[^A-Za-z0-9_-]+")

_PHASE_MAP: dict[str, FailurePhase] = {
    "setup": "setup",
    "call": "case",
    "teardown": "teardown",
}

_STATUS_RANK: dict[CaseStatus, int] = {
    "passed": 0,
    "skipped": 1,
    "failed": 2,
    "error": 3,
}

_SKIP_OUTCOMES: tuple[type[BaseException], ...] = (
    pytest.skip.Exception,
    pytest.xfail.Exception,
)
_FAILED_OUTCOMES: tuple[type[BaseException], ...] = (
    AssertionError,
    pytest.fail.Exception,
)
_NO_SCREENSHOT_OUTCOMES: tuple[type[BaseException], ...] = (
    KeyboardInterrupt,
    SystemExit,
    pytest.exit.Exception,
    *_SKIP_OUTCOMES,
)


class ScreenshotPage(Protocol):
    def screenshot(self, *, path: Path) -> object: ...


type PageProvider = Callable[[pytest.Item], Sequence[tuple[str, ScreenshotPage]]]


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _utc_from(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


@dataclass
class _StepContext:
    item: pytest.Item
    clock: Callable[[], datetime] = _utc_now
    pages: PageProvider | None = None
    screenshots_enabled: bool = True
    in_step: bool = False


_step_context: ContextVar[_StepContext | None] = ContextVar("sta_fw_step_context", default=None)


def bind_item(
    item: pytest.Item,
    *,
    clock: Callable[[], datetime] = _utc_now,
    pages: PageProvider | None = None,
    screenshots_enabled: bool = True,
) -> Token[_StepContext | None]:
    return _step_context.set(
        _StepContext(
            item=item,
            clock=clock,
            pages=pages,
            screenshots_enabled=screenshots_enabled,
        )
    )


def reset_item(token: Token[_StepContext | None]) -> None:
    _step_context.reset(token)


def validate_step_title(title: str) -> str:
    if not isinstance(title, str) or "\n" in title or "\r" in title:
        raise ValueError("step title must be a single line of 1 to 200 characters")
    cleaned = title.strip()
    if not (1 <= len(cleaned) <= MAX_STEP_TITLE_LEN):
        raise ValueError("step title must be 1 to 200 characters")
    return cleaned


def item_case_and_variant(item: pytest.Item) -> tuple[str, str]:
    mark = item.get_closest_marker("case_id")
    if mark is not None and mark.args and isinstance(mark.args[0], str) and mark.args[0].strip():
        case_id = mark.args[0].strip()
    else:
        case_id = item.name
    callspec: object = getattr(item, "callspec", None)
    raw_variant: object = getattr(callspec, "id", "") if callspec is not None else ""
    variant_id = str(raw_variant) if raw_variant else ""
    return case_id, variant_id


def _safe_segment(raw: str, *, fallback: str) -> str:
    cleaned = _SAFE_SEGMENT_RE.sub("_", raw).strip("_-")
    return cleaned or fallback


def _short_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:8]


def _build_safe_filename(case_id: str, variant_id: str, suffix: str, ext: str) -> str:
    safe_case = _safe_segment(case_id, fallback="case")
    tail = f"{suffix}{ext}"
    if variant_id:
        safe_var = _safe_segment(variant_id, fallback="")
        # Always end the variant with a hash of the exact id so case-insensitive file systems
        # and variant/app underscore boundaries cannot collide.
        digest = _short_hash(variant_id)
        var_part = f"{safe_var}_{digest}" if safe_var else f"v{digest}"
        candidate = f"{safe_case}_{var_part}{tail}"
        if len(candidate) <= _MAX_FILENAME_LEN:
            return candidate
        budget = _MAX_FILENAME_LEN - len(safe_case) - 1 - len(tail)
        if budget >= len(digest) + 2:
            trimmed = safe_var[: budget - len(digest) - 1].rstrip("_-")
            var_part = f"{trimmed}_{digest}" if trimmed else f"v{digest}"
            return f"{safe_case}_{var_part}{tail}"
        full_digest = _short_hash(f"{case_id}|{variant_id}|{suffix}")
        stem_budget = _MAX_FILENAME_LEN - len(ext) - len(full_digest) - 1
        stem = f"{safe_case}_{var_part}{suffix}"[:stem_budget].rstrip("_-.") or "file"
        return f"{stem}_{full_digest}{ext}"

    candidate = f"{safe_case}{tail}"
    if len(candidate) <= _MAX_FILENAME_LEN:
        return candidate
    full_digest = _short_hash(f"{case_id}|{suffix}")
    stem_budget = _MAX_FILENAME_LEN - len(ext) - len(full_digest) - 1
    stem = f"{safe_case}{suffix}"[:stem_budget].rstrip("_-.") or "file"
    return f"{stem}_{full_digest}{ext}"


def artifact_filename(
    case_id: str,
    variant_id: str,
    order: int,
    app_name: str,
    *,
    page_index: int | None = None,
) -> str:
    if page_index is not None and page_index < 1:
        raise ValueError("page_index must be at least 1")
    safe_app = _safe_segment(app_name, fallback="app")
    page_suffix = "" if page_index is None else f"-p{page_index}"
    suffix = f"_s{order}_{safe_app}{page_suffix}"
    return _build_safe_filename(case_id, variant_id, suffix, ".png")


def trace_filename(case_id: str, variant_id: str, app_name: str) -> str:
    safe_app = _SAFE_SEGMENT_RE.sub("_", app_name) or "app"
    return _build_safe_filename(case_id, variant_id, f"_{safe_app}", ".zip")


def _item_masker(item: pytest.Item) -> Masker:
    masker = item.config.stash.get(MASKER_KEY, None)
    return Masker(()) if masker is None else masker


def _format_exception(exc: BaseException) -> str:
    return "".join(traceback.format_exception_only(exc)).strip()


def _save_screenshot(page: ScreenshotPage, target: Path, files_dir: Path) -> None:
    def _capture(safe_path: Path) -> None:
        page.screenshot(path=safe_path)

    write_inside(target, files_dir, _capture)


def may_capture_screenshots(item: pytest.Item, *, enabled: bool) -> bool:
    """Whether a screenshot of this case's pages may be taken: the project allows failure
    screenshots and the case is not tagged as showing sensitive screens."""
    return enabled and item.get_closest_marker(NO_SCREENSHOTS_TAG) is None


def _capture_step_screenshots(
    ctx: _StepContext, step_record: StepRecord, error: BaseException
) -> None:
    item = ctx.item
    if ctx.pages is None or not may_capture_screenshots(item, enabled=ctx.screenshots_enabled):
        return
    run_ctx = item.config.stash.get(RUN_KEY, None)
    if run_ctx is None:
        return
    pages = ctx.pages(item)
    if not pages:
        return

    case_id, variant_id = item_case_and_variant(item)
    artifacts_dir = run_ctx.files_dir / "artifacts"
    totals = Counter(app_name for app_name, _ in pages)
    positions: dict[str, int] = {}
    for app_name, page in pages:
        position = positions.get(app_name, 0) + 1
        positions[app_name] = position
        page_index = position if totals[app_name] > 1 else None
        filename = artifact_filename(
            case_id,
            variant_id,
            step_record.order,
            app_name,
            page_index=page_index,
        )
        target = artifacts_dir / filename
        try:
            _save_screenshot(page, target, run_ctx.files_dir)
        except Exception as exc:
            error.add_note(f"Capturing a step screenshot failed ({type(exc).__name__})")
        else:
            step_record.screenshots.append(f"artifacts/{filename}")


def _phase_status(report: pytest.TestReport) -> CaseStatus:
    if report.failed:
        return "error" if report.when in ("setup", "teardown") else "failed"
    if report.skipped:
        return "skipped"
    return "passed"


def record_phase_report(item: pytest.Item, report: pytest.TestReport) -> None:
    phase = _PHASE_MAP.get(report.when)
    if phase is None:
        return
    record = case_record(item)
    phase_status = _phase_status(report)
    if _STATUS_RANK[phase_status] > _STATUS_RANK[record.status]:
        record.status = phase_status
    if not report.failed:
        return
    raw = report.longreprtext
    if not raw:
        raw = str(report.longrepr) if report.longrepr is not None else "failed"
    masker = _item_masker(item)
    record.failures.append(FailureRecord(phase=phase, message=masker.mask_error(raw)))


@contextlib.contextmanager
def step(title: str) -> Iterator[None]:
    """Record one named step on the running test case."""
    cleaned_title = validate_step_title(title)
    ctx = _step_context.get()
    if ctx is None:
        raise RuntimeError("step() can only be used inside a test case")
    if ctx.in_step:
        raise RuntimeError("step() cannot be nested inside another step")

    item = ctx.item
    masker = _item_masker(item)
    record = case_record(item)
    step_record = StepRecord(
        order=len(record.steps) + 1,
        title=masker.mask(cleaned_title),
        start=_utc_from(ctx.clock()),
    )
    record.steps.append(step_record)
    reset_last_attempts()

    ctx.in_step = True
    try:
        item.ihook.sta_fw_step_started(item=item, step=step_record)
        try:
            yield
        except BaseException as exc:
            step_record.end = _utc_from(ctx.clock())
            step_record.eventually_attempts = last_attempts()
            if isinstance(exc, _SKIP_OUTCOMES):
                step_record.status = "skipped"
            elif isinstance(exc, _FAILED_OUTCOMES):
                step_record.status = "failed"
            else:
                step_record.status = "error"
            step_record.error = masker.mask_error(_format_exception(exc))
            if not isinstance(exc, _NO_SCREENSHOT_OUTCOMES):
                try:
                    _capture_step_screenshots(ctx, step_record, exc)
                except Exception as record_exc:
                    exc.add_note(f"Recording the step failed ({type(record_exc).__name__})")
            try:
                item.ihook.sta_fw_step_finished(item=item, step=step_record)
            except (
                Exception,
                pytest.skip.Exception,
                pytest.xfail.Exception,
                pytest.fail.Exception,
            ) as record_exc:
                exc.add_note(f"Recording the step failed ({type(record_exc).__name__})")
            raise
        else:
            step_record.end = _utc_from(ctx.clock())
            step_record.eventually_attempts = last_attempts()
            step_record.status = "passed"
            item.ihook.sta_fw_step_finished(item=item, step=step_record)
    finally:
        ctx.in_step = False
