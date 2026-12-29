from __future__ import annotations

import asyncio
import contextlib
import sqlite3
import threading
from collections.abc import Callable
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from nicegui import Client, run, ui

from sta_fw import run_progress
from sta_fw.dashboard import run_page, run_store
from sta_fw.dashboard.display import datetime_value, format_local_time
from sta_fw.dashboard.run_store import (
    RunRegistry,
    StopOutcome,
    format_elapsed,
    newest_running_run_id,
    status_sentence,
    stop_registered_run,
    stop_started_runs,
)
from sta_fw.dashboard.sources import PageSources, load_page_sources
from sta_fw.database import connect_database, connect_readonly, database_path, ensure_database
from sta_fw.markers import CatalogueEntry
from sta_fw.masking import Masker
from sta_fw.recorder import RunMetadata, RunRecorder
from sta_fw.run_progress import EndNotes, end_notes, read_run_snapshot
from sta_fw.run_request import RunStartError
from sta_fw.runlock import RunLock
from sta_fw.runs import run_files_dir
from tests.event_loop import run_on_own_thread

_RUN = "20261216T101500Z_HOST_aaaaaa"


class _FakeRun:
    def __init__(
        self,
        run_id: str,
        *,
        going: bool = True,
        end_note: str | None = None,
        backup_note: str | None = None,
    ) -> None:
        self.run_id = run_id
        self.going = going
        self.stopped = False
        self.end_note = end_note
        self.backup_note = backup_note

    def poll(self) -> bool:
        return self.going

    def stop(self) -> str:
        self.stopped = True
        self.going = False
        return "stopped"


def test_registry_finds_runs_and_the_newest_going_one() -> None:
    registry = RunRegistry()
    first = _FakeRun("20261216T101500Z_HOST_aaaaaa", going=False)
    second = _FakeRun("20261216T111500Z_HOST_bbbbbb")

    assert registry.current_run_id() is None
    registry.register(first)
    assert registry.current_run_id() is None
    registry.register(second)

    assert registry.get(first.run_id) is None
    assert registry.get("unknown") is None
    assert registry.current_run_id() == second.run_id
    second.stop()
    assert registry.current_run_id() is None


def test_close_if_idle_refuses_new_starts_until_reopened() -> None:
    registry = RunRegistry()

    assert registry.close_if_idle()
    with pytest.raises(RunStartError, match="closing"):
        registry.start(_FakeRun, _RUN)
    registry.reopen()
    assert registry.start(_FakeRun, _RUN).run_id == _RUN


def test_close_if_idle_does_not_take_over_a_close_already_under_way() -> None:
    registry = RunRegistry()
    registry.close()

    assert registry.closing
    assert not registry.close_if_idle()


def test_close_if_idle_leaves_starts_allowed_while_a_run_is_going() -> None:
    registry = RunRegistry()
    run = registry.start(_FakeRun, _RUN)

    assert not registry.close_if_idle()
    run.going = False
    assert registry.close_if_idle()


def test_registry_keeps_the_notes_of_a_run_whose_end_or_backup_went_wrong() -> None:
    registry = RunRegistry()
    noted = _FakeRun(_RUN, end_note="End not recorded", backup_note="Backup failed: full")
    quiet = _FakeRun("20261216T111500Z_HOST_bbbbbb")
    registry.register(noted)
    registry.register(quiet)

    assert registry.end_notes(_RUN) is None
    noted.going = False
    quiet.going = False

    assert registry.end_notes(_RUN) == EndNotes("End not recorded", "Backup failed: full")
    assert registry.end_notes(quiet.run_id) is None
    assert registry.get(_RUN) is None
    assert registry.end_notes(_RUN) == EndNotes("End not recorded", "Backup failed: full")


class _FailingRun(_FakeRun):
    def stop(self) -> str:
        raise OSError("kill failed")


def test_stop_registered_run_stops_it() -> None:
    registry = RunRegistry()
    live = _FakeRun(_RUN)
    registry.register(live)

    assert stop_registered_run(registry, _RUN) == StopOutcome(still_going=False)
    assert live.stopped
    assert registry.get(_RUN) is None


