from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from sta_fw.dashboard import switch_page
from sta_fw.dashboard.project_switch import ProjectChoice
from sta_fw.dashboard.run_store import RunRegistry
from sta_fw.run_request import RunStartError
from tests.event_loop import run_on_own_thread

_CHOICE = ProjectChoice(root=Path("/projects/billing"), name="Billing tests")


class _GoingRun:
    run_id = "20261218T101500Z_HOST_aaaaaa"
    end_note = None
    backup_note = None

    def poll(self) -> bool:
        return True

    def stop(self) -> str:
        return "stopped"


@pytest.fixture
def registry(monkeypatch: pytest.MonkeyPatch) -> RunRegistry:
    fresh = RunRegistry()
    monkeypatch.setattr(switch_page, "RUNS", fresh)
    monkeypatch.setattr(switch_page, "install_in_progress", lambda: False)
    monkeypatch.setattr(switch_page, "_CLOSE_DELAY_S", 0.0)
    return fresh


def _hand_over(target: Path) -> tuple[str, list[str]]:
    closed: list[str] = []

    async def scenario() -> str:
        page = switch_page._SwitchPage(Path("/projects/shop"), target, lambda: closed.append("x"))
        message = page.hand_over(_CHOICE)
        await asyncio.sleep(0.05)
        return message

    return run_on_own_thread(scenario()), closed


def test_hand_over_writes_the_file_refuses_new_runs_and_closes(
    tmp_path: Path, registry: RunRegistry
) -> None:
    target = tmp_path / "switch"

    message, closed = _hand_over(target)

    assert message.startswith("Opening Billing tests.")
    assert target.is_file()
    assert closed == ["x"]
    with pytest.raises(RunStartError, match="closing"):
        registry.start(_GoingRun)


def test_hand_over_is_refused_while_a_run_is_going(tmp_path: Path, registry: RunRegistry) -> None:
    registry.register(_GoingRun())
    target = tmp_path / "switch"

    message, closed = _hand_over(target)

    assert message.startswith("A run is going.")
    assert not target.exists()
    assert closed == []


def test_hand_over_is_refused_while_an_install_runs(
    tmp_path: Path, registry: RunRegistry, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(switch_page, "install_in_progress", lambda: True)
    target = tmp_path / "switch"

    message, closed = _hand_over(target)

    assert message.startswith("An install is running on Setup.")
    assert not target.exists()
    assert closed == []


def test_failed_hand_over_keeps_the_dashboard_open_and_runs_allowed(
    tmp_path: Path, registry: RunRegistry
) -> None:
    message, closed = _hand_over(tmp_path / "missing folder" / "switch")

    assert message.startswith("Could not hand the project to the launcher.")
    assert closed == []
    assert registry.start(_GoingRun).run_id == _GoingRun.run_id


def test_hand_over_is_refused_once_the_dashboard_is_closing(
    tmp_path: Path, registry: RunRegistry
) -> None:
    registry.close()
    target = tmp_path / "switch"

    message, closed = _hand_over(target)

    assert message == "This dashboard is already closing."
    assert not target.exists()
    assert closed == []
