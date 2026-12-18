from __future__ import annotations

import json
import os
import sqlite3
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

import pytest

from sta_fw.case_timeout import _CaseTimeoutPlugin
from sta_fw.database import connect_database, database_path, ensure_database
from sta_fw.files import write_bytes_atomic
from sta_fw.handover import (
    WAITING_DIRNAME,
    CaseLink,
    WaitingRequest,
    _create_new,
    clear_waiting,
    needs_a_person,
    new_waiting_key,
    read_answer,
    read_screenshot,
    read_waiting,
    running_run_ids,
    wait_for_person,
    waiting_cases,
    write_answer,
)
from sta_fw.masking import MASKER_KEY, Masker
from sta_fw.recorder import RunMetadata, RunRecorder
from sta_fw.runs import RUN_KEY, RunContext, run_files_dir

_NODEID = "workflows/sales/orders/test_orders.py::test_place_order"
_KEY = "0123456789abcdef"
_BLOCKER = "A one-time code is needed"
_SINCE = datetime(2026, 12, 18, 9, 0, tzinfo=UTC)


def _open(files_dir: Path, key: str = _KEY, **changes: object) -> WaitingRequest:
    details: dict[str, object] = {
        "case_id": "ORD-1",
        "variant_id": "card",
        "case_title": "Place an order",
        "app": "shop",
        "blocker": _BLOCKER,
        "screenshot": b"png-bytes",
        "now": _SINCE,
    }
    details.update(changes)
    return WaitingRequest.open(files_dir, key, **details)  # type: ignore[arg-type]


def _answer_waiting(files_dir: Path, answer: str) -> None:
    [case] = read_waiting(files_dir, _RUNNING)
    write_answer(files_dir, case.key, answer)  # type: ignore[arg-type]


def _names(files_dir: Path) -> list[str]:
    folder = files_dir / WAITING_DIRNAME
    return sorted(entry.name for entry in folder.iterdir()) if folder.is_dir() else []


def test_each_wait_gets_a_new_16_digit_hex_key() -> None:
    keys = {new_waiting_key() for _ in range(20)}

    assert len(keys) == 20
    assert {len(key) for key in keys} == {16}
    assert all(int(key, 16) >= 0 for key in keys)


def test_opening_a_request_writes_the_description_and_the_screenshot(tmp_path: Path) -> None:
    _open(tmp_path)

    assert _names(tmp_path) == [f"{_KEY}.json", f"{_KEY}.png"]
    details = json.loads((tmp_path / WAITING_DIRNAME / f"{_KEY}.json").read_bytes())
    assert details == {
        "case_id": "ORD-1",
        "variant_id": "card",
        "case_title": "Place an order",
        "app": "shop",
        "blocker": _BLOCKER,
        "since": _SINCE.isoformat(),
        "screenshot": True,
    }
    assert read_screenshot(tmp_path, _KEY) == b"png-bytes"


def test_a_request_without_a_screenshot_writes_no_image(tmp_path: Path) -> None:
    _open(tmp_path, screenshot=None)

    assert _names(tmp_path) == [f"{_KEY}.json"]
    assert read_screenshot(tmp_path, _KEY) is None
    [case] = read_waiting(tmp_path, "run")
    assert case.has_screenshot is False


def test_an_answer_is_read_back_and_closing_removes_all_three_files(tmp_path: Path) -> None:
    request = _open(tmp_path)
    assert request.answer() is None

    assert write_answer(tmp_path, _KEY, "continue") is True

    assert request.answer() == "continue"
    assert _names(tmp_path) == [f"{_KEY}.answer", f"{_KEY}.json", f"{_KEY}.png"]
    request.close()
    assert _names(tmp_path) == []


def test_closing_a_request_that_was_never_opened_is_quiet(tmp_path: Path) -> None:
    WaitingRequest(tmp_path, _KEY).close()