def test_failed_stop_is_reported_and_says_whether_the_run_still_goes() -> None:
    registry = RunRegistry()
    registry.register(_FailingRun(_RUN))

    outcome = stop_registered_run(registry, _RUN)

    assert outcome == StopOutcome(
        still_going=True, problem="Could not stop the run. Select Stop to try again."
    )


def test_stop_of_a_run_this_dashboard_did_not_start() -> None:
    outcome = stop_registered_run(RunRegistry(), _RUN)

    assert outcome.still_going is False
    assert outcome.problem == "You can only stop runs started in this dashboard."


def _entry(case_id: str, *, serial_key: str | None = None) -> CatalogueEntry:
    return CatalogueEntry(
        case_id=case_id,
        variant_id="",
        node_id=f"workflows/sales/orders/test_checkout.py::test_{case_id}",
        area="sales",
        workflow="orders",
        area_title="Sales",
        workflow_title="Orders",
        scenario_title="Checkout",
        case_title=f"Case {case_id}",
        tags=[],
        refs=[],
        serial_key=serial_key,
        serial_order=None,
        apps=[],
        file="workflows/sales/orders/test_checkout.py",
        line=1,
    )


def _seed_run(tmp_path: Path) -> Path:
    db_path = database_path(tmp_path)
    ensure_database(db_path)
    clock_values = iter(
        [datetime(2026, 12, 16, 10, 15, 0, tzinfo=UTC) + timedelta(seconds=i) for i in range(50)]
    )
    recorder = RunRecorder(
        db_path, _RUN, run_files_dir(tmp_path, _RUN), Masker([]), clock=lambda: next(clock_values)
    )
    recorder.create_run(
        RunMetadata(
            run_id=_RUN,
            machine="host",
            user_name="tester",
            environment="qa",
            selection="3 selected cases",
            parallel_limit=2,
            git_commit=None,
            git_dirty=None,
            browser="chromium",
            framework_version="0",
        )
    )
    entries = [_entry("ORD-1"), _entry("ORD-2", serial_key="cart"), _entry("ORD-3")]
    recorder.upsert_catalogue(entries)
    recorder.seed_not_run_results(entries)
    with contextlib.closing(connect_database(db_path)) as conn:
        conn.execute(
            "UPDATE results SET status = 'passed', started_at = ?, finished_at = ? "
            "WHERE case_id = 'ORD-1'",
            ("2026-12-16T10:15:01.000000Z", "2026-12-16T10:15:02.000000Z"),
        )
        conn.execute(
            "UPDATE results SET started_at = ? WHERE case_id = 'ORD-2'",
            ("2026-12-16T10:15:03.000000Z",),
        )
        conn.executemany(
            "INSERT INTO steps (run_id, case_id, variant_id, step_order, title, started_at, "
            "finished_at, status) VALUES (?, 'ORD-2', '', ?, ?, ?, ?, ?)",
            [
                (_RUN, 1, "Open cart", "2026-12-16T10:15:03Z", "2026-12-16T10:15:04Z", "passed"),
                (_RUN, 2, "Wait for stock", "2026-12-16T10:15:04Z", None, "running"),
            ],
        )
    return db_path


def test_snapshot_of_a_running_run(tmp_path: Path) -> None:
    db_path = _seed_run(tmp_path)

    # A refresh can change the catalogue while this run is still going.
    with contextlib.closing(connect_database(db_path)) as conn:
        conn.execute("UPDATE cases SET serial_key = 'new-key' WHERE case_id = 'ORD-2'")
    snapshot = read_run_snapshot(db_path, _RUN)

    assert snapshot is not None
    assert snapshot.state == "running"
    assert not snapshot.finished
    assert snapshot.environment == "qa"
    assert snapshot.started_at == datetime(2026, 12, 16, 10, 15, 0, tzinfo=UTC)
    assert snapshot.finished_at is None
    assert dict(snapshot.counts) == {"running": 1, "passed": 1, "not run": 1}
    assert [(c.case_id, c.status, c.current_step) for c in snapshot.cases] == [
        ("ORD-1", "passed", None),
        ("ORD-2", "running", "Wait for stock"),
        ("ORD-3", "not run", None),
    ]
    assert snapshot.serial_keys == ("cart",)
    assert snapshot.elapsed(datetime(2026, 12, 16, 10, 16, 5, tzinfo=UTC)) == timedelta(
        minutes=1, seconds=5
    )
    assert status_sentence(snapshot) == "The run is running. 1 of 3 cases finished"


