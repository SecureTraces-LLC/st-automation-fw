"""Handing a case's browser to a person, and the files that tell the dashboard a case waits.

While a case waits, `<run files>/waiting/<key>.json` describes it and `<key>.png` shows the page.
The dashboard answers with `<key>.answer` ("continue" or "fail"). All three are removed when the
wait ends. They stay in the run's local work folder and are never published.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import secrets
import sqlite3
import tempfile
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal, Protocol

import pytest
from playwright.sync_api import Error as PlaywrightError

from sta_fw.case_timeout import case_time_paused, format_duration
from sta_fw.database import connect_readonly, database_path
from sta_fw.desktop import flash_browser_window, notify
from sta_fw.files import (
    FileReadError,
    read_unlinked_bounded,
    unlinked_file,
    write_bytes_atomic,
    write_inside,
)
from sta_fw.markers import CATALOGUE_ENTRY_KEY
from sta_fw.masking import MASKER_KEY
from sta_fw.runs import RUN_KEY, is_run_id, run_files_dir
from sta_fw.steps import item_case_and_variant, may_capture_screenshots

type Answer = Literal["continue", "fail"]
type Notifier = Callable[[str, str], object]
type WindowFlasher = Callable[["HandOverPage"], object]

WAITING_DIRNAME = "waiting"
# How long a case waits for a person before it fails, so a run nobody watches still ends.
PERSON_WAIT_LIMIT = timedelta(minutes=30)
POLL_MS = 500
_KEY_RE = re.compile(r"[a-f0-9]{16}")
_PARTIAL_RE = re.compile(r"\.[a-f0-9]{16}-[^/\\]*\.tmp")
_MAX_REQUEST_BYTES = 64_000
_MAX_SCREENSHOT_BYTES = 10_000_000
_MAX_ANSWER_BYTES = 64
_ANSWERS: frozenset[str] = frozenset({"continue", "fail"})
_REMOVE_ATTEMPTS = 20
_REMOVE_PAUSE_S = 0.05


def new_waiting_key() -> str:
    """A key of its own for each wait, so an answer meant for an earlier wait of the same case
    finds nothing to answer."""
    return secrets.token_hex(8)


def _waiting_file(key: str, suffix: str) -> Path:
    if _KEY_RE.fullmatch(key) is None:
        raise ValueError("not a waiting key")
    return Path(WAITING_DIRNAME, f"{key}{suffix}")


@dataclass(frozen=True)
class WaitingCase:
    """One case that waits for a person, as the dashboard shows it."""

    run_id: str
    key: str
    case_id: str
    variant_id: str
    case_title: str
    app: str
    blocker: str
    since: datetime
    has_screenshot: bool


class WaitingRequest:
    """The files of one wait, written by the case and removed when the wait ends."""

    def __init__(self, files_dir: Path, key: str) -> None:
        self.files_dir = files_dir
        self.key = key

    @classmethod
    def open(
        cls,
        files_dir: Path,
        key: str,
        *,
        case_id: str,
        variant_id: str,
        case_title: str,
        app: str,
        blocker: str,
        screenshot: bytes | None,
        now: datetime | None = None,
    ) -> WaitingRequest:
        request = cls(files_dir, key)
        request.close()
        try:
            request._fill(screenshot, case_id, variant_id, case_title, app, blocker, now)
        except BaseException:
            # A screenshot without its description would never be shown or removed.
            request.close()
            raise
        return request

    def _fill(
        self,
        screenshot: bytes | None,
        case_id: str,
        variant_id: str,
        case_title: str,
        app: str,
        blocker: str,
        now: datetime | None,
    ) -> None:
        if screenshot is not None:
            self._write(".png", screenshot)
        details = {
            "case_id": case_id,
            "variant_id": variant_id,
            "case_title": case_title,
            "app": app,
            "blocker": blocker,
            "since": (now or datetime.now(UTC)).isoformat(),
            "screenshot": screenshot is not None,
        }
        # Written last: once it exists, the dashboard shows the case and may answer.
        self._write(".json", json.dumps(details).encode("utf-8"))

    def _write(self, suffix: str, data: bytes) -> None:
        target = self.files_dir / _waiting_file(self.key, suffix)
        write_inside(target, self.files_dir, lambda path: write_bytes_atomic(path, data))

    def answer(self) -> Answer | None:
        return read_answer(self.files_dir, self.key)

    def close(self) -> None:
        # The description first, so the dashboard stops offering an answer before the rest goes.
        for suffix in (".json", ".png", ".answer"):
            _remove(self.files_dir / _waiting_file(self.key, suffix), self.files_dir)


def _remove(path: Path, files_dir: Path) -> None:
    # On Windows a file the dashboard is reading cannot be removed; it reads for milliseconds.
    for attempt in range(_REMOVE_ATTEMPTS):
        try:
            unlinked_file(files_dir, path.relative_to(files_dir)).unlink()
        except PermissionError:
            if attempt + 1 < _REMOVE_ATTEMPTS:
                time.sleep(_REMOVE_PAUSE_S)
        except OSError:
            return
        else:
            return


def _read(files_dir: Path, key: str, suffix: str, max_bytes: int) -> bytes | None:
    try:
        return read_unlinked_bounded(files_dir, _waiting_file(key, suffix), max_bytes=max_bytes)
    except OSError, FileReadError, ValueError:
        return None


def read_answer(files_dir: Path, key: str) -> Answer | None:
    raw = _read(files_dir, key, ".answer", _MAX_ANSWER_BYTES)
    text = None if raw is None else raw.decode("utf-8", "replace").strip()
    if text == "continue":
        return "continue"
    if text == "fail":
        return "fail"
    return None


def _create_new(path: Path, data: bytes) -> None:
    """Publishes the whole of `data` at `path` unless something is there already
    (FileExistsError), so a writer cut short never leaves a part that blocks later answers."""
    fd, name = tempfile.mkstemp(prefix=f".{path.stem}-", suffix=".tmp", dir=path.parent)
    partial = Path(name)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
        os.link(partial, path)
    finally:
        partial.unlink(missing_ok=True)


def write_answer(files_dir: Path, key: str, answer: Answer) -> bool:
    """Answers a waiting case; False when it no longer waits, was already answered (the first
    answer counts, say from another dashboard tab), or the answer cannot be written."""
    if answer not in _ANSWERS or _read(files_dir, key, ".json", _MAX_REQUEST_BYTES) is None:
        return False
    target = files_dir / _waiting_file(key, ".answer")
    try:
        write_inside(target, files_dir, lambda path: _create_new(path, answer.encode()))
    except OSError:
        return False
    return True


def clear_waiting(files_dir: Path) -> None:
    """Removes every wait's files of a run, for a run that ended without its cases closing
    them (a Stop)."""
    try:
        names = [entry.name for entry in (files_dir / WAITING_DIRNAME).iterdir()]
    except OSError:
        return
    for name in names:
        key, dot, suffix = name.partition(".")
        if dot and _KEY_RE.fullmatch(key) is not None and suffix in ("json", "png", "answer"):
            _remove(files_dir / _waiting_file(key, f".{suffix}"), files_dir)
        elif _PARTIAL_RE.fullmatch(name) is not None:
            # A write that a Stop cut short, before its rename (see files.write_bytes_atomic).
            _remove(files_dir / WAITING_DIRNAME / name, files_dir)


def read_screenshot(files_dir: Path, key: str) -> bytes | None:
    return _read(files_dir, key, ".png", _MAX_SCREENSHOT_BYTES)


def _text(raw: dict[str, object], name: str) -> str:
    value = raw.get(name)
    if not isinstance(value, str):
        raise ValueError(name)
    return value


def _parse_request(run_id: str, key: str, data: bytes) -> WaitingCase | None:
    try:
        raw: object = json.loads(data)
        if not isinstance(raw, dict):
            return None
        since = datetime.fromisoformat(_text(raw, "since"))
        return WaitingCase(
            run_id=run_id,
            key=key,
            case_id=_text(raw, "case_id"),
            variant_id=_text(raw, "variant_id"),
            case_title=_text(raw, "case_title"),
            app=_text(raw, "app"),
            blocker=_text(raw, "blocker"),
            since=since if since.tzinfo is not None else since.replace(tzinfo=UTC),
            has_screenshot=raw.get("screenshot") is True,
        )
    except ValueError:
        return None


def read_waiting(files_dir: Path, run_id: str) -> list[WaitingCase]:
    """The cases of one run that wait for a person, oldest first."""
    try:
        folder = files_dir / WAITING_DIRNAME
        names = sorted(entry.name for entry in folder.iterdir())
    except OSError:
        return []
    found: list[WaitingCase] = []
    for name in names:
        key, dot, suffix = name.partition(".")
        if suffix != "json" or not dot or _KEY_RE.fullmatch(key) is None:
            continue
        data = _read(files_dir, key, ".json", _MAX_REQUEST_BYTES)
        waiting = None if data is None else _parse_request(run_id, key, data)
        if waiting is not None:
            found.append(waiting)
    return sorted(found, key=lambda case: case.since)


def running_run_ids(work: Path) -> list[str]:
    db_path = database_path(work)
    if not db_path.is_file():
        return []
    try:
        with contextlib.closing(connect_readonly(db_path)) as conn:
            rows = conn.execute(
                "SELECT run_id FROM runs WHERE state = 'running' ORDER BY started_at"
            ).fetchall()
    except sqlite3.Error, OSError:
        return []
    return [str(row["run_id"]) for row in rows if is_run_id(str(row["run_id"]))]


def waiting_cases(work: Path) -> list[WaitingCase]:
    """Every case of a running run in this work folder that waits for a person."""
    return [
        case
        for run_id in running_run_ids(work)
        for case in read_waiting(run_files_dir(work, run_id), run_id)
    ]


class HandOverPage(Protocol):
    """The part of a Playwright page a hand-over uses."""

    def bring_to_front(self) -> None: ...

    def evaluate(self, expression: str, arg: object = None) -> object: ...

    def screenshot(self) -> bytes: ...

    def wait_for_timeout(self, timeout: float) -> None: ...


@dataclass(frozen=True)
class CaseLink:
    """What an app needs to know about the case it serves to hand it to a person."""

    item: pytest.Item | None = None
    person_present: bool = False
    project_name: str = ""
    flash_window: bool = False
    screenshots_on_failure: bool = True

    @property
    def files_dir(self) -> Path | None:
        if self.item is None:
            return None
        run_ctx = self.item.config.stash.get(RUN_KEY, None)
        return None if run_ctx is None else run_ctx.files_dir

    def identity(self) -> tuple[str, str, str]:
        if self.item is None:
            return "", "", ""
        case_id, variant_id = item_case_and_variant(self.item)
        entry = self.item.stash.get(CATALOGUE_ENTRY_KEY, None)
        return case_id, variant_id, case_id if entry is None else entry.case_title

    def mask(self, text: str) -> str:
        masker = None if self.item is None else self.item.config.stash.get(MASKER_KEY, None)
        return text if masker is None else masker.mask_whole(text)


_NEEDS_A_PERSON = "Needs a person: "
_FAILED_BY_A_PERSON = "Failed by a person while it waited: "
_NOBODY_FINISHED_RE = re.compile(r"No one finished this within ([^:\n]+): ")

type PersonOutcome = Literal["needed", "failed", "timed_out"]


def needs_a_person(blocker: str) -> str:
    return f"{_NEEDS_A_PERSON}{blocker}. Run with a visible browser to finish it yourself"


def failed_by_a_person(blocker: str) -> str:
    return f"{_FAILED_BY_A_PERSON}{blocker}"


def nobody_finished(waited: str, blocker: str) -> str:
    return f"No one finished this within {waited}: {blocker}"


def person_outcome(message: str | None) -> tuple[PersonOutcome, str] | None:
    """Which of the three hand-over endings a failure message holds, with how long it waited.

    The waited time is empty except for "timed_out". None when no person was involved.
    """
    text = message or ""
    if _NEEDS_A_PERSON in text:
        return "needed", ""
    if _FAILED_BY_A_PERSON in text:
        return "failed", ""
    if (match := _NOBODY_FINISHED_RE.search(text)) is not None:
        return "timed_out", match.group(1).strip()
    return None


@contextlib.contextmanager
def _waiting_files(
    link: CaseLink, page: HandOverPage, app: str, blocker: str
) -> Iterator[WaitingRequest | None]:
    files_dir = link.files_dir
    if files_dir is None or link.item is None:
        yield None
        return
    screenshot: bytes | None = None
    if may_capture_screenshots(link.item, enabled=link.screenshots_on_failure):
        with contextlib.suppress(PlaywrightError):
            screenshot = page.screenshot()
    case_id, variant_id, title = link.identity()
    try:
        request = WaitingRequest.open(
            files_dir,
            new_waiting_key(),
            case_id=link.mask(case_id),
            variant_id=link.mask(variant_id),
            case_title=link.mask(title),
            app=app,
            blocker=link.mask(blocker),
            screenshot=screenshot,
        )
    except OSError:
        # The person can still finish in the browser; only the dashboard's notice is missing.
        yield None
        return
    try:
        yield request
    finally:
        request.close()


def wait_for_person(
    page: HandOverPage,
    blocker: str,
    *,
    app: str,
    link: CaseLink,
    done: Callable[[], bool] | None = None,
    notifier: Notifier = notify,
    flasher: WindowFlasher = flash_browser_window,
    limit: timedelta = PERSON_WAIT_LIMIT,
    clock: Callable[[], float] = time.monotonic,
) -> bool:
    """Waits until `done` holds (True) or the person presses Continue (False).

    Fails the case at once when no person can see the browser, when the person presses Fail,
    and after `limit`. The case time limit stands still meanwhile.
    """
    if not link.person_present:
        pytest.fail(link.mask(needs_a_person(blocker)), pytrace=False)
    with case_time_paused(link.item), _waiting_files(link, page, app, blocker) as request:
        _, _, title = link.identity()
        heading = f"{link.project_name or 'Automation'}: a case needs you"
        notifier(
            link.mask(heading),
            link.mask(f"{title or app} ({app}): {blocker}. Finish it in the browser window."),
        )
        with contextlib.suppress(PlaywrightError):
            page.bring_to_front()
        if link.flash_window:
            flasher(page)
        ends = clock() + limit.total_seconds()
        while True:
            if done is not None and done():
                return True
            answer = None if request is None else request.answer()
            if answer == "continue":
                return False
            if answer == "fail":
                pytest.fail(link.mask(failed_by_a_person(blocker)), pytrace=False)
            if clock() >= ends:
                waited = format_duration(limit)
                pytest.fail(link.mask(nobody_finished(waited, blocker)), pytrace=False)
            page.wait_for_timeout(POLL_MS)
