from __future__ import annotations

import asyncio
import threading
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest
from nicegui import Client, run, ui

from sta_fw.browser_modes import profile_in_use_message, profile_lock
from sta_fw.config import EnvironmentConfig, Project
from sta_fw.dashboard import app as dashboard_app
from sta_fw.dashboard import run_summary
from sta_fw.dashboard.catalogue_store import CaseRow, PreRunSummary, prerun_summary
from sta_fw.dashboard.run_store import RunRegistry
from sta_fw.run_request import RunRequest, RunStartError
from tests.event_loop import run_on_own_thread
from tests.unit.test_dashboard_catalogue_store import _project, _row
from tests.unit.test_dashboard_run_store import _FakeRun


def test_summary_checks_off_loop_and_discards_result_for_previous_inputs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        loop_thread = threading.get_ident()
        entered = {name: asyncio.Event() for name in ("prod", "qa")}
        release = {name: asyncio.Event() for name in entered}
        stale_returned = asyncio.Event()
        passed = asyncio.Event()
        statuses: list[str] = []
        io_bound = run.io_bound

        def check_in_worker(
            project: Project,
            env_name: str,
            cases: Sequence[CaseRow],
            *,
            parallel_limit: int | None,
            environ: Mapping[str, str] | None = None,
        ) -> PreRunSummary:
            assert threading.get_ident() != loop_thread, "Blocking checks ran on the event loop"
            return prerun_summary(
                project, env_name, cases, parallel_limit=parallel_limit, environ={}
            )

        async def watch_io_bound(
            function: Callable[..., PreRunSummary],
            *args: Any,
            **kwargs: Any,
        ) -> PreRunSummary:
            result = await io_bound(function, *args, **kwargs)
            entered[result.environment].set()
            await release[result.environment].wait()
            if result.environment == "prod":
                stale_returned.set()
            return result

        monkeypatch.setattr(run_summary, "prerun_summary", check_in_worker)
        monkeypatch.setattr(run, "io_bound", watch_io_bound)
        client = Client(ui.page("/run-summary-test"))
        try:
            with client:
                panel = run_summary.RunSummaryPanel(
                    _project(
                        tmp_path,
                        {"qa": EnvironmentConfig(), "prod": EnvironmentConfig(production=True)},
                    ),
                    [_row("ORD-1")],
                    "One case",
                    set_starting=lambda _: None,
                    cancel=lambda: None,
                    environment="prod",
                )
                panel.open(ui.column())
            set_text = panel.status.set_text

            def watch_status(message: str) -> None:
                set_text(message)
                statuses.append(message)
                if message == "Ready to start.":
                    passed.set()

            monkeypatch.setattr(panel.status, "set_text", watch_status)
            await asyncio.wait_for(entered["prod"].wait(), timeout=5)
            assert not panel.start_button.enabled
            panel.set_environment("qa")
            await asyncio.wait_for(entered["qa"].wait(), timeout=5)
            assert not panel.start_button.enabled

            release["qa"].set()
            await asyncio.wait_for(passed.wait(), timeout=5)
            assert panel.start_button.enabled
            then = statuses[:]
            release["prod"].set()
            await asyncio.wait_for(stale_returned.wait(), timeout=5)
            assert panel.start_button.enabled
            assert statuses == then
        finally:
            for signal in release.values():
                signal.set()
            client.delete()

    run_on_own_thread(scenario())