def test_snapshot_of_a_stopped_run(tmp_path: Path) -> None:
    db_path = _seed_run(tmp_path)
    RunRecorder(db_path, _RUN, run_files_dir(tmp_path, _RUN), Masker([])).finish_run(
        -1, stopped=True
    )

    snapshot = read_run_snapshot(db_path, _RUN)

    assert snapshot is not None
    assert snapshot.finished
    assert snapshot.finished_at is not None
    assert dict(snapshot.counts) == {"passed": 1, "stopped": 1, "not run": 1}
    assert snapshot.serial_keys == ()
    assert [c.current_step for c in snapshot.cases] == [None, None, None]
    assert status_sentence(snapshot) == "The run was stopped. 2 of 3 cases finished"
    assert snapshot.elapsed(datetime(2030, 1, 1, tzinfo=UTC)) == (
        snapshot.finished_at - snapshot.started_at
    )


def test_snapshot_of_unknown_run_or_missing_database(tmp_path: Path) -> None:
    assert read_run_snapshot(database_path(tmp_path), _RUN) is None
    db_path = _seed_run(tmp_path)
    assert read_run_snapshot(db_path, "20261216T101500Z_HOST_zzzzzz") is None


def test_error_run_sentence_carries_its_reason(tmp_path: Path) -> None:
    db_path = _seed_run(tmp_path)
    with contextlib.closing(connect_database(db_path)) as conn:
        conn.execute(
            "UPDATE runs SET state = 'error', reason = 'No cases ran', "
            "finished_at = '2026-12-16T10:20:00.000000Z'"
        )

    snapshot = read_run_snapshot(db_path, _RUN)

    assert snapshot is not None
    assert status_sentence(snapshot) == (
        "The run ended with an error. 1 of 3 cases finished. No cases ran"
    )


@pytest.mark.parametrize(
    ("finished", "notes", "sentence"),
    [
        (False, None, "The run is running. 1 of 3 cases finished"),
        (
            False,
            EndNotes("End not recorded", None),
            "The run has ended. 1 of 3 cases finished. End not recorded",
        ),
        (
            False,
            EndNotes("End not recorded", "Backup failed: full"),
            "The run has ended. 1 of 3 cases finished. End not recorded. Backup failed: full",
        ),
        (
            True,
            EndNotes(None, "Backup skipped: offline"),
            "The run was stopped. 2 of 3 cases finished. Backup skipped: offline",
        ),
    ],
    ids=["no-notes", "end-not-recorded", "end-and-backup", "recorded-end-backup-only"],
)
def test_status_sentence_carries_the_end_notes(
    tmp_path: Path, finished: bool, notes: EndNotes | None, sentence: str
) -> None:
    db_path = _seed_run(tmp_path)
    if finished:
        RunRecorder(db_path, _RUN, run_files_dir(tmp_path, _RUN), Masker([])).finish_run(
            -1, stopped=True
        )
    snapshot = read_run_snapshot(db_path, _RUN)

    assert snapshot is not None
    assert status_sentence(snapshot, notes) == sentence


def test_local_time_has_an_explicit_format_and_zone() -> None:
    zone = timezone(timedelta(hours=5, minutes=30), "IST")
    moment = datetime(2026, 12, 16, 10, 15, 0, tzinfo=UTC)

    assert format_local_time(moment, tz=zone) == "2026-12-16 15:45:00 IST (UTC+05:30)"


def test_local_time_without_a_zone_name_shows_the_offset() -> None:
    zone = timezone(timedelta(hours=-3))
    moment = datetime(2026, 12, 16, 10, 15, 0, tzinfo=UTC)

    assert format_local_time(moment, tz=zone) == "2026-12-16 07:15:00 UTC-03:00"