def test_a_failed_description_write_leaves_no_screenshot_behind(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:

    def _write(path: Path, data: bytes) -> None:
        if path.suffix == ".json":
            raise OSError("disk full")
        write_bytes_atomic(path, data)

    monkeypatch.setattr("sta_fw.handover.write_bytes_atomic", _write)

    with pytest.raises(OSError, match="disk full"):
        _open(tmp_path)

    assert _names(tmp_path) == []


def test_a_second_answer_is_refused_and_the_first_one_stays(tmp_path: Path) -> None:
    _open(tmp_path)

    assert write_answer(tmp_path, _KEY, "continue") is True
    assert write_answer(tmp_path, _KEY, "fail") is False

    assert read_answer(tmp_path, _KEY) == "continue"


def test_an_answer_for_an_earlier_wait_of_the_same_case_finds_nothing(tmp_path: Path) -> None:
    earlier = new_waiting_key()
    _open(tmp_path, earlier).close()
    later = new_waiting_key()
    request = _open(tmp_path, later)

    assert write_answer(tmp_path, earlier, "continue") is False

    assert request.answer() is None
    assert _names(tmp_path) == [f"{later}.json", f"{later}.png"]


def test_clearing_the_waiting_files_removes_every_wait_and_nothing_else(tmp_path: Path) -> None:
    first, second = new_waiting_key(), new_waiting_key()
    _open(tmp_path, first)
    _open(tmp_path, second)
    write_answer(tmp_path, second, "fail")
    folder = tmp_path / WAITING_DIRNAME
    (folder / "notes.txt").write_text("keep", encoding="utf-8")
    (tmp_path / "keep.json").write_text("{}", encoding="utf-8")

    clear_waiting(tmp_path)

    assert _names(tmp_path) == ["notes.txt"]
    assert (tmp_path / "keep.json").is_file()


def test_clearing_also_removes_a_write_a_stop_cut_short(tmp_path: Path) -> None:
    _open(tmp_path)
    folder = tmp_path / WAITING_DIRNAME
    (folder / f".{_KEY}-x.tmp").write_bytes(b"half")
    (folder / ".notes-x.tmp").write_bytes(b"keep")
    (folder / f"{_KEY}-x.tmp").write_bytes(b"keep")

    clear_waiting(tmp_path)

    assert _names(tmp_path) == [".notes-x.tmp", f"{_KEY}-x.tmp"]


def _listed(folder: Path) -> list[str]:
    return sorted(entry.name for entry in folder.iterdir())


def test_publishing_an_answer_leaves_no_temporary_file(tmp_path: Path) -> None:
    _create_new(tmp_path / "a.answer", b"continue")

    assert _listed(tmp_path) == ["a.answer"]
    assert (tmp_path / "a.answer").read_bytes() == b"continue"


def test_publishing_over_an_existing_answer_fails_keeps_it_and_leaves_no_temporary_file(
    tmp_path: Path,
) -> None:
    (tmp_path / "a.answer").write_bytes(b"continue")

    with pytest.raises(FileExistsError):
        _create_new(tmp_path / "a.answer", b"fail")

    assert _listed(tmp_path) == ["a.answer"]
    assert (tmp_path / "a.answer").read_bytes() == b"continue"


def test_a_failed_answer_write_leaves_no_file_and_a_later_answer_succeeds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _open(tmp_path)
    folder = tmp_path / WAITING_DIRNAME
    before = _listed(folder)
    real_fdopen = os.fdopen

    class _Failing:
        def __init__(self, stream: Any) -> None:
            self._stream = stream

        def __enter__(self) -> _Failing:
            return self

        def __exit__(self, *exc_info: object) -> None:
            self._stream.close()

        def write(self, _data: bytes) -> int:
            raise OSError("disk full")

    with monkeypatch.context() as patched:
        patched.setattr(os, "fdopen", lambda fd, mode: _Failing(real_fdopen(fd, mode)))
        assert write_answer(tmp_path, _KEY, "continue") is False

    assert _listed(folder) == before
    assert write_answer(tmp_path, _KEY, "fail") is True
    assert read_answer(tmp_path, _KEY) == "fail"
    assert _listed(folder) == sorted([*before, f"{_KEY}.answer"])


def test_clearing_without_a_waiting_folder_is_quiet(tmp_path: Path) -> None:
    clear_waiting(tmp_path)


def test_opening_again_clears_an_answer_left_by_an_earlier_wait(tmp_path: Path) -> None:
    _open(tmp_path)
    write_answer(tmp_path, _KEY, "fail")

    request = _open(tmp_path)

    assert request.answer() is None


@pytest.mark.parametrize("answer", ["continue", "fail"])
def test_each_answer_reads_back_as_written(tmp_path: Path, answer: str) -> None:
    _open(tmp_path)

    assert write_answer(tmp_path, _KEY, answer) is True  # type: ignore[arg-type]

    assert read_answer(tmp_path, _KEY) == answer


def test_answering_a_case_that_does_not_wait_is_refused(tmp_path: Path) -> None:
    assert write_answer(tmp_path, _KEY, "continue") is False
    assert _names(tmp_path) == []


def test_an_invalid_answer_is_refused_and_writes_nothing(tmp_path: Path) -> None:
    _open(tmp_path)

    assert write_answer(tmp_path, _KEY, "later") is False  # type: ignore[arg-type]

    assert read_answer(tmp_path, _KEY) is None
    assert f"{_KEY}.answer" not in _names(tmp_path)


def test_an_answer_for_a_bad_key_is_refused(tmp_path: Path) -> None:
    assert write_answer(tmp_path, "../../etc/passwd", "continue") is False
    assert read_answer(tmp_path, "../x") is None
    assert read_screenshot(tmp_path, "ABC") is None


@pytest.mark.parametrize("text", ["", "maybe", "continue now", "CONTINUE"])
def test_an_answer_file_with_other_text_is_no_answer(tmp_path: Path, text: str) -> None:
    _open(tmp_path)
    (tmp_path / WAITING_DIRNAME / f"{_KEY}.answer").write_text(text, encoding="utf-8")

    assert read_answer(tmp_path, _KEY) is None


def test_an_answer_with_surrounding_whitespace_still_counts(tmp_path: Path) -> None:
    _open(tmp_path)
    (tmp_path / WAITING_DIRNAME / f"{_KEY}.answer").write_text("fail\n", encoding="utf-8")

    assert read_answer(tmp_path, _KEY) == "fail"


def test_waiting_cases_of_a_run_are_listed_oldest_first_with_their_details(
    tmp_path: Path,
) -> None:
    later = "b0b0b0b0b0b0b0b0"
    earlier = "a0a0a0a0a0a0a0a0"
    _open(tmp_path, later, case_id="LATE", now=_SINCE + timedelta(minutes=5))
    _open(tmp_path, earlier, case_id="EARLY", now=_SINCE)

    found = read_waiting(tmp_path, "20261218T090000Z_HOST_aaaaaa")

    assert [case.case_id for case in found] == ["EARLY", "LATE"]
    first = found[0]
    assert first.run_id == "20261218T090000Z_HOST_aaaaaa"
    assert first.key == earlier
    assert first.variant_id == "card"
    assert first.case_title == "Place an order"
    assert first.app == "shop"
    assert first.blocker == _BLOCKER
    assert first.since == _SINCE
    assert first.has_screenshot is True


def test_a_time_without_a_zone_is_taken_as_utc(tmp_path: Path) -> None:
    _open(tmp_path, now=datetime(2026, 12, 18, 9, 0))

    [case] = read_waiting(tmp_path, "run")

    assert case.since == _SINCE


def test_read_waiting_without_a_waiting_folder_is_empty(tmp_path: Path) -> None:
    assert read_waiting(tmp_path, "run") == []


def test_read_waiting_skips_what_is_not_a_valid_request(tmp_path: Path) -> None:
    _open(tmp_path, case_id="GOOD")
    folder = tmp_path / WAITING_DIRNAME
    good = json.loads((folder / f"{_KEY}.json").read_text(encoding="utf-8"))
    (folder / f"{'1111111111111111'}.json").write_text("{not json", encoding="utf-8")
    (folder / f"{'2222222222222222'}.json").write_text("[1, 2]", encoding="utf-8")
    (folder / f"{'3333333333333333'}.json").write_text(
        json.dumps({k: v for k, v in good.items() if k != "since"}), encoding="utf-8"
    )
    (folder / f"{'4444444444444444'}.json").write_text(
        json.dumps({**good, "since": "yesterday"}), encoding="utf-8"
    )
    (folder / f"{'5555555555555555'}.json").write_text(
        json.dumps({**good, "app": 5}), encoding="utf-8"
    )
    (folder / "UPPERCASEKEY00000.json").write_text(json.dumps(good), encoding="utf-8")
    (folder / "short.json").write_text(json.dumps(good), encoding="utf-8")
    (folder / f"{'6666666666666666'}.png").write_bytes(b"png")
    (folder / f"{'7777777777777777'}.txt").write_text(json.dumps(good), encoding="utf-8")
    (folder / ".json").write_text(json.dumps(good), encoding="utf-8")
    (folder / f"{'8888888888888888'}.json").mkdir()

    assert [case.case_id for case in read_waiting(tmp_path, "run")] == ["GOOD"]


def test_a_request_file_larger_than_the_limit_is_skipped(tmp_path: Path) -> None:
    _open(tmp_path, case_id="x" * 70_000)

    assert read_waiting(tmp_path, "run") == []
    assert write_answer(tmp_path, _KEY, "continue") is False


_RUNNING = "20261218T090000Z_HOST_aaaaaa"
_FINISHED = "20261218T080000Z_HOST_bbbbbb"


def _record_run(work: Path, run_id: str) -> None:
    db_path = database_path(work)
    ensure_database(db_path)
    RunRecorder(db_path, run_id, run_files_dir(work, run_id), Masker([])).create_run(
        RunMetadata(
            run_id=run_id,
            machine="host",
            user_name="tester",
            environment="qa",
            selection="1 case",
            parallel_limit=1,
            git_commit=None,
            git_dirty=None,
            browser="chromium",
            framework_version="0",
        )
    )


def _set_state(work: Path, run_id: str, state: str) -> None:
    with closing(connect_database(database_path(work))) as conn:
        conn.execute("UPDATE runs SET state = ? WHERE run_id = ?", (state, run_id))
        conn.commit()


def test_waiting_cases_come_only_from_runs_that_are_running(tmp_path: Path) -> None:
    _record_run(tmp_path, _FINISHED)
    _record_run(tmp_path, _RUNNING)
    _set_state(tmp_path, _FINISHED, "passed")
    _open(run_files_dir(tmp_path, _FINISHED), case_id="OLD")
    _open(run_files_dir(tmp_path, _RUNNING), case_id="NOW")

    assert running_run_ids(tmp_path) == [_RUNNING]
    [case] = waiting_cases(tmp_path)
    assert (case.run_id, case.case_id) == (_RUNNING, "NOW")


def test_without_a_history_database_nothing_runs_or_waits(tmp_path: Path) -> None:
    assert running_run_ids(tmp_path) == []
    assert waiting_cases(tmp_path) == []


def test_a_broken_history_database_means_no_running_runs(tmp_path: Path) -> None:
    database_path(tmp_path).parent.mkdir(parents=True, exist_ok=True)
    database_path(tmp_path).write_bytes(b"this is not a database")

    assert running_run_ids(tmp_path) == []


def test_a_run_row_with_a_bad_id_is_not_followed(tmp_path: Path) -> None:
    _record_run(tmp_path, _RUNNING)
    with closing(sqlite3.connect(database_path(tmp_path))) as conn:
        conn.execute("UPDATE runs SET run_id = '../escape' WHERE run_id = ?", (_RUNNING,))
        conn.commit()

    assert running_run_ids(tmp_path) == []


def test_the_needs_a_person_message_names_the_blocker() -> None:
    message = needs_a_person(_BLOCKER)

    assert message.startswith(f"Needs a person: {_BLOCKER}.")
    assert "visible browser" in message


class _Page:
    def __init__(self, *, on_wait: Callable[[], object] | None = None) -> None:
        self.on_wait = on_wait
        self.brought_to_front = 0
        self.screenshots = 0
        self.waits: list[float] = []
        self.files_seen_while_waiting: list[list[str]] = []
        self.files_dir: Path | None = None

    def bring_to_front(self) -> None:
        self.brought_to_front += 1

    def evaluate(self, expression: str, arg: object = None) -> object:
        raise AssertionError(f"not expected here: {expression} {arg}")

    def screenshot(self) -> bytes:
        self.screenshots += 1
        return b"png-bytes"

    def wait_for_timeout(self, timeout: float) -> None:
        self.waits.append(timeout)
        if self.files_dir is not None:
            self.files_seen_while_waiting.append(_names(self.files_dir))
        if self.on_wait is not None:
            self.on_wait()


class _Notifier:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    def __call__(self, title: str, text: str) -> None:
        self.calls.append((title, text))


class _Clock:
    def __init__(self, step: float = 0.0) -> None:
        self.now = 0.0
        self.step = step

    def __call__(self) -> float:
        value = self.now
        self.now += self.step
        return value


@dataclass
class _Config:
    stash: pytest.Stash = field(default_factory=pytest.Stash)
    pluginmanager: _PluginManager | None = None


class _PluginManager:
    def __init__(self, plugin: object | None) -> None:
        self.plugin = plugin

    def get_plugin(self, _name: str) -> object | None:
        return self.plugin


class _Item:
    def __init__(
        self, files_dir: Path, *, masker: Masker | None = None, tags: tuple[str, ...] = ()
    ) -> None:
        self.tags = tags
        self.nodeid = _NODEID
        self.name = "test_place_order"
        self.stash = pytest.Stash()
        self.config = _Config(pluginmanager=_PluginManager(None))
        self.config.stash[RUN_KEY] = RunContext(run_id=_RUNNING, files_dir=files_dir)
        if masker is not None:
            self.config.stash[MASKER_KEY] = masker

    def get_closest_marker(self, name: str) -> object | None:
        return object() if name in self.tags else None

    def as_item(self) -> pytest.Item:
        return cast(pytest.Item, self)


def _link(files_dir: Path, *, masker: Masker | None = None) -> tuple[_Item, CaseLink]:
    item = _Item(files_dir, masker=masker)
    return item, CaseLink(item=item.as_item(), person_present=True, project_name="Demo")


def test_without_a_person_present_the_case_fails_at_once_and_nobody_is_notified() -> None:
    page = _Page()
    notifier = _Notifier()

    with pytest.raises(pytest.fail.Exception) as raised:
        wait_for_person(
            page,
            _BLOCKER,
            app="shop",
            link=CaseLink(item=None, person_present=False),
            notifier=notifier,
        )

    assert str(raised.value).startswith(f"Needs a person: {_BLOCKER}.")
    assert notifier.calls == []
    assert page.brought_to_front == 0
    assert page.waits == []


def test_the_failure_without_a_person_hides_secret_values() -> None:
    masker = Masker(["synthetic-secret-1"])
    _, link = _link(Path("unused"), masker=masker)
    unseen = CaseLink(item=link.item, person_present=False)

    with pytest.raises(pytest.fail.Exception) as raised:
        wait_for_person(_Page(), "code synthetic-secret-1", app="shop", link=unseen)

    assert "synthetic-secret-1" not in str(raised.value)


def test_a_case_that_is_done_at_once_returns_true_and_still_shows_the_browser(
    tmp_path: Path,
) -> None:
    page = _Page()
    notifier = _Notifier()
    _, link = _link(tmp_path)

    finished = wait_for_person(
        page, _BLOCKER, app="shop", link=link, done=lambda: True, notifier=notifier
    )

    assert finished is True
    assert page.brought_to_front == 1
    assert len(notifier.calls) == 1
    title, text = notifier.calls[0]
    assert title == "Demo: a case needs you"
    assert _BLOCKER in text
    assert "(shop)" in text
    assert page.waits == []


def test_the_dashboard_files_exist_while_waiting_and_are_gone_afterwards(tmp_path: Path) -> None:
    page = _Page()
    page.files_dir = tmp_path
    _, link = _link(tmp_path)
    polls = iter([False, False, True])

    finished = wait_for_person(
        page,
        _BLOCKER,
        app="shop",
        link=link,
        done=lambda: next(polls),
        notifier=_Notifier(),
        clock=_Clock(),
    )

    assert finished is True
    assert [
        [name.rpartition(".")[2] for name in names] for names in page.files_seen_while_waiting
    ] == [["json", "png"]] * 2
    assert page.waits == [500, 500]
    assert _names(tmp_path) == []


def test_the_waiting_description_holds_the_masked_case_details(tmp_path: Path) -> None:
    masker = Masker(["synthetic-secret-1"])
    seen: list[str] = []
    page = _Page()
    _, link = _link(tmp_path, masker=masker)

    def read_request() -> bool:
        seen.extend(case.blocker for case in read_waiting(tmp_path, _RUNNING))
        return True

    wait_for_person(
        page,
        "code synthetic-secret-1 needed",
        app="shop",
        link=link,
        done=read_request,
        notifier=_Notifier(),
    )

    assert seen == ["code **** needed"]


def test_a_continue_answer_ends_the_wait_with_false(tmp_path: Path) -> None:
    page = _Page(on_wait=lambda: _answer_waiting(tmp_path, "continue"))
    _, link = _link(tmp_path)

    finished = wait_for_person(
        page, _BLOCKER, app="shop", link=link, done=lambda: False, notifier=_Notifier()
    )

    assert finished is False
    assert page.waits == [500]
    assert _names(tmp_path) == []


def test_a_fail_answer_fails_the_case_and_removes_the_files(tmp_path: Path) -> None:
    page = _Page(on_wait=lambda: _answer_waiting(tmp_path, "fail"))
    _, link = _link(tmp_path)

    with pytest.raises(pytest.fail.Exception) as raised:
        wait_for_person(page, _BLOCKER, app="shop", link=link, notifier=_Notifier())

    assert str(raised.value) == f"Failed by a person while it waited: {_BLOCKER}"
    assert _names(tmp_path) == []


def test_the_wait_fails_after_the_limit_and_removes_the_files(tmp_path: Path) -> None:
    page = _Page()
    _, link = _link(tmp_path)
    clock = _Clock(step=60.0)

    with pytest.raises(pytest.fail.Exception) as raised:
        wait_for_person(
            page,
            _BLOCKER,
            app="shop",
            link=link,
            notifier=_Notifier(),
            limit=timedelta(minutes=3),
            clock=clock,
        )

    assert str(raised.value) == f"No one finished this within 3m: {_BLOCKER}"
    assert _names(tmp_path) == []
    assert page.waits


def test_done_is_checked_before_an_answer_and_before_the_limit(tmp_path: Path) -> None:
    page = _Page()
    _, link = _link(tmp_path)
    late_clock = _Clock(step=1000.0)

    finished = wait_for_person(
        page,
        _BLOCKER,
        app="shop",
        link=link,
        done=lambda: True,
        notifier=_Notifier(),
        limit=timedelta(seconds=1),
        clock=late_clock,
    )

    assert finished is True


def test_a_case_without_run_files_still_waits_for_done() -> None:
    page = _Page()
    link = CaseLink(item=None, person_present=True)
    polls = iter([False, True])

    finished = wait_for_person(
        page, _BLOCKER, app="shop", link=link, done=lambda: next(polls), notifier=_Notifier()
    )

    assert finished is True
    assert page.screenshots == 0


def test_the_wait_leaves_the_case_time_limit_stopped_meanwhile(tmp_path: Path) -> None:
    armed: list[float] = []
    disarmed: list[int] = []

    def arm(_item: pytest.Item, seconds: float, _message: str) -> Callable[[], None]:
        armed.append(seconds)
        return lambda: disarmed.append(len(armed))

    clock = _Clock()
    plugin = _CaseTimeoutPlugin(timedelta(seconds=60), arm_func=arm, clock=clock)
    item, link = _link(tmp_path)
    item.config.pluginmanager = _PluginManager(plugin)
    real = item.as_item()
    plugin.pytest_runtest_protocol(real)
    call = plugin.pytest_runtest_call(real)
    next(call)
    page = _Page(on_wait=lambda: setattr(clock, "now", clock.now + 100.0))
    answers = iter([False, True])

    wait_for_person(
        page,
        _BLOCKER,
        app="shop",
        link=link,
        done=lambda: next(answers),
        notifier=_Notifier(),
        clock=_Clock(),
    )

    assert armed == [60.0, 60.0]
    assert disarmed == [1]


def test_the_browser_window_flashes_after_it_is_brought_to_front_when_the_project_wants_it(
    tmp_path: Path,
) -> None:
    page = _Page()
    item, _ = _link(tmp_path)
    link = CaseLink(
        item=item.as_item(), person_present=True, project_name="Demo", flash_window=True
    )
    flashed: list[int] = []

    wait_for_person(
        page,
        _BLOCKER,
        app="shop",
        link=link,
        done=lambda: True,
        notifier=_Notifier(),
        flasher=lambda _page: flashed.append(page.brought_to_front),
    )

    assert flashed == [1]


def test_the_browser_window_does_not_flash_when_the_project_turned_it_off(tmp_path: Path) -> None:
    _, link = _link(tmp_path)

    def flasher(_page: object) -> None:
        raise AssertionError("must not flash")

    assert wait_for_person(
        _Page(),
        _BLOCKER,
        app="shop",
        link=link,
        done=lambda: True,
        notifier=_Notifier(),
        flasher=flasher,
    )


def test_the_browser_window_does_not_flash_without_a_person(tmp_path: Path) -> None:
    item, _ = _link(tmp_path)
    unseen = CaseLink(item=item.as_item(), person_present=False, flash_window=True)

    def flasher(_page: object) -> None:
        raise AssertionError("must not flash")

    with pytest.raises(pytest.fail.Exception):
        wait_for_person(_Page(), _BLOCKER, app="shop", link=unseen, flasher=flasher)


def test_no_waiting_screenshot_is_taken_when_the_project_turned_failure_screenshots_off(
    tmp_path: Path,
) -> None:
    page = _Page()
    page.files_dir = tmp_path
    item, _ = _link(tmp_path)
    link = CaseLink(item=item.as_item(), person_present=True, screenshots_on_failure=False)

    wait_for_person(page, _BLOCKER, app="shop", link=link, done=lambda: True, notifier=_Notifier())

    assert page.screenshots == 0


def test_no_waiting_screenshot_is_taken_for_a_no_screenshots_case(tmp_path: Path) -> None:
    page = _Page()
    item = _Item(tmp_path, tags=("no_screenshots",))
    link = CaseLink(item=item.as_item(), person_present=True)
    seen: list[bool] = []

    def done() -> bool:
        seen.extend(case.has_screenshot for case in read_waiting(tmp_path, _RUNNING))
        return True

    wait_for_person(page, _BLOCKER, app="shop", link=link, done=done, notifier=_Notifier())

    assert page.screenshots == 0
    assert seen == [False]