@pytest.mark.parametrize("fails", [False, True], ids=["registers", "refused"])
def test_shutdown_accounts_for_a_pending_run_and_refuses_a_later_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fails: bool
) -> None:
    entered = threading.Event()
    release = threading.Event()
    closing = threading.Event()
    launches: list[str] = []
    live = _FakeRun("20261216T101500Z_HOST_going1")

    class ClosingCondition(threading.Condition):
        def wait(self, timeout: float | None = None) -> bool:
            closing.set()
            notified = super().wait(5)
            assert notified, "Shutdown was not notified of the completed start"
            return notified

    registry = RunRegistry()
    monkeypatch.setattr(registry, "_lock", ClosingCondition())
    monkeypatch.setattr(run_summary, "RUNS", registry)
    monkeypatch.setattr(dashboard_app, "RUNS", registry)

    def launch(request: RunRequest) -> _FakeRun:
        launches.append(request.label)
        entered.set()
        assert release.wait(5)
        if fails:
            raise RunStartError("Collection failed")
        return live

    def close() -> None:
        try:
            dashboard_app._stop_runs_on_close()
        finally:
            closing.set()

    async def release_finished(_run_id: str) -> None:
        pass

    async def direct(function: Callable[..., Any], *args: Any) -> Any:
        return function(*args)

    monkeypatch.setattr(run_summary, "start_run", launch)
    monkeypatch.setattr(run_summary, "_release_finished_run", release_finished)
    monkeypatch.setattr(run, "io_bound", direct)

    async def start(label: str) -> str:
        client = Client(ui.page("/run-shutdown-test"))
        try:
            with client:
                panel = run_summary.RunSummaryPanel(
                    _project(tmp_path, {"qa": EnvironmentConfig()}),
                    [_row("ORD-1")],
                    label,
                    set_starting=lambda _: None,
                    cancel=lambda: None,
                    environment="qa",
                )
                panel.build()
                panel.checked_summary = PreRunSummary("qa", 1, 1, (), ())
            await panel.start()
            return str(panel.status.text)
        finally:
            client.delete()

    with ThreadPoolExecutor(max_workers=2) as pool:
        starting = pool.submit(asyncio.run, start("pending"))
        try:
            assert entered.wait(5)
            stopping = pool.submit(close)
            assert closing.wait(5)
        finally:
            release.set()
        starting.result(timeout=5)
        stopping.result(timeout=5)

    assert live.stopped is not fails
    assert "dashboard is closing" in run_on_own_thread(start("late"))
    assert launches == ["pending"]


def test_start_refuses_sign_in_profile_when_profile_lock_is_held(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    work = tmp_path / "work"
    output = tmp_path / "output"
    work.mkdir()
    output.mkdir()
    monkeypatch.setenv("STA_FW_WORK_FOLDER", str(work))
    monkeypatch.setenv("STA_FW_OUTPUT_FOLDER", str(output))
    launched: list[RunRequest] = []

    async def direct(function: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        return function(*args, **kwargs)

    def launch(request: RunRequest) -> _FakeRun:
        launched.append(request)
        return _FakeRun("20261218T101500Z_HOST_going2")

    monkeypatch.setattr(run_summary, "start_run", launch)
    monkeypatch.setattr(run_summary, "RUNS", RunRegistry())
    monkeypatch.setattr(run, "io_bound", direct)

    async def scenario() -> str:
        client = Client(ui.page("/run-profile-lock-test"))
        try:
            with client:
                panel = run_summary.RunSummaryPanel(
                    _project(tmp_path / "project", {"qa": EnvironmentConfig()}),
                    [_row("ORD-1")],
                    "One case",
                    set_starting=lambda _: None,
                    cancel=lambda: None,
                    environment="qa",
                    browser_mode="sign_in_profile",
                )
                panel.build()
                panel.checked_summary = PreRunSummary("qa", 1, 1, (), ())
            with profile_lock(work) as locked:
                assert locked
                await panel.start()
            return str(panel.status.text)
        finally:
            client.delete()

    status = run_on_own_thread(scenario())
    assert profile_in_use_message() in status
    assert launched == []


def test_start_passes_chosen_browser_mode_in_run_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    launched: list[RunRequest] = []

    async def direct(function: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        return function(*args, **kwargs)

    async def release_finished(_run_id: str) -> None:
        pass

    def launch(request: RunRequest) -> _FakeRun:
        launched.append(request)
        return _FakeRun("20261218T101500Z_HOST_going3")

    monkeypatch.setattr(run_summary, "start_run", launch)
    monkeypatch.setattr(run_summary, "RUNS", RunRegistry())
    monkeypatch.setattr(run_summary, "_release_finished_run", release_finished)
    monkeypatch.setattr(run, "io_bound", direct)

    async def scenario() -> None:
        client = Client(ui.page("/run-browser-mode-test"))
        try:
            with client:
                panel = run_summary.RunSummaryPanel(
                    _project(tmp_path / "project", {"qa": EnvironmentConfig()}),
                    [_row("ORD-1")],
                    "One case",
                    set_starting=lambda _: None,
                    cancel=lambda: None,
                    environment="qa",
                    browser_mode="my_browser",
                )
                panel.build()
                panel.checked_summary = PreRunSummary("qa", 1, 1, (), ())
            await panel.start()
        finally:
            client.delete()

    run_on_own_thread(scenario())
    assert len(launched) == 1
    assert launched[0].browser_mode == "my_browser"
    assert launched[0].show_browser is True
    assert launched[0].parallel_limit == 1