@pytest.mark.parametrize(
    ("elapsed", "text"),
    [
        (timedelta(seconds=0), "0 seconds"),
        (timedelta(seconds=59.9), "59 seconds"),
        (timedelta(minutes=2, seconds=5), "2 minutes, 5 seconds"),
        (timedelta(hours=1, minutes=2, seconds=3), "1 hour, 2 minutes, 3 seconds"),
        (timedelta(seconds=-4), "0 seconds"),
    ],
    ids=["zero", "under-a-minute", "minutes", "hours", "negative-clock-skew"],
)
def test_format_elapsed(elapsed: timedelta, text: str) -> None:
    assert format_elapsed(elapsed) == text


def test_snapshot_reads_results_and_steps_at_the_same_instant(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = _seed_run(tmp_path)
    recorder = RunRecorder(db_path, _RUN, run_files_dir(tmp_path, _RUN), Masker([]))

    def read_with_concurrent_finish(path: Path) -> sqlite3.Connection:
        conn = connect_readonly(path)

        def finish_before_results(sql: str) -> None:
            if "FROM results" in sql:
                recorder.finish_run(-1, stopped=True)

        conn.set_trace_callback(finish_before_results)
        return conn

    monkeypatch.setattr(run_progress, "connect_readonly", read_with_concurrent_finish)
    snapshot = read_run_snapshot(db_path, _RUN)
    assert snapshot is not None
    assert snapshot.state == "running"
    assert snapshot.cases[1].status == "running"
    assert snapshot.cases[1].current_step == "Wait for stock"


def _project_with_local_token(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "project"
    (root / "apps/shop").mkdir(parents=True)
    (root / "environments").mkdir()
    (root / "automation.yaml").write_text("name: Example\n", encoding="utf-8")
    (root / "environments/qa.yaml").write_text(
        "apps:\n  shop:\n    api_url: https://shop.example\n    secrets: [MASKED_TOKEN]\n",
        encoding="utf-8",
    )
    (root / ".env").write_text("MASKED_TOKEN=synthetic-local-token\n", encoding="utf-8")
    monkeypatch.delenv("MASKED_TOKEN", raising=False)
    monkeypatch.setenv("STA_FW_WORK_FOLDER", str(tmp_path / "work"))
    monkeypatch.setenv("STA_FW_OUTPUT_FOLDER", str(tmp_path / "output"))
    return root


def test_run_page_checks_work_folder_before_reading_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _project_with_local_token(tmp_path, monkeypatch)
    monkeypatch.setenv("STA_FW_WORK_FOLDER", str(root / "work"))

    async def scenario() -> None:
        client = Client(ui.page("/blocked-run-test"))
        try:
            with client:
                page = run_page._RunPage(root, _RUN, ui.label("Dashboard"), ui.label("Run"))
                page.build()
                page.timer.deactivate()
                await page.refresh()
                assert page.db_path is None
                assert page.status.text == (
                    "The work folder cannot be used: "
                    "Work folder must not be inside the project folder. "
                    "Check the work folder in Setup."
                )
        finally:
            client.delete()

    run_on_own_thread(scenario())


def test_run_page_masks_imported_text_and_checks_sources_off_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _project_with_local_token(tmp_path, monkeypatch)
    db_path = _seed_run(tmp_path / "work")
    with contextlib.closing(connect_database(db_path)) as conn:
        conn.execute(
            "UPDATE runs SET source = 'imported', state = 'error', finished_at = started_at, "
            "reason = 'Reason synthetic-local-token'"
        )
        conn.execute("UPDATE results SET case_title = 'Title synthetic-local-token'")
        conn.execute("UPDATE steps SET title = 'Step synthetic-local-token'")

    async def scenario() -> None:
        loop_thread = threading.get_ident()
        original = load_page_sources

        def check_sources(path: Path) -> PageSources:
            assert threading.get_ident() != loop_thread
            return original(path)

        monkeypatch.setattr(run_page, "load_page_sources", check_sources)
        client = Client(ui.page("/masked-run-test"))
        try:
            with client:
                page = run_page._RunPage(root, _RUN, ui.label("Dashboard"), ui.label("Run"))
                page.build()
                page.timer.deactivate()
                await page.refresh()
                assert "Reason ****" in page.status.text
                title, _, _, step = page.rows["ORD-2", ""]
                assert title.text == "Title **** (ORD-2)"
                assert step.text == "Step ****"
        finally:
            client.delete()

    run_on_own_thread(scenario())


@pytest.mark.parametrize("finished", [False, True], ids=["abandoned", "finalised"])
def test_run_page_stops_polling_after_the_external_run_releases_its_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, finished: bool
) -> None:
    root = _project_with_local_token(tmp_path, monkeypatch)
    work = tmp_path / "work"
    db_path = _seed_run(work)
    files_dir = run_files_dir(work, _RUN)
    recorder = RunRecorder(db_path, _RUN, files_dir, Masker(()))
    monkeypatch.setattr(run_page, "RUNS", RunRegistry())

    def check_liveness(work_folder: Path, run_folder: Path) -> bool:
        assert (work_folder, run_folder) == (work, files_dir)
        if finished:
            recorder.finish_run(-1, stopped=True)
        return False

    monkeypatch.setattr(run_page, "run_is_live", check_liveness)

    async def scenario() -> None:
        client = Client(ui.page("/ended-external-run-test"))
        try:
            with client:
                page = run_page._RunPage(root, _RUN, ui.label("Dashboard"), ui.label("Run"))
                page.build()
                await page.refresh()
                expected = "The run was stopped." if finished else "This run's process has ended."
                assert page.status.text.startswith(expected)
                assert not page.timer.active
        finally:
            client.delete()

    run_on_own_thread(scenario())


def test_poll_started_before_stop_does_not_render_stale_running_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = _seed_run(tmp_path)
    recorder = RunRecorder(db_path, _RUN, run_files_dir(tmp_path, _RUN), Masker(()))
    registry = RunRegistry()

    class Stoppable(_FakeRun):
        def stop(self) -> str:
            recorder.finish_run(-1, stopped=True)
            return super().stop()

    registry.register(Stoppable(_RUN))
    monkeypatch.setattr(run_page, "RUNS", registry)

    async def scenario() -> None:
        poll_read = asyncio.Event()
        release = asyncio.Event()
        io_bound = run.io_bound

        async def hold_poll(function: Any, *args: Any) -> Any:
            result = await io_bound(function, *args)
            if function is run_page._read_snapshot_at and not poll_read.is_set():
                poll_read.set()
                await asyncio.wait_for(release.wait(), timeout=5)
            return result

        monkeypatch.setattr(run, "io_bound", hold_poll)
        client = Client(ui.page("/stop-run-test"))
        try:
            with client:
                page = run_page._RunPage(tmp_path, _RUN, ui.label("Dashboard"), ui.label("Run"))
                page.build()
                page.timer.deactivate()
                page.db_path = db_path
                async with asyncio.TaskGroup() as tasks:
                    tasks.create_task(page.refresh())
                    await asyncio.wait_for(poll_read.wait(), timeout=5)
                    await asyncio.wait_for(page.stop(), timeout=5)
                    release.set()
                assert "is running" not in page.status.text
                await page.refresh()
                assert "was stopped" in page.status.text
        finally:
            client.delete()

    run_on_own_thread(scenario())


@pytest.mark.parametrize(
    "finished", [False, True], ids=["end-not-recorded", "end-recorded-backup-failed"]
)
def test_run_page_shows_masked_end_notes_once_the_run_has_ended(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, finished: bool
) -> None:
    root = _project_with_local_token(tmp_path, monkeypatch)
    db_path = _seed_run(tmp_path / "work")
    if finished:
        RunRecorder(db_path, _RUN, run_files_dir(tmp_path / "work", _RUN), Masker([])).finish_run(
            -1, stopped=True
        )
    home_file = Path.home() / "outbox" / "history.sqlite"
    end_note = (
        None if finished else "The end of the run could not be recorded: synthetic-local-token"
    )
    live = _FakeRun(
        _RUN, end_note=end_note, backup_note=f"Backup failed: <b>{home_file}</b> is read-only"
    )
    registry = RunRegistry()
    registry.register(live)
    monkeypatch.setattr(run_page, "RUNS", registry)

    async def scenario() -> None:
        client = Client(ui.page("/end-notes-run-test"))
        try:
            with client:
                page = run_page._RunPage(root, _RUN, ui.label("Dashboard"), ui.label("Run"))
                page.build()
                page.timer.deactivate()
                await page.refresh()
                assert "Backup failed" not in page.status.text
                live.going = False
                page.timer.activate()
                await page.refresh()
                text = page.status.text
                assert "Backup failed: <b>" in text
                assert str(Path.home()) not in text
                if finished:
                    assert text.startswith("The run was stopped. ")
                    assert "could not be recorded" not in text
                else:
                    assert text.startswith("The run has ended. 1 of 3 cases finished. ")
                    assert "The end of the run could not be recorded: ****" in text
                    assert "synthetic-local-token" not in text
                assert not page.timer.active
                assert not page.stop_button.visible
        finally:
            client.delete()

    run_on_own_thread(scenario())


@pytest.mark.parametrize(
    ("history", "starter", "expected"),
    [
        (None, None, EndNotes()),
        ("Backup failed: full", None, EndNotes(None, "Backup failed: full")),
        (None, EndNotes("End not recorded", None), EndNotes("End not recorded", None)),
        (
            "Backup failed: full",
            EndNotes("End not recorded", "Backup skipped: offline"),
            EndNotes("End not recorded", "Backup skipped: offline"),
        ),
        (
            None,
            EndNotes(None, "Backup skipped: offline"),
            EndNotes(None, "Backup skipped: offline"),
        ),
    ],
    ids=["none", "history-only", "end-only", "starter-note-wins", "starter-backup-only"],
)
def test_end_notes_take_the_backup_note_from_the_history_or_the_starter(
    tmp_path: Path, history: str | None, starter: EndNotes | None, expected: EndNotes
) -> None:
    db_path = _seed_run(tmp_path)
    with contextlib.closing(connect_database(db_path)) as conn:
        conn.execute("UPDATE runs SET backup_note = ?", (history,))
    snapshot = read_run_snapshot(db_path, _RUN)

    assert snapshot is not None
    assert snapshot.backup_note == history
    assert end_notes(snapshot, starter) == expected
    assert end_notes(None, starter) == (starter or EndNotes())


def test_run_page_shows_the_masked_backup_note_of_a_run_it_did_not_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _project_with_local_token(tmp_path, monkeypatch)
    db_path = _seed_run(tmp_path / "work")
    RunRecorder(db_path, _RUN, run_files_dir(tmp_path / "work", _RUN), Masker([])).finish_run(
        -1, stopped=True
    )
    home_file = Path.home() / "outbox" / "history.sqlite"
    with contextlib.closing(connect_database(db_path)) as conn:
        conn.execute(
            "UPDATE runs SET backup_note = ?",
            (f"Backup failed: <b>{home_file}</b> near synthetic-local-token",),
        )
    monkeypatch.setattr(run_page, "RUNS", RunRegistry())

    async def scenario() -> None:
        client = Client(ui.page("/history-backup-note-run-test"))
        try:
            with client:
                page = run_page._RunPage(root, _RUN, ui.label("Dashboard"), ui.label("Run"))
                page.build()
                page.timer.deactivate()
                page.timer.activate()
                await page.refresh()
                text = page.status.text
                assert text.startswith("The run was stopped. 2 of 3 cases finished. ")
                assert "Backup failed: <b>" in text
                assert text.endswith("</b> near ****")
                assert "synthetic-local-token" not in text
                assert str(Path.home()) not in text
                assert not page.timer.active
                assert not page.stop_button.visible
        finally:
            client.delete()

    run_on_own_thread(scenario())


def _add_run(db_path: Path, run_id: str, **columns: str) -> None:
    RunRecorder(db_path, run_id, run_files_dir(db_path.parent, run_id), Masker([])).create_run(
        RunMetadata(
            run_id=run_id,
            machine="host",
            user_name="tester",
            environment="qa",
            selection="1 selected case",
            parallel_limit=1,
            git_commit=None,
            git_dirty=None,
            browser="chromium",
            framework_version="0",
        )
    )
    with contextlib.closing(connect_database(db_path)) as conn:
        for column, value in columns.items():
            conn.execute(f"UPDATE runs SET {column} = ? WHERE run_id = ?", (value, run_id))  # noqa: S608


def test_newest_running_run_is_this_machines_own_by_its_start_instant(tmp_path: Path) -> None:
    db_path = _seed_run(tmp_path)
    later = "2026-12-16T12:00:00.000000Z"
    finished = "20261216T120000Z_HOST_done01"
    foreign = "20261216T120000Z_OTHER_away01"
    imported = "20261216T120000Z_TEAM_impo01"
    _add_run(db_path, finished, started_at=later, state="passed")
    _add_run(db_path, foreign, started_at=later, machine="other")
    _add_run(db_path, imported, started_at=later, source="imported")
    # As text the basic form sorts after the seeded run's start, as an instant it is earlier.
    basic = "20261216T101000Z_HOST_basic1"
    _add_run(db_path, basic, started_at="20261216T101000.000000Z")
    stale = "20261216T120000Z_HOST_stale1"
    _add_run(db_path, stale, started_at=later)

    with contextlib.ExitStack() as locks:
        for run_id in (finished, foreign, imported, basic, _RUN):
            locks.enter_context(RunLock(run_files_dir(tmp_path, run_id), run_id, base=tmp_path))
        assert newest_running_run_id(tmp_path, "host") == _RUN
        RunRecorder(db_path, _RUN, run_files_dir(tmp_path, _RUN), Masker([])).finish_run(0)
        assert newest_running_run_id(tmp_path, "host") == basic
    with RunLock(tmp_path, stale):
        assert newest_running_run_id(tmp_path, "host") is None
    assert newest_running_run_id(tmp_path, "nobody") is None
    assert newest_running_run_id(tmp_path / "missing", "host") is None


def test_the_run_going_is_one_this_dashboard_started_else_a_live_run_in_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _project_with_local_token(tmp_path, monkeypatch)
    work = tmp_path / "work"
    _seed_run(work)
    registry = RunRegistry()
    monkeypatch.setattr(run_page, "RUNS", registry)
    monkeypatch.setattr(run_page, "current_machine", lambda: "host")

    registered = _FakeRun("20261216T110000Z_HOST_mine01")
    with RunLock(run_files_dir(work, _RUN), _RUN, base=work):
        sources, run_id = run_page._going_run(root)
        assert run_id == _RUN
        assert sources.db_path == database_path(work)
        registry.register(registered)
        assert run_page._going_run(root)[1] == registered.run_id
        registered.stop()
    assert run_page._going_run(root)[1] is None


def test_time_values_are_utc_instants() -> None:
    zone = timezone(timedelta(hours=5, minutes=30), "IST")

    assert datetime_value(datetime(2026, 12, 16, 15, 45, 0, tzinfo=zone)) == (
        "2026-12-16T10:15:00+00:00"
    )


def test_closing_stops_going_runs_and_reports_a_failed_stop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class StopThread:
        def __init__(
            self,
            *,
            target: Callable[[run_store.LiveRun], None],
            args: tuple[run_store.LiveRun],
            name: str,
        ) -> None:
            self.target = target
            self.args = args
            self.daemon = False

        def start(self) -> None:
            self.target(*self.args)

        def join(self, timeout: float) -> None:
            assert timeout == 0.5

    registry = RunRegistry()
    going = _FakeRun("20261216T101500Z_HOST_going1")
    ended = _FakeRun("20261216T101600Z_HOST_ended1", going=False)
    unstoppable = _FailingRun("20261216T101800Z_HOST_unstop")
    for live in (going, ended, unstoppable):
        registry.register(live)
    monkeypatch.setattr(run_store, "threading", SimpleNamespace(Thread=StopThread))
    monkeypatch.setattr(run_store, "time", SimpleNamespace(monotonic=lambda: 0.0))

    stopped, left = stop_started_runs(registry.going(), 0.5)

    assert stopped == [going.run_id]
    assert left == [unstoppable.run_id]
    assert going.stopped
    assert not ended.stopped


def test_closing_with_no_run_going_waits_for_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(run_store, "time", SimpleNamespace(monotonic=lambda: 0.0))
    assert stop_started_runs([], 60) == ([], [])
